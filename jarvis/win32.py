"""Thin ctypes layer over the Win32 APIs JARVIS needs. No third-party dependencies.

Windows, hotkeys, tray icon, notifications, recycle bin, clipboard. All handles are declared
with explicit 64-bit-safe argtypes/restypes.
"""
from __future__ import annotations

import collections
import ctypes
import logging
import math
import os
import struct
import threading
from ctypes import wintypes
from typing import Callable

log = logging.getLogger("jarvis.win32")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
ENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

# --- prototypes ---------------------------------------------------------------
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                   wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
user32.CreateWindowExW.restype = wintypes.HWND
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
user32.RegisterWindowMessageW.restype = wintypes.UINT
user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.LoadImageW.restype = wintypes.HANDLE
user32.DestroyIcon.argtypes = [wintypes.HANDLE]
user32.CreatePopupMenu.restype = wintypes.HMENU
user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
user32.TrackPopupMenu.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                  wintypes.HWND, wintypes.LPVOID]
user32.TrackPopupMenu.restype = wintypes.BOOL
user32.DestroyMenu.argtypes = [wintypes.HMENU]
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.GetForegroundWindow.restype = wintypes.HWND
user32.EnumWindows.argtypes = [ENUMPROC, wintypes.LPARAM]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsIconic.argtypes = [wintypes.HWND]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.AllowSetForegroundWindow.argtypes = [wintypes.DWORD]
user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = wintypes.LPVOID
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD)]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

WM_DESTROY, WM_CLOSE, WM_COMMAND, WM_HOTKEY = 0x0002, 0x0010, 0x0111, 0x0312
WM_LBUTTONUP, WM_RBUTTONUP, WM_LBUTTONDBLCLK = 0x0202, 0x0205, 0x0203
WM_APP = 0x8000
WM_TRAY, WM_CALL = WM_APP + 1, WM_APP + 2
SW_MINIMIZE, SW_MAXIMIZE, SW_RESTORE = 6, 3, 9
GWL_EXSTYLE, WS_EX_TOOLWINDOW, GW_OWNER = -20, 0x80, 4

# ------------------------------------------------------------------- windows


def _process_name(pid: int) -> str:
    h = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(520)
        size = wintypes.DWORD(520)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return ""
    finally:
        kernel32.CloseHandle(h)


def list_windows() -> list[dict]:
    """Visible, titled, top-level application windows (what Alt-Tab would show, roughly)."""
    out: list[dict] = []

    def cb(hwnd: int, _lp: int) -> bool:
        if not user32.IsWindowVisible(hwnd) or user32.GetWindow(hwnd, GW_OWNER):
            return True
        if user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        out.append({"hwnd": int(hwnd), "title": buf.value, "pid": pid.value,
                    "process": _process_name(pid.value), "minimized": bool(user32.IsIconic(hwnd))})
        return True

    user32.EnumWindows(ENUMPROC(cb), 0)
    return out


def foreground_hwnd() -> int:
    return int(user32.GetForegroundWindow() or 0)


def focus_window(hwnd: int) -> bool:
    if not user32.IsWindow(hwnd):
        return False
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    # A lone Alt tap lifts the foreground lock so a background process may raise a window.
    user32.keybd_event(0x12, 0, 0, 0)
    user32.keybd_event(0x12, 0, 2, 0)
    user32.SetForegroundWindow(hwnd)
    return foreground_hwnd() == hwnd


def window_action(hwnd: int, action: str) -> bool:
    if not user32.IsWindow(hwnd):
        return False
    if action == "minimize":
        user32.ShowWindow(hwnd, SW_MINIMIZE)
    elif action == "maximize":
        user32.ShowWindow(hwnd, SW_MAXIMIZE)
    elif action == "restore":
        user32.ShowWindow(hwnd, SW_RESTORE)
    elif action == "close":
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    else:
        return False
    return True


def window_exists(hwnd: int) -> bool:
    return bool(user32.IsWindow(hwnd))


def allow_foreground(pid: int) -> None:
    user32.AllowSetForegroundWindow(pid)


def lock_workstation() -> bool:
    return bool(user32.LockWorkStation())


