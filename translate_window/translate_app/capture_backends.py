"""
capture_backends.py - przechwytywanie obrazu okna, osobno dla każdego systemu.

select_backend() sprawdza sys.platform i zwraca właściwy backend:
    win32   -> WindowsBackend   (PrintWindow, zapasowo zrzut ekranu przez mss)
    linux   -> LinuxBackend     (X11/XWayland: XComposite;
                                 czysty Wayland: portal ScreenCast + PipeWire)
    darwin  -> MacBackend       (Quartz CGWindowListCreateImage)

Każdy backend ma ten sam interfejs (BaseBackend), więc reszta programu
(OCR, nakładka) nie musi wiedzieć, na jakim systemie działa.
"""
import ctypes
import os
import random
import sys
import threading
import time

import cv2
import numpy as np

OWN_PID = os.getpid()


def select_backend(args):
    if sys.platform == "win32":          # również 64-bitowy Windows zgłasza się jako "win32"
        return WindowsBackend(args)
    elif sys.platform.startswith("linux"):
        return LinuxBackend(args)
    elif sys.platform == "darwin":
        return MacBackend(args)
    raise RuntimeError(f"Nieobsługiwany system: {sys.platform}")


def is_wayland_session():
    return bool(os.environ.get("WAYLAND_DISPLAY")) or \
        os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"


def _bgra_rows_to_bgr(data, w, h):
    """Bufor 32-bit (BGRA/BGRX), być może z wyrównaniem wierszy -> obraz BGR."""
    buf = np.frombuffer(data, dtype=np.uint8)
    stride = len(buf) // h
    img = buf[:h * stride].reshape(h, stride)[:, :w * 4].reshape(h, w, 4)
    return cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)


class BaseBackend:
    """Wspólny interfejs. 'handle' to identyfikator okna, zależny od backendu."""
    name = "base"
    captures_overlay = False  # True = na zrzutach widać naszą nakładkę (trzeba ją maskować)

    def find_window(self, pids, title_re):
        return None

    def window_title(self, handle):
        return ""

    def is_valid(self, handle):
        return False

    def is_minimized(self, handle):
        return False

    def geometry(self, handle):
        """(x, y, w, h) obszaru okna we współrzędnych nakładki albo None."""
        return None

    def grab(self, handle):
        """Obraz okna jako BGR (numpy) albo None."""
        return None

    def is_foreground(self, handle, pids):
        """True/False, albo None gdy nie da się tego sprawdzić."""
        return None

    def prepare_overlay(self, win_id):
        pass


