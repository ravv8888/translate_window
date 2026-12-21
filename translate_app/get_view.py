"""
get_view.py - uruchamia program, co 0.5 s pobiera obraz jego okna, rozpoznaje
tekst (OCR), wysyła go do serwera tłumaczeń (domyślnie http://127.0.0.1:8000)
i rysuje tłumaczenie w miejscu oryginalnego tekstu na przezroczystej nakładce.

Działa na: Windows, Linux (X11, Wayland/XWayland, Wayland przez portal), macOS.
Sposób przechwytywania wybierany jest na podstawie sys.platform
(patrz capture_backends.select_backend).

Użycie:
    python get_view.py program.exe [argumenty programu...]
    get_view.exe program.exe
    python get_view.py --lang pol+eng ~/Gry/gra.exe        # Linux: .exe -> przez Wine
    python get_view.py /Applications/Gra.app                 # macOS
"""
import os
import sys

# Środowisko sprzed naszych zmian - dostaje je uruchamiany program,
# żeby ustawienia Qt nakładki nie wpływały na niego.
ORIG_ENV = dict(os.environ)

# --- ustawienia Qt: MUSZĄ być ustawione przed importem PySide6/PyQt6 ----------------
if sys.platform.startswith("linux") and os.environ.get("DISPLAY"):
    # Nakładka jako okno X11 (także przez XWayland): na czystym Waylandzie
    # aplikacja nie może sama ustawić pozycji swojego okna.
    os.environ.setdefault("QT_QPA_PLATFORM", "xcb")
if sys.platform == "win32" or sys.platform.startswith("linux"):
    # współrzędne Qt = fizyczne piksele, tak jak zwracają je WinAPI / X11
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
# opencv-python (wersja nie-headless) ustawia przy imporcie ścieżkę do SWOICH wtyczek Qt5,
# co psuje PySide6 ("Could not load the Qt platform plugin xcb"). Usuwamy ją.
if "cv2" in os.environ.get("QT_QPA_PLATFORM_PLUGIN_PATH", ""):
    os.environ.pop("QT_QPA_PLATFORM_PLUGIN_PATH")
if "cv2" in os.environ.get("QT_QPA_FONTDIR", ""):
    os.environ.pop("QT_QPA_FONTDIR")
import numpy as np
import psutil
try:
    from PySide6 import QtCore, QtGui, QtWidgets          # Python <= 3.13
except ImportError:
    from PyQt6 import QtCore, QtGui, QtWidgets            # np. Python 3.14

from capture_backends import OWN_PID, is_wayland_session, select_backend
from ocr_engines import StabilityFilter, make_engine, parse_roi, read_with_roi
from translator import Translator

Qt = QtCore.Qt


def sample_colors(img, ln, pad=3):
    """Kolor tła wokół tekstu (mediana pikseli z obrzeża ramki) i kontrastowy kolor
    napisu - żeby tłumaczenie zakrywało oryginał i wyglądało jak część obrazu."""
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


# --------------------------------------------------------------------------
# Stan współdzielony między wątkiem GUI a wątkiem przechwytywania
# --------------------------------------------------------------------------
class SharedState:
    def __init__(self):
        self.lock = threading.Lock()
        self.handle = None
        self.masks = []          # prostokąty naszych etykiet (w pikselach zrzutu)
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
                            # zrzut całego ekranu zawiera naszą nakładkę - zamaluj etykiety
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
                        # obraz bez zmian -> ten sam wynik, ale przechodzi przez filtr
                        # stabilności, żeby nieruchomy tekst też się w końcu pokazał
                        lines = self.stable(raw)
                        if self.translator is not None:
                            self.translator.translate(lines)   # tylko nowe teksty idą do serwera
                        texts = [(ln.text, ln.translation) for ln in lines]
                        if texts != prev_texts:
                            prev_texts = texts
                            for ln in lines:
                                sample_colors(img, ln)
                            self.out_q.put((img.shape[1], img.shape[0], lines))
                            print(f"\n[{time.strftime('%H:%M:%S')}] tekst w oknie "
                                  f"({len(lines)} linii):")
                            for ln in lines:
                                tr = f"  ->  {ln.translation}" if ln.translation else ""
                                print(f"  ({ln.x:4d},{ln.y:4d}) {ln.conf:5.1f}%  {ln.text}{tr}")
                            sys.stdout.flush()
            except Exception as e:
                print(f"[capture] {type(e).__name__}: {e}", file=sys.stderr)
            self.state.stop.wait(max(0.0, args.interval - (time.monotonic() - t0)))


