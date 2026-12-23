"""
get_view.py - launches a program, captures an image of its window every 0.5 seconds, performs text recognition (OCR), sends the text to a translation server (default: http://127.0.0.1:8000), and renders the translation over the original text using a transparent overlay.

Supported platforms: Windows, Linux (X11, Wayland/XWayland, Wayland via portal), and macOS.
The capture method is selected automatically based on `sys.platform`
(see `capture_backends.select_backend`).

Usage:
python get_view.py program.exe [program arguments...]
get_view.exe program.exe
python get_view.py --lang pol+eng ~/Games/game.exe      # Linux: .exe -> via Wine
python get_view.py /Applications/Game.app               # macOS
"""
import os
import sys

ORIG_ENV = dict(os.environ)
if sys.platform.startswith("linux") and os.environ.get("DISPLAY"):
    os.environ.setdefault("QT_QPA_PLATFORM", "xcb")
if sys.platform == "win32" or sys.platform.startswith("linux"):
    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "0")

import argparse
import ntpath
import plistlib
import queue
import re
import shutil
import signal
import subprocess
import threading
import time

import cv2
if "cv2" in os.environ.get("QT_QPA_PLATFORM_PLUGIN_PATH", ""):
    os.environ.pop("QT_QPA_PLATFORM_PLUGIN_PATH")
if "cv2" in os.environ.get("QT_QPA_FONTDIR", ""):
    os.environ.pop("QT_QPA_FONTDIR")
import numpy as np
import psutil
try:
    from PySide6 import QtCore, QtGui, QtWidgets          # Python <= 3.13
except ImportError:
    from PyQt6 import QtCore, QtGui, QtWidgets            # Python 3.14

from capture_backends import OWN_PID, is_wayland_session, select_backend
from ocr_engines import StabilityFilter, make_engine, parse_roi, read_with_roi
from translator import Translator

Qt = QtCore.Qt


def sample_colors(img, ln, pad=3):
    """Background color around the text (the median pixel value from the edge of the frame) and a contrasting color for the
caption—so that the translation covers the original and appears as part of the image."""
    H, W = img.shape[:2]
    x0, y0 = max(0, ln.x - pad), max(0, ln.y - pad)
    x1, y1 = min(W, ln.x + ln.w + pad), min(H, ln.y + ln.h + pad)
    if x1 - x0 < 2 or y1 - y0 < 2:
        return
    roi = img[y0:y1, x0:x1]
    border = np.concatenate([roi[0], roi[-1], roi[:, 0], roi[:, -1]])
    bg = np.median(border, axis=0)
    lum = 0.114 * bg[0] + 0.587 * bg[1] + 0.299 * bg[2]
    ln.bg = tuple(int(v) for v in bg)
    ln.fg = (0, 0, 0) if lum > 140 else (255, 255, 255)


"""State shared between the GUI thread and the capture thread"""
class SharedState:
    def __init__(self):
        self.lock = threading.Lock()
        self.handle = None
        self.masks = []          # label rectangles (in screenshot pixels)
        self.stop = threading.Event()

    def get_handle(self):
        with self.lock:
            return self.handle

    def set_handle(self, h):
        with self.lock:
            self.handle = h

    def get_masks(self):
        with self.lock:
            return list(self.masks)

    def set_masks(self, m):
        with self.lock:
            self.masks = m


class CaptureWorker(threading.Thread):
    def __init__(self, backend, engine, translator, state, args, out_q):
        super().__init__(daemon=True)
        self.backend, self.engine, self.translator = backend, engine, translator
        self.state, self.args, self.out_q = state, args, out_q
        self.roi = parse_roi(args.roi)
        self.stable = StabilityFilter(args.stable)

    def run(self):
        b, args = self.backend, self.args
        prev_small, prev_texts, frame_no = None, None, 0
        raw = []
        while not self.state.stop.is_set():
            t0 = time.monotonic()
            h = self.state.get_handle()
            try:
                if h and b.is_valid(h) and not b.is_minimized(h):
                    img = b.grab(h)
                    if img is not None:
                        img = np.ascontiguousarray(img)
                        if b.captures_overlay:
                            img = img.copy()
                            for (x, y, w, hh) in self.state.get_masks():
                                cv2.rectangle(img, (x, y), (x + w, y + hh), (0, 0, 0), -1)
                        frame_no += 1
                        if args.save_dir:
                            cv2.imwrite(os.path.join(args.save_dir, f"frame_{frame_no:06d}.png"), img)
                        small = cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), (96, 54),
                                           interpolation=cv2.INTER_AREA)
                        if prev_small is None or \
                                float(np.mean(cv2.absdiff(small, prev_small))) > 1.5:
                            prev_small = small
                            raw = read_with_roi(self.engine, img, self.roi)
                        lines = self.stable(raw)
                        if self.translator is not None:
                            self.translator.translate(lines)   # only new texts are sent to the server
                        texts = [(ln.text, ln.translation) for ln in lines]
                        if texts != prev_texts:
                            prev_texts = texts
                            for ln in lines:
                                sample_colors(img, ln)
                            self.out_q.put((img.shape[1], img.shape[0], lines))
                            print(f"\n[{time.strftime('%H:%M:%S')}] text in the window "
                                  f"({len(lines)} linii):")
                            for ln in lines:
                                tr = f"  ->  {ln.translation}" if ln.translation else ""
                                print(f"  ({ln.x:4d},{ln.y:4d}) {ln.conf:5.1f}%  {ln.text}{tr}")
                            sys.stdout.flush()
            except Exception as e:
                print(f"[capture] {type(e).__name__}: {e}", file=sys.stderr)
            self.state.stop.wait(max(0.0, args.interval - (time.monotonic() - t0)))