# ==========================================================================
# WINDOWS
# ==========================================================================
class WindowsBackend(BaseBackend):
    name = "windows"

    def __init__(self, args):
        import win32con
        import win32gui
        import win32process
        import win32ui
        from ctypes import wintypes
        self.wc, self.wg, self.wp, self.wu = win32con, win32gui, win32process, win32ui

        u = ctypes.WinDLL("user32", use_last_error=True)
        u.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
        u.PrintWindow.restype = wintypes.BOOL
        u.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        u.SetWindowDisplayAffinity.restype = wintypes.BOOL
        self.user32 = u
        self.method = args.capture
        self._local = threading.local()

    PW_CLIENTONLY = 0x1
    PW_RENDERFULLCONTENT = 0x2        # Win 8.1+: działa też z DirectX/Chromium
    WDA_EXCLUDEFROMCAPTURE = 0x11     # Win 10 2004+

    def find_window(self, pids, title_re):
        wg, wc, wp = self.wg, self.wc, self.wp
        best, best_area = None, 0

        def cb(hwnd, _):
            nonlocal best, best_area
            if not wg.IsWindowVisible(hwnd) or wg.GetWindow(hwnd, wc.GW_OWNER):
                return True
            _, wpid = wp.GetWindowThreadProcessId(hwnd)
            if wpid == OWN_PID:
                return True
            if title_re is not None:
                if not title_re.search(wg.GetWindowText(hwnd)):
                    return True
            elif wpid not in pids:
                return True
            l, t, r, b = wg.GetClientRect(hwnd)
            if r - l >= 50 and b - t >= 50 and (r - l) * (b - t) > best_area:
                best, best_area = hwnd, (r - l) * (b - t)
            return True

        try:
            wg.EnumWindows(cb, None)
        except Exception:
            pass
        return best

    def window_title(self, h):
        return self.wg.GetWindowText(h)

    def is_valid(self, h):
        return bool(h) and bool(self.wg.IsWindow(h))

    def is_minimized(self, h):
        return bool(self.wg.IsIconic(h))

    def geometry(self, h):
        l, t, r, b = self.wg.GetClientRect(h)
        x, y = self.wg.ClientToScreen(h, (0, 0))
        return x, y, r - l, b - t

    def _printwindow(self, hwnd, w, h):
        wg, wu = self.wg, self.wu
        hwnd_dc = wg.GetWindowDC(hwnd)
        src = wu.CreateDCFromHandle(hwnd_dc)
        mem = src.CreateCompatibleDC()
        bmp = wu.CreateBitmap()
        try:
            bmp.CreateCompatibleBitmap(src, w, h)
            mem.SelectObject(bmp)
            if not self.user32.PrintWindow(hwnd, mem.GetSafeHdc(),
                                           self.PW_CLIENTONLY | self.PW_RENDERFULLCONTENT):
                return None
            return _bgra_rows_to_bgr(bmp.GetBitmapBits(True), w, h)
        except Exception:
            return None
        finally:
            try:
                wg.DeleteObject(bmp.GetHandle())
            except Exception:
                pass
            mem.DeleteDC()
            src.DeleteDC()
            wg.ReleaseDC(hwnd, hwnd_dc)

    def grab(self, h):
        x, y, w, hh = self.geometry(h)
        if w <= 0 or hh <= 0:
            return None
        img = None
        if self.method in ("auto", "printwindow"):
            img = self._printwindow(h, w, hh)
            if img is not None and img.max() < 8:   # czarny obraz (pełny ekran / Vulkan)
                img = None
        if img is None and self.method in ("auto", "screen"):
            import mss
            sct = getattr(self._local, "sct", None)
            if sct is None:
                sct = self._local.sct = mss.mss()
            shot = sct.grab({"left": x, "top": y, "width": w, "height": hh})
            img = cv2.cvtColor(np.asarray(shot), cv2.COLOR_BGRA2BGR)
        return img

    def is_foreground(self, h, pids):
        fg = self.wg.GetForegroundWindow()
        if not fg:
            return False
        if fg == h:
            return True
        _, pid = self.wp.GetWindowThreadProcessId(fg)
        return pid in pids

    def prepare_overlay(self, win_id):
        wg, wc = self.wg, self.wc
        ex = wg.GetWindowLong(win_id, wc.GWL_EXSTYLE)
        ex |= wc.WS_EX_LAYERED | wc.WS_EX_TRANSPARENT | wc.WS_EX_TOOLWINDOW | wc.WS_EX_NOACTIVATE
        wg.SetWindowLong(win_id, wc.GWL_EXSTYLE, ex)
        # nakładka niewidoczna dla zrzutów ekranu -> OCR nie czyta własnych napisów
        self.user32.SetWindowDisplayAffinity(win_id, self.WDA_EXCLUDEFROMCAPTURE)