# ------------------------------------------------------------------- known folders
_KNOWN = {"downloads": "374DE290-123F-4565-9164-39C4925E467B", "documents": "FDD39AD0-238F-46AF-ADB4-6C85480369C7",
          "desktop": "B4BFCC3A-DB2C-424C-B029-7FE99A87C641", "pictures": "33E28130-4E1E-4676-835A-98395C3BC3BB",
          "videos": "18989B1D-99B5-455B-841C-AB7C74E4DDFC", "music": "4BD8D571-6D19-48D3-BE97-422220080E43"}
_known_cache: dict[str, str] = {}


def known_folder(name: str) -> str:
    """Real location of a user folder. Honours redirection (e.g. Downloads moved to D:)."""
    key = name.lower()
    if key in _known_cache:
        return _known_cache[key]
    fallback = os.path.join(os.path.expanduser("~"), name.capitalize())
    if key not in _KNOWN:
        return fallback
    import uuid
    guid = (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(_KNOWN[key]).bytes_le)
    out = ctypes.c_void_p()
    fn = shell32.SHGetKnownFolderPath
    fn.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p)]
    fn.restype = ctypes.c_long
    path = fallback
    if fn(ctypes.byref(guid), 0, None, ctypes.byref(out)) == 0 and out.value:
        path = ctypes.wstring_at(out.value)
        free = ctypes.WinDLL("ole32").CoTaskMemFree
        free.argtypes = [ctypes.c_void_p]
        free(out)
    _known_cache[key] = path
    return path


# ------------------------------------------------------------------- recycle bin
class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", ctypes.c_void_p),
                ("pTo", ctypes.c_void_p), ("fFlags", wintypes.WORD), ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]


shell32.SHFileOperationW.argtypes = [ctypes.POINTER(_SHFILEOPSTRUCTW)]
shell32.SHFileOperationW.restype = ctypes.c_int


def recycle(path: str) -> None:
    """Send a file or folder to the Recycle Bin (recoverable). Raises OSError on failure."""
    buf = ctypes.create_unicode_buffer(os.path.abspath(path) + "\0")  # double-NUL terminated list
    op = _SHFILEOPSTRUCTW()
    op.wFunc = 3  # FO_DELETE
    op.pFrom = ctypes.addressof(buf)
    op.fFlags = 0x0040 | 0x0010 | 0x0004 | 0x0400  # ALLOWUNDO | NOCONFIRMATION | SILENT | NOERRORUI
    rc = shell32.SHFileOperationW(ctypes.byref(op))
    if rc != 0 or op.fAnyOperationsAborted:
        raise OSError(f"could not move to Recycle Bin (code {rc})")


# ------------------------------------------------------------------- clipboard
def clipboard_get() -> str:
    if not user32.OpenClipboard(None):
        raise OSError("clipboard is busy")
    try:
        h = user32.GetClipboardData(13)  # CF_UNICODETEXT
        if not h:
            return ""
        p = kernel32.GlobalLock(h)
        try:
            return ctypes.wstring_at(p) if p else ""
        finally:
            kernel32.GlobalUnlock(h)
    finally:
        user32.CloseClipboard()


def clipboard_set(text: str) -> None:
    data = (text + "\0").encode("utf-16-le")
    h = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
    if not h:
        raise OSError("out of memory")
    p = kernel32.GlobalLock(h)
    ctypes.memmove(p, data, len(data))
    kernel32.GlobalUnlock(h)
    if not user32.OpenClipboard(None):
        kernel32.GlobalFree(h)
        raise OSError("clipboard is busy")
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(13, h):
            kernel32.GlobalFree(h)
            raise OSError("could not set clipboard")
    finally:
        user32.CloseClipboard()