# --------------------------------------------------------------------------
# Przezroczysta nakładka (Qt) - działa na Windows, X11/XWayland i macOS
# --------------------------------------------------------------------------
class Overlay(QtWidgets.QWidget):
    def __init__(self, state, display):
        flags = (Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool
                 | Qt.WindowType.WindowTransparentForInput | Qt.WindowType.WindowDoesNotAcceptFocus)
        if sys.platform.startswith("linux"):
            flags |= Qt.WindowType.X11BypassWindowManagerHint   # menedżer okien jej nie przesuwa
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

        self.display = display   # "translate" albo "ocr"
        self.items = []          # elementy do narysowania, w pikselach nakładki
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
        """Wylicza, co i gdzie narysować, oraz kształt okna (maskę)."""
        sx = self.width() / self.cap_size[0]
        sy = self.height() / self.cap_size[1]
        items, masks = [], []
        for ln in self.lines:
            box = QtCore.QRectF(ln.x * sx, ln.y * sy, ln.w * sx, ln.h * sy)
            if self.display == "translate":
                if not ln.translation:
                    continue          # brak tłumaczenia -> zostaje widoczny oryginał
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
        """Dobiera wielkość czcionki tak, żeby tłumaczenie zmieściło się w miejscu
        oryginału. Gdy nawet mała czcionka nie wystarcza - poszerza prostokąt."""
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
            if rect.right() > self.width():          # nie wychodź poza okno
                rect.moveRight(max(float(self.width()), rect.width()))
        return rect, font

    def _apply_mask(self):
        """Kształt okna = tylko to, co rysujemy. Reszta okna fizycznie nie istnieje
        (XShape na X11, regiony okna na Windows), więc nic nie zasłania programu,
        nawet gdy przezroczystość nie działa (brak kompozytora)."""
        region = QtGui.QRegion()
        for it in self.items:
            if it[0] == "tr":
                region = region.united(it[1].toAlignedRect())
            else:
                _, box, lab, _ = it
                b = box.toAlignedRect().adjusted(-2, -2, 2, 2)
                t = 4   # grubość pasa ramki w masce
                region = region.united(QtCore.QRect(b.left(), b.top(), b.width(), t))
                region = region.united(QtCore.QRect(b.left(), b.bottom() - t + 1, b.width(), t))
                region = region.united(QtCore.QRect(b.left(), b.top(), t, b.height()))
                region = region.united(QtCore.QRect(b.right() - t + 1, b.top(), t, b.height()))
                region = region.united(lab.toAlignedRect())
        if region.isEmpty():
            # pusta maska w Qt = brak maski = całe okno widoczne; dajemy 1 px w rogu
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
        """Rysuje tłumaczenia (albo ramki OCR w trybie --display ocr).
        Uwaga: widać tylko to, co mieści się w masce z _apply_mask()."""
        p = QtGui.QPainter(self)
        p.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_Source)
        p.fillRect(self.rect(), Qt.GlobalColor.transparent)
        p.setCompositionMode(QtGui.QPainter.CompositionMode.CompositionMode_SourceOver)
        p.setRenderHint(QtGui.QPainter.RenderHint.TextAntialiasing)
        for it in self.items:
            if it[0] == "tr":
                _, rect, font, text, bg, fg = it
                p.fillRect(rect, bg)                 # zakrywa oryginalny tekst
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


# --------------------------------------------------------------------------
# Uruchamianie programu i śledzenie jego procesów
# --------------------------------------------------------------------------
def build_command(args):
    prog = os.path.expanduser(args.program)
    exe = os.path.abspath(prog)
    if not os.path.exists(exe):
        found = shutil.which(prog)
        if not found:
            sys.exit(f"Nie znaleziono programu: {args.program}")
        exe = found

    if sys.platform != "win32" and exe.lower().endswith(".exe"):
        wine = shutil.which(args.wine)
        if not wine:
            sys.exit(f"Program .exe wymaga Wine, a nie znaleziono '{args.wine}' (opcja --wine).")
        return [wine, exe, *args.program_args], os.path.dirname(exe), os.path.basename(exe)

    if sys.platform == "darwin" and exe.endswith(".app") and os.path.isdir(exe):
        with open(os.path.join(exe, "Contents", "Info.plist"), "rb") as f:
            binary = plistlib.load(f)["CFBundleExecutable"]
        exe = os.path.join(exe, "Contents", "MacOS", binary)

    return [exe, *args.program_args], os.path.dirname(exe), os.path.basename(exe)