# ==========================================================================
# LINUX - X11 (działa też na Waylandzie dla okien XWayland, np. gier pod Wine/Proton)
# ==========================================================================
class X11Backend(BaseBackend):
    name = "x11"

    def __init__(self, args):
        from Xlib import X, Xatom, display, error
        self.X, self.Xatom, self.xdisplay, self.xerror = X, Xatom, display, error
        self._local = threading.local()
        self.force_redirect = getattr(args, "x11_redirect", False)
        d = self._dpy()  # sprawdza od razu, czy da się połączyć z serwerem X
        self.has_composite = d.has_extension("Composite")

    # osobne połączenie z X dla każdego wątku (python-xlib nie jest wątkowo bezpieczny)
    def _dpy(self):
        d = getattr(self._local, "d", None)
        if d is None:
            d = self._local.d = self.xdisplay.Display()
            self._local.atoms = {}
            self._local.redirected = set()
            if d.has_extension("Composite"):
                try:
                    d.composite_query_version()
                except Exception:
                    pass
        return d

    def _atom(self, name):
        d = self._dpy()  # tworzy też self._local.atoms dla tego wątku
        atoms = self._local.atoms
        if name not in atoms:
            atoms[name] = d.intern_atom(name)
        return atoms[name]

    def _win(self, wid):
        return self._dpy().create_resource_object("window", wid)

    def _root(self):
        return self._dpy().screen().root

    def _prop(self, win, name, ptype=None):
        try:
            p = win.get_full_property(self._atom(name),
                                      ptype if ptype is not None else self.X.AnyPropertyType)
            return p.value if p is not None else None
        except self.xerror.XError:
            return None

    def _pid_of(self, win):
        v = self._prop(win, "_NET_WM_PID", self.Xatom.CARDINAL)
        return int(v[0]) if v is not None and len(v) else None

    def _top_windows(self):
        v = self._prop(self._root(), "_NET_CLIENT_LIST")
        if v is not None and len(v):
            return [int(x) for x in v]
        # bez menedżera okien zgodnego z EWMH: dzieci roota (i ich dzieci)
        out = []
        for c in self._root().query_tree().children:
            out.append(c.id)
            try:
                out.extend(cc.id for cc in c.query_tree().children)
            except self.xerror.XError:
                pass
        return out

    def window_title(self, wid):
        w = self._win(wid)
        v = self._prop(w, "_NET_WM_NAME")
        if v is None:
            v = self._prop(w, "WM_NAME")
        if v is None:
            return ""
        return v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)

    def find_window(self, pids, title_re):
        best, best_area = None, 0
        for wid in self._top_windows():
            try:
                w = self._win(wid)
                if w.get_attributes().map_state != self.X.IsViewable:
                    continue
                pid = self._pid_of(w)
                if pid == OWN_PID:
                    continue
                if title_re is not None:
                    if not title_re.search(self.window_title(wid)):
                        continue
                elif pid not in pids:
                    continue
                g = w.get_geometry()
                if g.width >= 50 and g.height >= 50 and g.width * g.height > best_area:
                    best, best_area = wid, g.width * g.height
            except self.xerror.XError:
                continue
        return best

    def is_valid(self, wid):
        if not wid:
            return False
        try:
            self._win(wid).get_geometry()
            return True
        except self.xerror.XError:
            return False

    def is_minimized(self, wid):
        try:
            w = self._win(wid)
            if w.get_attributes().map_state != self.X.IsViewable:
                return True
            st = self._prop(w, "_NET_WM_STATE")
            return st is not None and self._atom("_NET_WM_STATE_HIDDEN") in list(st)
        except self.xerror.XError:
            return True

    def geometry(self, wid):
        w = self._win(wid)
        g = w.get_geometry()
        pos = self._root().translate_coords(w, 0, 0)
        return pos.x, pos.y, g.width, g.height

    def grab(self, wid):
        X = self.X
        w = self._win(wid)
        g = w.get_geometry()
        if g.width <= 0 or g.height <= 0:
            return None
        raw = None
        if self.has_composite and self.force_redirect:
            # Wymuszone przekierowanie XComposite - tylko dla X11 BEZ kompozytora.
            # Na XWayland / z kompozytorem psuje wyświetlanie (np. biały ekran w VLC),
            # a nie jest potrzebne: okna i tak mają własne bufory.
            try:
                if wid not in self._local.redirected:
                    w.composite_redirect_window(1)   # 1 = CompositeRedirectAutomatic
                    self._dpy().sync()
                    self._local.redirected.add(wid)
                pix = w.composite_name_window_pixmap()
                try:
                    raw = pix.get_image(0, 0, g.width, g.height, X.ZPixmap, 0xFFFFFFFF)
                finally:
                    pix.free()
            except self.xerror.XError:
                raw = None
        if raw is None:
            raw = w.get_image(0, 0, g.width, g.height, X.ZPixmap, 0xFFFFFFFF)
        if raw.depth not in (24, 32):
            return None
        data = raw.data if isinstance(raw.data, (bytes, bytearray)) else bytes(raw.data)
        return _bgra_rows_to_bgr(data, g.width, g.height)

    def is_foreground(self, wid, pids):
        v = self._prop(self._root(), "_NET_ACTIVE_WINDOW")
        if v is None or not len(v):
            return None
        active = int(v[0])
        if active == wid:
            return True
        try:
            return self._pid_of(self._win(active)) in pids
        except self.xerror.XError:
            return False