""" Transparent overlay (Qt) – works on Windows, X11/Wayland, and macOS """
class Overlay(QtWidgets.QWidget):
    def __init__(self, state, display):
        flags = (Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool
                 | Qt.WindowType.WindowTransparentForInput | Qt.WindowType.WindowDoesNotAcceptFocus)
        if sys.platform.startswith("linux"):
            flags |= Qt.WindowType.X11BypassWindowManagerHint  
        super().__init__(None, flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setWindowTitle("get_view overlay")
        self.state = state
        self.geom = None
        self.cap_size = (1, 1)
        self.lines = []
        self.visible_flag = False
        self.display = display
        self.items = []
        font = QtGui.QFont()
        font.setPointSize(10)
        font.setBold(True)
        self.font_ = font
        self.fm = QtGui.QFontMetrics(font)
        self._apply_mask()

    def place(self, x, y, w, h):
        if (x, y, w, h) != self.geom:
            self.geom = (x, y, w, h)
            self.setGeometry(x, y, w, h)
            self._rebuild()

    def _rebuild(self):
        """It calculates what to draw and where, as well as the shape of the window (the mask)."""
        sx = self.width() / self.cap_size[0]
        sy = self.height() / self.cap_size[1]
        items, masks = [], []
        for ln in self.lines:
            box = QtCore.QRectF(ln.x * sx, ln.y * sy, ln.w * sx, ln.h * sy)
            if self.display == "translate":
                if not ln.translation:
                    continue  # no translation -> original remains visible
                rect, font = self._fit_text(box, ln.translation)
                bg = QtGui.QColor(ln.bg[2], ln.bg[1], ln.bg[0])
                fg = QtGui.QColor(ln.fg[2], ln.fg[1], ln.fg[0])
                items.append(("tr", rect, font, ln.translation, bg, fg))
                cover = rect
            else:
                fm = self.fm
                lab = QtCore.QRectF(box.left(), box.top() - fm.height() - 4,
                                    fm.horizontalAdvance(ln.text) + 8, fm.height() + 2)
                if lab.top() < 0:
                    lab.moveTop(box.bottom() + 2)
                items.append(("ocr", box, lab, ln.text))
                cover = lab
            masks.append((int(cover.left() / sx), int(cover.top() / sy),
                          int(cover.width() / sx) + 1, int(cover.height() / sy) + 1))
        self.items = items
        self.state.set_masks(masks)
        self._apply_mask()
        self.update()

    def _fit_text(self, box, text):
        """It adjusts the font size so that the translation fits into the space occupied by the original. If even a small font size is not enough, it expands the rectangle."""
        rect = box.adjusted(-3, -2, 3, 2)
        px = max(9, int(box.height() * 0.85))
        font = QtGui.QFont(self.font_)
        font.setBold(True)
        while True:
            font.setPixelSize(px)
            tw = QtGui.QFontMetrics(font).horizontalAdvance(text) + 6
            if tw <= rect.width() or px <= 9:
                break
            px -= 1
        if tw > rect.width():
            rect.setWidth(tw)
            if rect.right() > self.width():   # do not go outside the window
                rect.moveRight(max(float(self.width()), rect.width()))
        return rect, font

    def _apply_mask(self):
        """The window shape consists only of what we draw. The rest of the window does not physically exist
(using XShape on X11 or window regions on Windows), so nothing obscures the application,
even when transparency is not working (e.g., due to the absence of a compositor)."""
        region = QtGui.QRegion()
        for it in self.items:
            if it[0] == "tr":
                region = region.united(it[1].toAlignedRect())
            else:
                _, box, lab, _ = it
                b = box.toAlignedRect().adjusted(-2, -2, 2, 2)
                t = 4   # thickness of the frame border in a mask
                region = region.united(QtCore.QRect(b.left(), b.top(), b.width(), t))
                region = region.united(QtCore.QRect(b.left(), b.bottom() - t + 1, b.width(), t))
                region = region.united(QtCore.QRect(b.left(), b.top(), t, b.height()))
                region = region.united(QtCore.QRect(b.right() - t + 1, b.top(), t, b.height()))
                region = region.united(lab.toAlignedRect())
        if region.isEmpty():
            # An empty mask in Qt = no mask = the entire window is visible; we add 1 px in the corner
            region = QtGui.QRegion(0, 0, 1, 1)
        self.setMask(region)

    def show_overlay(self, on):
        if on and not self.visible_flag:
            self.show()
            self.raise_()
            self.visible_flag = True
        elif not on and self.visible_flag:
            self.hide()
            self.visible_flag = False

    def set_result(self, cap_w, cap_h, lines):
        self.cap_size = (max(cap_w, 1), max(cap_h, 1))
        self.lines = lines
        self._rebuild()

    def paintEvent(self, _ev):
        """Draws translations (or OCR frames when in `--display ocr` mode).
        Note: only elements that fall within the mask defined by `_apply_mask()` are visible.
        """
        p = QtGui.QPainter(self)
        p.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_Source)
        p.fillRect(self.rect(), Qt.GlobalColor.transparent)
        p.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_SourceOver)
        p.setRenderHint(QtGui.QPainter.RenderHint.TextAntialiasing)
        for it in self.items:
            if it[0] == "tr":
                _, rect, font, text, bg, fg = it
                p.fillRect(rect, bg) #covers the original text
                p.setFont(font)
                p.setPen(fg)
                p.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
            else:
                _, box, lab, text = it
                p.setFont(self.font_)
                p.setPen(QtGui.QPen(QtGui.QColor(0, 255, 102), 2))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawRect(box)
                p.fillRect(lab, QtGui.QColor(20, 20, 20))
                p.setPen(QtGui.QColor(255, 255, 102))
                p.drawText(lab, Qt.AlignmentFlag.AlignCenter, text)
        p.end()

