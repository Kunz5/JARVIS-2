"""On-demand window host (separate process): the command palette and the main window.

Rendered by the system WebView2 runtime. Started by the core when the user asks for a window.
Each window is created only when first needed, the host stays warm for a few minutes for
instant re-open, then exits so nothing heavy stays resident. It has no capabilities of its own:
every action goes through the core's authenticated API.
"""
from __future__ import annotations

import ctypes
import http.client
import json
import threading
import time
from ctypes import wintypes

import webview

from . import client

PALETTE_W, PALETTE_H = 720, 476
BG = "#111214"

_user32 = ctypes.WinDLL("user32")
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.GetForegroundWindow.restype = wintypes.HWND
_user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, wintypes.UINT]
_dwm = ctypes.WinDLL("dwmapi")
_dwm.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]


class Api:
    """The only functions pages can call natively. Kept separate from Host so nothing else
    (window objects, internals) is exposed to JavaScript."""

    def __init__(self, host: "Host"):
        self._host = host

    def session(self) -> dict:
        return {"token": self._host.token, "port": self._host.port}

    def hide_palette(self) -> None:
        self._host.hide("palette")

    def show_main(self, page: str | None = None) -> None:
        self._host.show("main", page)

    def hide_main(self) -> None:
        self._host.hide("main")


class Host:
    def __init__(self, show: str, page: str | None):
        self.port = client.port()
        self.token = client.ui_token()
        self.base = f"http://127.0.0.1:{self.port}/ui/"
        self.initial = (show if show in ("palette", "main") else "main", page)
        self.api = Api(self)
        self.win: dict[str, object] = {}
        self.styled: set[str] = set()
        self.visible = {"palette": False, "main": False}
        self.last_visible = time.time()
        self.keep_warm_s = 600.0
        self._quitting = False
        self._lock = threading.RLock()
        self._make(self.initial[0])            # webview.start() needs one window; the other is lazy

    # ------------------------------------------------------------------ windows
    def _make(self, which: str):
        if which == "palette":
            w = webview.create_window("JARVIS Palette", self.base + "palette.html", js_api=self.api,
                                      width=PALETTE_W, height=PALETTE_H, frameless=True, on_top=True,
                                      hidden=True, resizable=False, easy_drag=False, background_color=BG)
        else:
            w = webview.create_window("JARVIS", self.base + "app.html", js_api=self.api, width=1140, height=760,
                                      min_size=(900, 600), hidden=True, background_color=BG)
            w.events.closing += self._main_closing
        self.win[which] = w
        return w

    def _ensure(self, which: str):
        """Return the window, creating it on first use and waiting until its page has loaded."""
        w = self.win.get(which)
        if w is None:
            w = self._make(which)
        if which not in self.styled:
            w.events.loaded.wait(20)
            self._style(which, w)
            self.styled.add(which)
        return w

    @staticmethod
    def _hwnd(window) -> int | None:
        try:
            return int(window.native.Handle.ToInt64())
        except Exception:  # noqa: BLE001 — native handle is an implementation detail of pywebview
            return None

    def _style(self, which: str, window) -> None:
        hwnd = self._hwnd(window)
        if not hwnd:
            return
        dark = ctypes.c_int(1)
        _dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark), 4)               # dark title bar
        if which == "palette":
            pref = ctypes.c_int(2)
            _dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref), 4)           # rounded corners
            color = ctypes.c_int(0x00302C2A)
            _dwm.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(color), 4)          # hairline border (BGR)
        else:
            cap = ctypes.c_int(0x00141211)
            _dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(cap), 4)            # caption = app background

    def _center(self, window, top_fraction: float) -> None:
        """Centre horizontally on the primary monitor in real window pixels (correct at any scale)."""
        hwnd = self._hwnd(window)
        r = wintypes.RECT()
        if not hwnd or not _user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return
        sw, sh = _user32.GetSystemMetrics(0), _user32.GetSystemMetrics(1)
        _user32.SetWindowPos(hwnd, None, max(0, (sw - (r.right - r.left)) // 2), max(0, int(sh * top_fraction)),
                             0, 0, 0x0001 | 0x0004 | 0x0010)                      # NOSIZE | NOZORDER | NOACTIVATE

    def show(self, which: str, page: str | None = None) -> None:
        with self._lock:
            if self._quitting:
                return
            w = self._ensure(which)
            if which == "main":
                self.hide("palette")
            if not self.visible[which]:
                w.show()
                if which == "palette":
                    self._center(w, 0.2)
                self.visible[which] = True
            hwnd = self._hwnd(w)
            if hwnd:
                _user32.SetForegroundWindow(hwnd)
                if _user32.GetForegroundWindow() != hwnd:
                    # Windows refused to hand over focus (it protects the app you are typing in).
                    # A lone Alt tap lifts that lock; then ask again.
                    _user32.keybd_event(0x12, 0, 0, 0)
                    _user32.keybd_event(0x12, 0, 2, 0)
                    _user32.SetForegroundWindow(hwnd)
            w.evaluate_js("window.onPaletteShow && window.onPaletteShow()" if which == "palette"
                          else f"window.onShow && window.onShow({json.dumps(page)})")

    def hide(self, which: str) -> None:
        with self._lock:
            w = self.win.get(which)
            if w is None or not self.visible[which]:
                return
            self.visible[which] = False
            self.last_visible = time.time()
            if which == "main":
                w.evaluate_js("window.onHide && window.onHide()")     # stop the page's refresh timers
            w.hide()

    def _main_closing(self) -> bool:
        if self._quitting:
            return True
        threading.Thread(target=self.hide, args=("main",), daemon=True).start()
        return False              # closing only hides; the idle check below exits the process

    def _exit(self) -> None:
        self._quitting = True
        for w in list(webview.windows):
            try:
                w.destroy()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ control channel
    def _listen(self) -> None:
        """Server-sent events from the core: show requests, exit, and a 25 s keepalive that
        doubles as the idle check (the host has no timers of its own)."""
        try:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=70)
            conn.request("GET", "/api/events", headers={"Authorization": f"Bearer {self.token}"})
            resp = conn.getresponse()
            if resp.status != 200:
                return self._exit()
            self.show(*self.initial)
            while True:
                line = resp.readline()
                if not line:
                    break                                   # the core went away: so do we
                if any(self.visible.values()):
                    self.last_visible = time.time()
                elif time.time() - self.last_visible > self.keep_warm_s:
                    break                                   # idle long enough: release the memory
                if not line.startswith(b"data:"):
                    continue
                try:
                    evt = json.loads(line[5:])
                except json.JSONDecodeError:
                    continue
                kind, data = evt.get("type"), evt.get("data") or {}
                if kind == "ui.show":
                    self.show(data.get("window", "main"), data.get("page"))
                elif kind == "ui.exit":
                    break
                elif kind == "power" and data.get("state") == "suspended":
                    self.hide("palette")
                    if not self.visible["main"]:
                        break                               # switched off with no window open
        except (OSError, http.client.HTTPException):
            pass
        self._exit()

    def run(self) -> None:
        try:
            status, payload = client.request("GET", "/api/settings")
            if status == 200:
                self.keep_warm_s = float(payload["settings"]["ui"]["keep_warm_minutes"]) * 60
        except (client.NotRunning, KeyError, TypeError, ValueError):
            pass
        threading.Thread(target=self._listen, name="control", daemon=True).start()
        webview.start(private_mode=True)