# ==========================================================================
# LINUX - czysty Wayland: xdg-desktop-portal ScreenCast + PipeWire (GStreamer)
# ==========================================================================
class PortalScreenCast:
    BUS = "org.freedesktop.portal.Desktop"
    PATH = "/org/freedesktop/portal/desktop"
    IFACE = "org.freedesktop.portal.ScreenCast"
    SOURCE_TYPES = {"monitor": 1, "window": 2}

    def __init__(self, source, token_file):
        import gi
        gi.require_version("Gst", "1.0")
        from gi.repository import Gio, GLib, Gst
        self.Gio, self.GLib, self.Gst = Gio, GLib, Gst
        Gst.init(None)
        self.source = source
        self.token_file = token_file
        self.state = "idle"          # idle -> starting -> ready / failed
        self.error = None
        self.pipeline = self.sink = None
        self.pos = None
        self.size = None
        self._last = None
        self._ended = False

    def start_async(self):
        self.state = "starting"
        threading.Thread(target=self._run, daemon=True).start()

    # -- D-Bus: wywołanie metody portalu i czekanie na sygnał Response --------
    def _request(self, ctx, bus, method, sig, args, options):
        Gio, GLib = self.Gio, self.GLib
        token = f"getview{random.randint(0, 1 << 30)}"
        options = dict(options)
        options["handle_token"] = GLib.Variant("s", token)
        path = f"{self.PATH}/request/{self.sender}/{token}"
        box = {}

        def on_response(*cb_args):
            params = cb_args[5]
            box["r"] = params.unpack()

        sid = bus.signal_subscribe(self.BUS, "org.freedesktop.portal.Request", "Response",
                                   path, None, Gio.DBusSignalFlags.NONE, on_response, None)
        try:
            bus.call_sync(self.BUS, self.PATH, self.IFACE, method,
                          GLib.Variant(sig, (*args, options)), None,
                          Gio.DBusCallFlags.NONE, -1, None)
            while "r" not in box:
                ctx.iteration(True)
        finally:
            bus.signal_unsubscribe(sid)
        code, results = box["r"]
        if code != 0:
            raise RuntimeError(f"{method}: anulowano wybór albo błąd portalu (kod {code})")
        return results

    def _portal_version(self, bus):
        Gio, GLib = self.Gio, self.GLib
        try:
            r = bus.call_sync(self.BUS, self.PATH, "org.freedesktop.DBus.Properties", "Get",
                              GLib.Variant("(ss)", (self.IFACE, "version")),
                              GLib.VariantType("(v)"), Gio.DBusCallFlags.NONE, -1, None)
            return int(r.unpack()[0])
        except Exception:
            return 1

    def _run(self):
        Gio, GLib, Gst = self.Gio, self.GLib, self.Gst
        ctx = GLib.MainContext.new()
        ctx.push_thread_default()
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self.sender = bus.get_unique_name()[1:].replace(".", "_")
            version = self._portal_version(bus)

            res = self._request(ctx, bus, "CreateSession", "(a{sv})", (), {
                "session_handle_token": GLib.Variant("s", f"getview{random.randint(0, 1 << 30)}")})
            session = str(res["session_handle"])

            opts = {"types": GLib.Variant("u", self.SOURCE_TYPES[self.source]),
                    "multiple": GLib.Variant("b", False)}
            if version >= 4:   # zapamiętanie wyboru -> okno dialogowe tylko za pierwszym razem
                opts["persist_mode"] = GLib.Variant("u", 2)
                token = self._load_token()
                if token:
                    opts["restore_token"] = GLib.Variant("s", token)
            self._request(ctx, bus, "SelectSources", "(oa{sv})", (session,), opts)

            res = self._request(ctx, bus, "Start", "(osa{sv})", (session, ""), {})
            if res.get("restore_token"):
                self._save_token(res["restore_token"])
            streams = res.get("streams") or []
            if not streams:
                raise RuntimeError("portal nie zwrócił żadnego strumienia")
            node_id, props = streams[0]
            self.pos = tuple(props["position"]) if "position" in props else None
            self.size = tuple(props["size"]) if "size" in props else None

            out, fds = bus.call_with_unix_fd_list_sync(
                self.BUS, self.PATH, self.IFACE, "OpenPipeWireRemote",
                GLib.Variant("(oa{sv})", (session, {})), GLib.VariantType("(h)"),
                Gio.DBusCallFlags.NONE, -1, None, None)
            fd = fds.get(out.unpack()[0])

            self.pipeline = Gst.parse_launch(
                f"pipewiresrc fd={fd} path={node_id} do-timestamp=true ! "
                "videoconvert ! video/x-raw,format=BGRx ! "
                "appsink name=sink max-buffers=1 drop=true sync=false")
            self.sink = self.pipeline.get_by_name("sink")
            self.pipeline.set_state(Gst.State.PLAYING)
            self.state = "ready"
        except Exception as e:
            self.error = e
            self.state = "failed"
        finally:
            ctx.pop_thread_default()

    def _load_token(self):
        try:
            with open(self.token_file, encoding="utf-8") as f:
                return f.read().strip() or None
        except OSError:
            return None

    def _save_token(self, token):
        try:
            os.makedirs(os.path.dirname(self.token_file), exist_ok=True)
            with open(self.token_file, "w", encoding="utf-8") as f:
                f.write(str(token))
        except OSError:
            pass

    def alive(self):
        if self.state != "ready" or self._ended:
            return False
        Gst = self.Gst
        msg = self.pipeline.get_bus().pop_filtered(Gst.MessageType.ERROR | Gst.MessageType.EOS)
        if msg is not None:
            self._ended = True
            if msg.type == Gst.MessageType.ERROR:
                err, _ = msg.parse_error()
                print(f"[portal] strumień przerwany: {err.message}", file=sys.stderr)
            self.pipeline.set_state(Gst.State.NULL)
        return not self._ended

    def grab(self):
        Gst = self.Gst
        sample = self.sink.emit("try-pull-sample", 50 * Gst.MSECOND)
        if sample is None:
            return self._last   # PipeWire wysyła klatki tylko gdy obraz się zmienia
        s = sample.get_caps().get_structure(0)
        w, h = s.get_value("width"), s.get_value("height")
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return self._last
        try:
            self._last = _bgra_rows_to_bgr(bytes(info.data), w, h)
        finally:
            buf.unmap(info)
        return self._last

    def geometry(self):
        if self.source != "monitor" or self.size is None:
            return None   # pozycji okna na Waylandzie nie da się poznać
        x, y = self.pos if self.pos else (0, 0)
        return int(x), int(y), int(self.size[0]), int(self.size[1])