def build_command(args):
    prog = os.path.expanduser(args.program)
    exe = os.path.abspath(prog)
    if not os.path.exists(exe):
        found = shutil.which(prog)
        if not found:
            sys.exit(f"Program not found: {args.program}")
        exe = found

    if sys.platform != "win32" and exe.lower().endswith(".exe"):
        wine = shutil.which(args.wine)
        if not wine:
            sys.exit(f"The .exe program requires Wine, but it was not found. '{args.wine}' (option --wine).")
        return [wine, exe, *args.program_args], os.path.dirname(exe), os.path.basename(exe)

    if sys.platform == "darwin" and exe.endswith(".app") and os.path.isdir(exe):
        with open(os.path.join(exe, "Contents", "Info.plist"), "rb") as f:
            binary = plistlib.load(f)["CFBundleExecutable"]
        exe = os.path.join(exe, "Contents", "MacOS", binary)

    return [exe, *args.program_args], os.path.dirname(exe), os.path.basename(exe)

XWAYLAND_ENV = {
    "GDK_BACKEND": "x11",                      # GTK 3/4
    "QT_QPA_PLATFORM": "xcb",                  # Qt 5/6
    "SDL_VIDEODRIVER": "x11",                  # SDL2 
    "SDL_VIDEO_DRIVER": "x11",                 # SDL3
    "MOZ_ENABLE_WAYLAND": "0",                 # Firefox
    "ELECTRON_OZONE_PLATFORM_HINT": "x11",     # Electron
    "_JAVA_AWT_WM_NONREPARENTING": "1",        # Java/AWT 
}

def child_env(args, via_wine=False):
    env = dict(ORIG_ENV)
    if via_wine:
        return env
    if sys.platform.startswith("linux") and is_wayland_session() \
            and not args.native_wayland and ORIG_ENV.get("DISPLAY"):
        env.update(XWAYLAND_ENV)
        print("Wayland: launching the program via XWayland (disable: --native-wayland)")
    return env


def process_tree_pids(pid):
    try:
        p = psutil.Process(pid)
        return {pid} | {c.pid for c in p.children(recursive=True)}
    except psutil.Error:
        return set()

WINE_LOADERS = {"wine", "wine64", "wine-preloader", "wine64-preloader"}