# Zmienne, które każą popularnym bibliotekom otworzyć okno przez XWayland
# zamiast natywnie w Waylandzie - wtedy działa XComposite i nakładka nad oknem.
XWAYLAND_ENV = {
    "GDK_BACKEND": "x11",                      # GTK 3/4
    "QT_QPA_PLATFORM": "xcb",                  # Qt 5/6
    "SDL_VIDEODRIVER": "x11",                  # SDL2 (gry)
    "SDL_VIDEO_DRIVER": "x11",                 # SDL3
    "MOZ_ENABLE_WAYLAND": "0",                 # Firefox
    "ELECTRON_OZONE_PLATFORM_HINT": "x11",     # Electron
    "_JAVA_AWT_WM_NONREPARENTING": "1",        # Java/AWT pod niektórymi WM
}


def child_env(args, via_wine=False):
    env = dict(ORIG_ENV)
    if via_wine:
        # Programy pod Wine to programy Windows: Wine i tak otwiera okna przez X11,
        # a zmienne typu SDL_VIDEODRIVER=x11 trafiłyby do WINDOWSOWYCH bibliotek
        # (SDL, Qt) gry, które takiego sterownika nie mają -> gra nie uruchamia grafiki
        # (np. Ren'Py: 'NoneType' object has no attribute 'screenshot').
        return env
    if sys.platform.startswith("linux") and is_wayland_session() \
            and not args.native_wayland and ORIG_ENV.get("DISPLAY"):
        env.update(XWAYLAND_ENV)
        print("Wayland: uruchamiam program przez XWayland (wyłącz: --native-wayland)")
    return env


def process_tree_pids(pid):
    try:
        p = psutil.Process(pid)
        return {pid} | {c.pid for c in p.children(recursive=True)}
    except psutil.Error:
        return set()


WINE_LOADERS = {"wine", "wine64", "wine-preloader", "wine64-preloader"}