class LinuxBackend(BaseBackend):
    """X11/XWayland gdy się da, w przeciwnym razie (Wayland) portal ScreenCast.
    Uchwyt okna to krotka: ("x11", id_okna) albo ("portal", 0)."""
    name = "linux"

    def __init__(self, args):
        self.wayland = is_wayland_session()
        mode = args.backend
        self.x11 = None
        if mode in ("auto", "x11") and os.environ.get("DISPLAY"):
            try:
                self.x11 = X11Backend(args)
            except Exception as e:
                print(f"[x11] niedostępne: {e}", file=sys.stderr)
        if mode == "x11" and self.x11 is None:
            raise RuntimeError("Wymuszono --backend x11, ale nie ma połączenia z serwerem X "
                               "(zmienna DISPLAY / python-xlib).")
        self.allow_portal = mode == "portal" or (mode == "auto" and self.wayland)
        if self.x11 is None and not self.allow_portal:
            raise RuntimeError("Brak serwera X (DISPLAY) i brak sesji Wayland - "
                               "nie ma czego przechwytywać.")
        self.portal = None
        self.args = args
        self._search_started = None
        print(f"[linux] sesja: {'Wayland' if self.wayland else 'X11'}, "
              f"X11: {'tak' if self.x11 else 'nie'}, portal: {'tak' if self.allow_portal else 'nie'}")

    @property
    def captures_overlay(self):
        return self.portal is not None and self.portal.source == "monitor"

    def find_window(self, pids, title_re):
        if self.portal is not None:
            if self.portal.state == "failed":
                raise RuntimeError(f"portal ScreenCast: {self.portal.error}")
            return ("portal", 0) if self.portal.alive() else None
        if self.x11 is not None:
            wid = self.x11.find_window(pids, title_re)
            if wid:
                return ("x11", wid)
        if self.allow_portal:
            now = time.monotonic()
            if self._search_started is None:
                self._search_started = now
            if self.x11 is None or now - self._search_started > self.args.x11_wait:
                print("Nie znaleziono okna X11/XWayland - przechodzę na portal ScreenCast.\n"
                      f"Wybierz {'ekran' if self.args.wayland_source == 'monitor' else 'okno'} "
                      "w oknie dialogowym systemu.")
                token_file = os.path.join(os.path.expanduser("~"), ".config", "get_view",
                                          f"portal_{self.args.wayland_source}.token")
                self.portal = PortalScreenCast(self.args.wayland_source, token_file)
                self.portal.start_async()
        return None

    def _is_x11(self, h):
        return h is not None and h[0] == "x11"

    def window_title(self, h):
        return self.x11.window_title(h[1]) if self._is_x11(h) else \
            f"portal ScreenCast ({self.portal.source})"

    def is_valid(self, h):
        if not h:
            return False
        return self.x11.is_valid(h[1]) if self._is_x11(h) else self.portal.alive()

    def is_minimized(self, h):
        return self.x11.is_minimized(h[1]) if self._is_x11(h) else False

    def geometry(self, h):
        return self.x11.geometry(h[1]) if self._is_x11(h) else self.portal.geometry()

    def grab(self, h):
        return self.x11.grab(h[1]) if self._is_x11(h) else self.portal.grab()

    def is_foreground(self, h, pids):
        return self.x11.is_foreground(h[1], pids) if self._is_x11(h) else None