# ------------------------------------------------------------------- hotkeys
_MODS = {"alt": 0x1, "ctrl": 0x2, "control": 0x2, "shift": 0x4, "win": 0x8}
_KEYS = {"space": 0x20, "enter": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B, "backspace": 0x08,
         "insert": 0x2D, "delete": 0x2E, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
         "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27, ";": 0xBA, "/": 0xBF, "`": 0xC0, ".": 0xBE, ",": 0xBC}


def parse_hotkey(spec: str) -> tuple[int, int]:
    """'ctrl+alt+space' -> (modifiers, virtual key). Raises ValueError when malformed."""
    mods, vk = 0, 0
    for part in [p.strip().lower() for p in spec.split("+") if p.strip()]:
        if part in _MODS:
            mods |= _MODS[part]
        elif part in _KEYS:
            vk = _KEYS[part]
        elif len(part) == 1 and part.isalnum():
            vk = ord(part.upper())
        elif part.startswith("f") and part[1:].isdigit() and 1 <= int(part[1:]) <= 24:
            vk = 0x70 + int(part[1:]) - 1
        else:
            raise ValueError(f"unknown key '{part}' in hotkey '{spec}'")
    if not vk or not mods:
        raise ValueError(f"hotkey '{spec}' needs at least one modifier and one key")
    return mods, vk


# ------------------------------------------------------------------- icon
def write_icon(path: str, rgb: tuple[int, int, int], hollow: bool = False) -> None:
    """Generate the tray icon: a ring with a core. Hollow core = switched off."""
    size = 32
    px = bytearray()
    c = (size - 1) / 2

    def cover(d: float, edge: float) -> float:
        return max(0.0, min(1.0, edge - d + 0.5))

    for y in range(size - 1, -1, -1):  # bitmap rows are bottom-up
        for x in range(size):
            d = math.hypot(x - c, y - c)
            ring = min(cover(d, 14.5), 1 - cover(d, 10.5))
            core = 0.0 if hollow else cover(d, 5.5)
            a = max(ring, core)
            px += bytes((rgb[2], rgb[1], rgb[0], int(a * 255)))
    mask = bytes(size * 4)  # 1bpp AND mask, 32 px = 4 bytes per row, all opaque (alpha rules)
    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, len(px) + len(mask), 0, 0, 0, 0)
    image = header + bytes(px) + mask
    ico = struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHII", size, size, 0, 0, 1, 32, len(image), 22) + image
    with open(path, "wb") as f:
        f.write(ico)


# ------------------------------------------------------------------- shell host
class _WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HANDLE),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HANDLE),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


class _GUID(ctypes.Structure):
    _fields_ = [("a", wintypes.DWORD), ("b", wintypes.WORD), ("c", wintypes.WORD), ("d", ctypes.c_ubyte * 8)]


class _NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HANDLE),
                ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
                ("szInfo", wintypes.WCHAR * 256), ("uVersion", wintypes.UINT),
                ("szInfoTitle", wintypes.WCHAR * 64), ("dwInfoFlags", wintypes.DWORD),
                ("guidItem", _GUID), ("hBalloonIcon", wintypes.HANDLE)]


user32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
user32.RegisterClassW.restype = wintypes.ATOM
shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wintypes.BOOL

NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 1, 2, 4, 0x10


class ShellHost:
    """Owns the hidden window, tray icon and global hotkeys. Runs its own message loop thread;
    the loop blocks in GetMessage, so it costs nothing while idle."""

    def __init__(self, icon_on: str, icon_off: str, on_hotkey: Callable[[str], None],
                 on_menu: Callable[[str], None], menu: Callable[[], list[tuple[str, str]]]):
        self._icons = (icon_on, icon_off)
        self._on_hotkey, self._on_menu, self._menu = on_hotkey, on_menu, menu
        self._hwnd = None
        self._calls: collections.deque = collections.deque()
        self._hotkeys: dict[int, str] = {}
        self._ready = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="shell-host", daemon=True)
        self._proc = WNDPROC(self._wndproc)  # keep a reference: the callback must outlive the window
        self._nid: _NOTIFYICONDATAW | None = None
        self._hicons: list = [None, None]
        self._active = True
        self.registered: dict[str, str] = {}
        self.failed: dict[str, str] = {}

    def start(self) -> None:
        self._thread.start()
        self._ready.wait(5)

    def post(self, fn: Callable[[], None]) -> None:
        self._calls.append(fn)
        if self._hwnd:
            user32.PostMessageW(self._hwnd, WM_CALL, 0, 0)

    def stop(self) -> None:
        if self._hwnd:
            user32.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)
        self._thread.join(3)

    # -- thread-safe API (marshalled onto the loop thread) --
    def set_hotkeys(self, mapping: dict[str, str]) -> None:
        """mapping: name -> 'ctrl+alt+x'. Replaces all current registrations."""
        done = threading.Event()

        def apply() -> None:
            for hid in list(self._hotkeys):
                user32.UnregisterHotKey(self._hwnd, hid)
            self._hotkeys.clear()
            self.registered, self.failed = {}, {}
            for i, (name, spec) in enumerate(mapping.items(), start=1):
                try:
                    mods, vk = parse_hotkey(spec)
                except ValueError as e:
                    self.failed[name] = str(e)
                    continue
                if user32.RegisterHotKey(self._hwnd, i, mods | 0x4000, vk):  # MOD_NOREPEAT
                    self._hotkeys[i] = name
                    self.registered[name] = spec
                else:
                    self.failed[name] = f"{spec} is already in use by another program"
            done.set()

        self.post(apply)
        done.wait(3)

    def set_active(self, active: bool, tip: str) -> None:
        def apply() -> None:
            self._active = active
            if self._nid is not None:
                self._nid.uFlags = NIF_ICON | NIF_TIP
                self._nid.hIcon = self._hicons[0 if active else 1]
                self._nid.szTip = tip[:127]
                shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(self._nid))
        self.post(apply)

    def notify(self, title: str, message: str, quiet: bool = False) -> None:
        def apply() -> None:
            if self._nid is None:
                return
            self._nid.uFlags = NIF_INFO
            self._nid.szInfoTitle = title[:63]
            self._nid.szInfo = message[:255]
            self._nid.dwInfoFlags = 0x1 | (0x10 if quiet else 0)  # NIIF_INFO | NIIF_NOSOUND
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(self._nid))
        self.post(apply)

    # -- loop thread --
    def _loop(self) -> None:
        hinst = kernel32.GetModuleHandleW(None)
        cls = _WNDCLASSW()
        cls.lpfnWndProc = self._proc
        cls.hInstance = hinst
        cls.lpszClassName = f"JarvisShellHost{os.getpid()}"
        user32.RegisterClassW(ctypes.byref(cls))
        self._hwnd = user32.CreateWindowExW(0, cls.lpszClassName, "JARVIS", 0, 0, 0, 0, 0, None, None, hinst, None)
        self._taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")
        for i, path in enumerate(self._icons):
            self._hicons[i] = user32.LoadImageW(None, path, 1, 0, 0, 0x10 | 0x40)  # ICON, LOADFROMFILE|DEFAULTSIZE
        self._add_icon()
        self._ready.set()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        if self._nid is not None:
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))

    def _add_icon(self) -> None:
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self._hicons[0 if self._active else 1]
        nid.szTip = "JARVIS"
        self._nid = nid
        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))

    def _show_menu(self) -> None:
        items = self._menu()
        menu = user32.CreatePopupMenu()
        for i, (label, _action) in enumerate(items, start=1):
            if label == "-":
                user32.AppendMenuW(menu, 0x800, 0, None)  # MF_SEPARATOR
            else:
                user32.AppendMenuW(menu, 0, i, label)
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(self._hwnd)  # required so the menu closes when focus is lost
        cmd = user32.TrackPopupMenu(menu, 0x0100 | 0x0080, pt.x, pt.y, 0, self._hwnd, None)  # RETURNCMD|NONOTIFY
        user32.DestroyMenu(menu)
        if cmd and 1 <= cmd <= len(items):
            self._dispatch(self._on_menu, items[cmd - 1][1])

    @staticmethod
    def _dispatch(fn: Callable[[str], None], arg: str) -> None:
        # Never run handlers on the message loop: a slow handler would freeze hotkeys and the tray.
        threading.Thread(target=fn, args=(arg,), name="shell-action", daemon=True).start()

    def _wndproc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        try:
            if msg == WM_HOTKEY:
                name = self._hotkeys.get(int(wparam))
                if name:
                    self._dispatch(self._on_hotkey, name)
                return 0
            if msg == WM_TRAY:
                if lparam in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    self._dispatch(self._on_menu, "open")
                elif lparam == WM_RBUTTONUP:
                    self._show_menu()
                return 0
            if msg == WM_CALL:
                while self._calls:
                    self._calls.popleft()()
                return 0
            if msg == getattr(self, "_taskbar_created", -1):
                self._add_icon()  # Explorer restarted: put the icon back
                return 0
            if msg == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
        except Exception:  # an exception escaping a WNDPROC would kill the process
            log.exception("shell host handler failed")
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)