def pids_by_exe_name(exe_name):
    """Processes with the same filename – useful for Wine/Proton, where a game is not always a child of the launched process."""
    target = exe_name.lower()
    skip = {OWN_PID, os.getppid()}
    out = set()
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            if p.info["pid"] in skip:
                continue
            cmd = p.info["cmdline"] or []
            names = {(p.info["name"] or "").lower()}
            if cmd:
                first = ntpath.basename(cmd[0]).lower()
                names.add(first)
                if first in WINE_LOADERS and len(cmd) > 1:
                    names.add(ntpath.basename(cmd[1]).lower())
            if target in names:
                out.add(p.info["pid"])
        except (psutil.Error, TypeError):
            continue
    return out


def parse_args():
    p = argparse.ArgumentParser(
        prog="get_view",
        description="It launches the program, captures an image of its window every half second, "
"reads the text (OCR), and displays it on a transparent overlay.")
    p.add_argument("program", help="path to the program (.exe; on Linux, .exe files are run via Wine)")
    p.add_argument("program_args", nargs=argparse.REMAINDER, help="arguments for the program")
    p.add_argument("--interval", type=float, default=0.5, help="how often (in seconds) should a dump occur (0.5)")
    p.add_argument("--lang", default="eng", help="languages, e.g., eng, pol, pol+eng")
    p.add_argument("--ocr", choices=["auto", "easyocr", "tesseract"], default="auto",
                   help="OCR engine (auto = easyocr if installed, otherwise tesseract)")
    p.add_argument("--min-conf", type=float, default=None,
                   help="minimum line confidence in %% (default: tesseract 60, easyocr 40)")
    p.add_argument("--stable", type=int, default=2,
                   help="for how many consecutive frames must the text be visible in order for it to be displayed "
"(1 = immediately; a higher number results in fewer false detections)")
    p.add_argument("--roi", help="OCR on a specific portion of the window only: x, y, width, height as fractions from 0 to 1; "
"e.g., 0, 0.7, 1, 0.3 = the bottom 30% (captions/text)")
    p.add_argument("--psm", type=int, default=None,
                   help="Tesseract: segmentation mode (3 = automatic, 6 = single block, "
"11 = scattered words)")
    p.add_argument("--ocr-max-side", type=int, default=1280,
                   help="EasyOCR: resize the frame to this number of pixels on the longer side (for speed)")
    p.add_argument("--display", choices=["translate", "ocr"], default="translate",
                   help="translate = translation in place of the original, "
                       "ocr = frames containing recognized text (without a server)")
    p.add_argument("--server", default="http://127.0.0.1:8000", help="translation server address")
    p.add_argument("--endpoint", default="/translate", help="API path on the server")
    p.add_argument("--server-format", choices=["argos", "simple", "libretranslate"],
                   default="argos",
                   help="server API format (argos: {language_from, language_to, text})")
    p.add_argument("--source", default=None,
                   help="source language for the server, e.g., en (default: the first one from --lang)")
    p.add_argument("--target", default="pl", help="target language of the translation (e.g., pl)")
    p.add_argument("--server-timeout", type=float, default=3.0,
                   help="server response time limit in seconds")
    p.add_argument("--api-key", help="API key (e.g., for LibreTranslate)")
    p.add_argument("--server-parallel", type=int, default=4,
                   help="how many lines to translate at once (Argos format: separate requests)")
    p.add_argument("--backend", choices=["auto", "x11", "portal"], default="auto",
                   help="Linux: capture method (auto = X11/Wayland, and on Wayland "
                   "backup portal)")
    p.add_argument("--wayland-source", choices=["monitor", "window"], default="monitor",
                   help="Wayland/portal: shared screen (overlay works) or window "
                   "(text in terminal only – window position cannot be determined)")
    p.add_argument("--native-wayland", action="store_true",
                   help="Wayland: DO NOT force XWayland for the program being launched "
                   "(then portal capture)")
    p.add_argument("--x11-redirect", action="store_true",
                   help="X11 without a compositor: force XComposite redirection so that an "
                   "obscured window displays correctly (do NOT use on XWayland)")
    p.add_argument("--x11-wait", type=float, default=10.0,
                   help="Wayland: how many seconds to wait for an XWayland window before using a portal")
    p.add_argument("--wine", default=os.environ.get("WINE", "wine"),
                   help="Linux/macOS: Wine command for running .exe files")
    p.add_argument("--capture", choices=["auto", "printwindow", "screen"], default="auto",
                   help="Windows: window capture method")
    p.add_argument("--title", help="window title regex (for cases where the program is a launcher that starts the game separately)")
    p.add_argument("--wait", type=float, default=60.0, help="how many seconds to wait for the window")
    p.add_argument("--always-show", action="store_true",
                   help="show the overlay even when the program window is not active")
    p.add_argument("--kill-on-exit", action="store_true", help="close the program upon exit")
    p.add_argument("--save-dir", help="save each frame as a PNG to this directory")
    p.add_argument("--tesseract", help="path to the Tesseract program")
    return p.parse_args()