# ==========================================================================
# macOS
# ==========================================================================
class MacBackend(BaseBackend):
    name = "macos"

    def __init__(self, args):
        import Quartz
        from AppKit import NSWorkspace
        self.Q = Quartz
        self.NSWorkspace = NSWorkspace

    def _info(self, wid):
        Q = self.Q
        lst = Q.CGWindowListCopyWindowInfo(Q.kCGWindowListOptionIncludingWindow, wid)
        return lst[0] if lst else None

    def find_window(self, pids, title_re):
        Q = self.Q
        lst = Q.CGWindowListCopyWindowInfo(
            Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements,
            Q.kCGNullWindowID) or []
        best, best_area = None, 0
        for info in lst:
            if info.get(Q.kCGWindowLayer, 0) != 0:
                continue
            pid = info.get(Q.kCGWindowOwnerPID)
            if pid == OWN_PID:
                continue
            if title_re is not None:
                title = f"{info.get(Q.kCGWindowName) or ''} {info.get(Q.kCGWindowOwnerName) or ''}"
                if not title_re.search(title):
                    continue
            elif pid not in pids:
                continue
            b = info[Q.kCGWindowBounds]
            w, h = int(b["Width"]), int(b["Height"])
            if w >= 50 and h >= 50 and w * h > best_area:
                best, best_area = int(info[Q.kCGWindowNumber]), w * h
        return best

    def window_title(self, wid):
        info = self._info(wid) or {}
        return str(info.get(self.Q.kCGWindowName) or info.get(self.Q.kCGWindowOwnerName) or "")

    def is_valid(self, wid):
        return bool(wid) and self._info(wid) is not None

    def is_minimized(self, wid):
        info = self._info(wid)
        return info is None or not info.get(self.Q.kCGWindowIsOnscreen, False)

    def geometry(self, wid):
        info = self._info(wid)
        if info is None:
            return None
        b = info[self.Q.kCGWindowBounds]   # w punktach - tak samo jak współrzędne Qt
        return int(b["X"]), int(b["Y"]), int(b["Width"]), int(b["Height"])

    def grab(self, wid):
        Q = self.Q
        img = Q.CGWindowListCreateImage(Q.CGRectNull, Q.kCGWindowListOptionIncludingWindow,
                                        wid, Q.kCGWindowImageBoundsIgnoreFraming)
        if img is None:
            return None
        w, h = Q.CGImageGetWidth(img), Q.CGImageGetHeight(img)
        if w == 0 or h == 0:
            return None
        data = Q.CGDataProviderCopyData(Q.CGImageGetDataProvider(img))
        return _bgra_rows_to_bgr(bytes(data), w, h)

    def is_foreground(self, wid, pids):
        app = self.NSWorkspace.sharedWorkspace().frontmostApplication()
        return app is not None and app.processIdentifier() in pids