def pids_by_exe_name(exe_name):
    """Procesy o tej samej nazwie pliku - przydatne pod Wine/Proton, gdzie gra
    nie zawsze jest potomkiem uruchomionego procesu."""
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
                first = ntpath.basename(cmd[0]).lower()   # ntpath: obsługuje / i \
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
        description="Uruchamia program, co pół sekundy pobiera obraz jego okna, "
                    "odczytuje tekst (OCR) i pokazuje go na przezroczystej nakładce.")
    p.add_argument("program", help="ścieżka do programu (.exe, na Linuksie .exe idzie przez Wine)")
    p.add_argument("program_args", nargs=argparse.REMAINDER, help="argumenty dla programu")
    p.add_argument("--interval", type=float, default=0.5, help="co ile sekund zrzut (0.5)")
    p.add_argument("--lang", default="eng", help="języki, np. eng, pol, pol+eng")
    p.add_argument("--ocr", choices=["auto", "easyocr", "tesseract"], default="auto",
                   help="silnik OCR (auto = easyocr jeśli zainstalowany, inaczej tesseract)")
    p.add_argument("--min-conf", type=float, default=None,
                   help="minimalna pewność LINII w %% (domyślnie: tesseract 60, easyocr 40)")
    p.add_argument("--stable", type=int, default=2,
                   help="ile kolejnych klatek tekst musi być widoczny, żeby go pokazać "
                        "(1 = od razu, więcej = mniej fałszywych wykryć)")
    p.add_argument("--roi", help="OCR tylko na fragmencie okna: x,y,szer,wys jako ułamki 0..1, "
                                 "np. 0,0.7,1,0.3 = dolne 30%% (napisy)")
    p.add_argument("--psm", type=int, default=None,
                   help="Tesseract: tryb segmentacji (3 = automatyczny, 6 = jeden blok, "
                        "11 = rozproszone słowa)")
    p.add_argument("--ocr-max-side", type=int, default=1280,
                   help="EasyOCR: zmniejsz klatkę do tylu pikseli dłuższego boku (szybkość)")
    p.add_argument("--display", choices=["translate", "ocr"], default="translate",
                   help="translate = tłumaczenie w miejscu oryginału, "
                        "ocr = ramki z rozpoznanym tekstem (bez serwera)")
    p.add_argument("--server", default="http://127.0.0.1:8000", help="adres serwera tłumaczeń")
    p.add_argument("--endpoint", default="/translate", help="ścieżka API na serwerze")
    p.add_argument("--server-format", choices=["argos", "simple", "libretranslate"],
                   default="argos",
                   help="format API serwera (argos: {language_from, language_to, text})")
    p.add_argument("--source", default=None,
                   help="język źródłowy dla serwera, np. en (domyślnie: pierwszy z --lang)")
    p.add_argument("--target", default="pl", help="język docelowy tłumaczenia (np. pl)")
    p.add_argument("--server-timeout", type=float, default=3.0,
                   help="limit czasu odpowiedzi serwera w sekundach")
    p.add_argument("--api-key", help="klucz API (np. dla LibreTranslate)")
    p.add_argument("--server-parallel", type=int, default=4,
                   help="ile linii tłumaczyć naraz (format argos: osobne zapytania)")
    p.add_argument("--backend", choices=["auto", "x11", "portal"], default="auto",
                   help="Linux: sposób przechwytywania (auto = X11/XWayland, a na Waylandzie "
                        "zapasowo portal)")
    p.add_argument("--wayland-source", choices=["monitor", "window"], default="monitor",
                   help="Wayland/portal: udostępniany ekran (nakładka działa) albo okno "
                        "(tylko tekst w terminalu - pozycji okna nie da się poznać)")
    p.add_argument("--native-wayland", action="store_true",
                   help="Wayland: NIE wymuszaj XWayland dla uruchamianego programu "
                        "(wtedy przechwytywanie przez portal)")
    p.add_argument("--x11-redirect", action="store_true",
                   help="X11 bez kompozytora: wymuś przekierowanie XComposite, żeby "
                        "zasłonięte okno dawało poprawny obraz (na XWayland NIE używać)")
    p.add_argument("--x11-wait", type=float, default=10.0,
                   help="Wayland: ile sekund szukać okna XWayland, zanim użyć portalu")
    p.add_argument("--wine", default=os.environ.get("WINE", "wine"),
                   help="Linux/macOS: polecenie Wine do uruchamiania .exe")
    p.add_argument("--capture", choices=["auto", "printwindow", "screen"], default="auto",
                   help="Windows: metoda przechwytywania okna")
    p.add_argument("--title", help="regex tytułu okna (gdy program to launcher odpalający grę osobno)")
    p.add_argument("--wait", type=float, default=60.0, help="ile sekund czekać na okno")
    p.add_argument("--always-show", action="store_true",
                   help="pokazuj nakładkę także, gdy okno programu nie jest aktywne")
    p.add_argument("--kill-on-exit", action="store_true", help="zamknij program przy wyjściu")
    p.add_argument("--save-dir", help="zapisuj każdą klatkę jako PNG do tego katalogu")
    p.add_argument("--tesseract", help="ścieżka do programu tesseract")
    return p.parse_args()


# --------------------------------------------------------------------------
# Główna pętla
# --------------------------------------------------------------------------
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
        sys.exit(f"Nie da się przygotować przechwytywania: {e}")
    print(f"System: {sys.platform}, backend: {backend.name}")

    cmd, cwd, exe_name = build_command(args)
    print("Uruchamiam:", " ".join(cmd))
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
            # (ponowne) szukanie okna - gry zmieniają okna (splash -> menu -> gra)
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
                    print(f"Okno: {h} \"{backend.window_title(h)}\"")
                elif not backend.is_valid(h):
                    h = None
                    state.set_handle(None)
                    if t["lost"] is None:
                        t["lost"] = now
                    gone = (not alive) if title_re is None else (now - t["lost"] > 5.0)
                    if gone and (seen["window"] or title_re is None):
                        print("Program zakończył działanie.")
                        shutdown()
                        return
                    if not seen["window"] and now - started > args.wait:
                        print(f"Nie znaleziono okna w ciągu {args.wait:.0f} s "
                              f"(spróbuj --title \"fragment tytułu\").")
                        shutdown()
                        return

            # nakładka podąża za oknem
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

    # Ctrl+C w terminalu - timer co 50 ms daje Pythonowi szansę obsłużyć sygnał
    signal.signal(signal.SIGINT, lambda *_: QtCore.QTimer.singleShot(0, shutdown))
    timer = QtCore.QTimer()
    timer.timeout.connect(tick)
    timer.start(50)

    CaptureWorker(backend, engine, translator, state, args, results).start()
    print("Działa. Ctrl+C w terminalu kończy.")
    app.exec()
    state.stop.set()


if __name__ == "__main__":
    main()