# Main loop
def main():
    args = parse_args()
    if args.save_dir:
        os.makedirs(args.save_dir, exist_ok=True)
    title_re = re.compile(args.title, re.IGNORECASE) if args.title else None

    try:
        engine = make_engine(args)
        parse_roi(args.roi)
    except Exception as e:
        sys.exit(f"OCR: {e}")
    translator = Translator(args) if args.display == "translate" else None

    app = QtWidgets.QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    try:
        backend = select_backend(args)
    except Exception as e:
        sys.exit(f"Unable to prepare capture: {e}")
    print(f"System: {sys.platform}, backend: {backend.name}")

    cmd, cwd, exe_name = build_command(args)
    print("Launching:", " ".join(cmd))
    via_wine = sys.platform != "win32" and exe_name.lower().endswith(".exe")
    proc = subprocess.Popen(cmd, cwd=cwd or None, env=child_env(args, via_wine))

    state = SharedState()
    results = queue.Queue()
    overlay = Overlay(state, args.display)
    try:
        backend.prepare_overlay(int(overlay.winId()))
    except Exception as e:
        print(f"[overlay] {e}", file=sys.stderr)

    known_pids = {proc.pid}
    alive = {proc.pid}
    started = time.monotonic()
    t = {"search": 0.0, "raise": 0.0, "lost": None}
    seen = {"window": False}

    def shutdown():
        state.stop.set()
        if args.kill_on_exit:
            for pid in alive:
                try:
                    psutil.Process(pid).kill()
                except psutil.Error:
                    pass
        app.quit()

    def tick():
        nonlocal alive
        if state.stop.is_set():
            shutdown()
            return
        now = time.monotonic()
        h = state.get_handle()
        try:
            """researching for the window - games change windows (splash screen -> menu -> game)"""
            if now - t["search"] > 1.0:
                t["search"] = now
                for pid in list(known_pids):
                    known_pids.update(process_tree_pids(pid))
                known_pids.update(pids_by_exe_name(exe_name))
                alive = {p for p in known_pids if psutil.pid_exists(p)}
                new_h = backend.find_window(alive, title_re)
                if new_h:
                    t["lost"] = None
                if new_h and new_h != h:
                    h = new_h
                    state.set_handle(h)
                    seen["window"] = True
                    print(f"Window: {h} \"{backend.window_title(h)}\"")
                elif not backend.is_valid(h):
                    h = None
                    state.set_handle(None)
                    if t["lost"] is None:
                        t["lost"] = now
                    gone = (not alive) if title_re is None else (now - t["lost"] > 5.0)
                    if gone and (seen["window"] or title_re is None):
                        print("The program has finished running.")
                        shutdown()
                        return
                    if not seen["window"] and now - started > args.wait:
                        print(f"No window found within the sequence {args.wait:.0f} s "
                              f"(try --title \"title fragment\").")
                        shutdown()
                        return

            # the overlay follows the window
            geom = None
            if h and backend.is_valid(h) and not backend.is_minimized(h):
                geom = backend.geometry(h)
            if geom and geom[2] > 0 and geom[3] > 0:
                overlay.place(*geom)
                fg = backend.is_foreground(h, alive)
                overlay.show_overlay(args.always_show or fg is None or fg)
                if overlay.visible_flag and now - t["raise"] > 1.0:
                    t["raise"] = now
                    overlay.raise_()
            else:
                overlay.show_overlay(False)
        except Exception as e:
            print(f"[gui] {type(e).__name__}: {e}", file=sys.stderr)
            if isinstance(e, RuntimeError) and "portal" in str(e):
                shutdown()
                return

        latest = None
        while True:
            try:
                latest = results.get_nowait()
            except queue.Empty:
                break
        if latest:
            overlay.set_result(*latest)

    signal.signal(signal.SIGINT, lambda *_: QtCore.QTimer.singleShot(0, shutdown))
    timer = QtCore.QTimer()
    timer.timeout.connect(tick)
    timer.start(50)

    CaptureWorker(backend, engine, translator, state, args, results).start()
    print("It works. Ctrl+C in the terminal terminates it.")
    app.exec()
    state.stop.set()


if __name__ == "__main__":
    main()