def selftest() -> int:
    """Load both windows without ever showing them and report what rendered. Used to verify the
    host (lazy window creation, page load, API session) without putting anything on screen."""
    from . import paths
    host = Host("palette", None)
    report: dict = {}

    def check() -> None:
        try:
            started = time.time()
            p = host._ensure("palette")
            report["palette_loaded_s"] = round(time.time() - started, 2)
            m = host._ensure("main")                      # created lazily, after the GUI loop started
            report["main_loaded_s"] = round(time.time() - started, 2)
            time.sleep(2.0)                               # let both pages fetch their first data
            report["palette"] = p.evaluate_js(
                "({title: document.title, power: document.getElementById('powerText').textContent,"
                " rows: document.querySelectorAll('.item').length, status: document.getElementById('status').textContent})")
            report["main"] = m.evaluate_js(
                "({title: document.title, nav: document.querySelectorAll('#nav button').length,"
                " page: document.getElementById('title').textContent, power: document.getElementById('powerLabel').textContent,"
                " summary: document.getElementById('summary').textContent})")
            report["hwnds"] = {k: bool(host._hwnd(w)) for k, w in host.win.items()}
            report["shown"] = dict(host.visible)
            report["ok"] = True
        except Exception as e:  # noqa: BLE001 — a self-test reports, it does not crash
            report["ok"] = False
            report["error"] = f"{type(e).__name__}: {e}"
        (paths.home() / "ui-selftest.json").write_text(json.dumps(report, indent=2), "utf-8")
        host._exit()

    threading.Thread(target=check, daemon=True).start()
    webview.start(private_mode=True)
    return 0 if report.get("ok") else 1


def main(show: str = "main", page: str | None = None) -> int:
    try:
        if show == "selftest":
            return selftest()
        Host(show, page).run()
    except client.NotRunning:
        return 1
    return 0
