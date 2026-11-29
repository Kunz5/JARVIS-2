"""Install JARVIS as a per-user Windows application (no admin rights).

  * JARVIS.exe      a tiny native launcher (compiled with the C# compiler that ships with Windows)
  * Installed apps  an entry under Settings → Apps, with an uninstaller
  * App Paths       so Win+R "jarvis" and the Start menu find it
  * Shortcuts       Start menu and Desktop (and Startup, when enabled in Settings)
"""
from __future__ import annotations

import math
import os
import struct
import subprocess
import winreg

from . import __version__, paths, proc, win32

CSC = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
EXE = paths.REPO / "JARVIS.exe"
ICON = paths.REPO / "ui" / "jarvis.ico"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\JARVIS"
APP_PATHS_KEY = r"Software\Microsoft\Windows\CurrentVersion\App Paths\JARVIS.exe"

LAUNCHER = r'''
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;

[assembly: AssemblyTitle("JARVIS")]
[assembly: AssemblyProduct("JARVIS")]
[assembly: AssemblyDescription("JARVIS personal execution platform")]
[assembly: AssemblyVersion("__VERSION__.0")]

static class Launcher {
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern int MessageBoxW(IntPtr h, string text, string caption, uint type);

    [STAThread]
    static int Main(string[] args) {
        string root = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
        string python = Path.Combine(root, ".venv", "Scripts", "pythonw.exe");
        if (!File.Exists(python)) {
            MessageBoxW(IntPtr.Zero, "JARVIS could not find its runtime:\n" + python, "JARVIS", 0x10);
            return 1;
        }
        string rest = args.Length == 0 ? "run" : string.Join(" ", Array.ConvertAll(args, a => "\"" + a.Replace("\"", "\\\"") + "\""));
        var psi = new ProcessStartInfo(python, "-m jarvis " + rest) { WorkingDirectory = root, UseShellExecute = false };
        try { Process.Start(psi); return 0; }
        catch (Exception e) { MessageBoxW(IntPtr.Zero, "JARVIS failed to start:\n" + e.Message, "JARVIS", 0x10); return 1; }
    }
}
'''


def _icon_image(size: int, rgb: tuple[int, int, int], core: tuple[int, int, int]) -> bytes:
    """One icon frame: dark rounded tile, accent ring with a gap, bright core."""
    c, px = (size - 1) / 2, bytearray()
    s = size / 32.0

    def cover(d: float, edge: float) -> float:
        return max(0.0, min(1.0, (edge - d) / max(s * 0.6, 0.6) + 0.5))

    for y in range(size - 1, -1, -1):
        for x in range(size):
            dx, dy = abs(x - c), abs(y - c)
            half, rad = 15.5 * s, 7 * s                         # rounded-square tile
            qx, qy = max(dx - (half - rad), 0), max(dy - (half - rad), 0)
            tile = cover(math.hypot(qx, qy), rad) if (dx <= half and dy <= half) else 0.0
            d = math.hypot(x - c, y - c)
            ang = math.degrees(math.atan2(c - y, x - c)) % 360
            ring = min(cover(d, 11.2 * s), 1 - cover(d, 8.6 * s))
            if 62 < ang < 118:                                   # the gap at the top of the ring
                ring = 0.0
            dot = cover(d, 4.2 * s)
            r, g, b = 16, 18, 24
            r, g, b = (r + (rgb[0] - r) * ring, g + (rgb[1] - g) * ring, b + (rgb[2] - b) * ring)
            r, g, b = (r + (core[0] - r) * dot, g + (core[1] - g) * dot, b + (core[2] - b) * dot)
            px += bytes((int(b), int(g), int(r), int(tile * 255)))
    row = ((size + 31) // 32) * 4
    mask = bytes(row * size)
    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, len(px) + len(mask), 0, 0, 0, 0)
    return header + bytes(px) + mask


def write_app_icon(path: str | os.PathLike = ICON) -> str:
    sizes = [16, 24, 32, 48, 64, 256]
    frames = [_icon_image(n, (90, 200, 250), (232, 248, 255)) for n in sizes]
    out = struct.pack("<HHH", 0, 1, len(frames))
    offset = 6 + 16 * len(frames)
    for n, frame in zip(sizes, frames):
        out += struct.pack("<BBBBHHII", n % 256, n % 256, 0, 0, 1, 32, len(frame), offset)
        offset += len(frame)
    with open(path, "wb") as f:
        f.write(out + b"".join(frames))
    return str(path)


def build_exe() -> str:
    """Compile the launcher. Needs only the .NET Framework compiler present on every Windows."""
    if not os.path.isfile(CSC):
        raise OSError("the C# compiler that ships with Windows was not found")
    write_app_icon()
    src = paths.sub("build") / "launcher.cs"
    src.write_text(LAUNCHER.replace("__VERSION__", __version__), "utf-8")
    r = subprocess.run([CSC, "/nologo", "/target:winexe", "/platform:anycpu", "/optimize+",
                        f"/win32icon:{ICON}", f"/out:{EXE}", str(src)],
                       capture_output=True, text=True, creationflags=proc.NO_WINDOW)
    if r.returncode != 0 or not EXE.is_file():
        raise OSError(f"launcher build failed: {(r.stdout + r.stderr).strip()[:400]}")
    return str(EXE)


def _folder(kind: str) -> str:
    appdata = os.environ.get("APPDATA", "")
    return {"startmenu": os.path.join(appdata, r"Microsoft\Windows\Start Menu\Programs"),
            "startup": os.path.join(appdata, r"Microsoft\Windows\Start Menu\Programs\Startup"),
            "desktop": win32.known_folder("desktop")}[kind]


def shortcut_path(kind: str) -> str:
    return os.path.join(_folder(kind), "JARVIS.lnk")


def create_shortcut(kind: str, args: str = "") -> str:
    if not EXE.is_file():
        build_exe()
    link = shortcut_path(kind)

    def q(s: object) -> str:
        return "'" + str(s).replace("'", "''") + "'"
    script = (f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut({q(link)});"
              f"$s.TargetPath={q(EXE)};$s.Arguments={q(args)};$s.WorkingDirectory={q(paths.REPO)};"
              f"$s.IconLocation={q(str(EXE) + ',0')};$s.Description='JARVIS';$s.Save()")
    proc.powershell(script, 20)
    if not os.path.isfile(link):
        raise OSError(f"shortcut was not created: {link}")
    return link


def set_launch_at_login(enabled: bool) -> bool:
    link = shortcut_path("startup")
    if enabled:
        create_shortcut("startup", "run --background")
    elif os.path.isfile(link):
        os.remove(link)
    return os.path.isfile(link)


def register() -> dict:
    """Build the launcher, create shortcuts, and register under Installed apps (current user)."""
    exe = build_exe()
    size_kb = sum(f.stat().st_size for f in paths.REPO.glob("jarvis/**/*") if f.is_file()) // 1024
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as k:
        for name, value in {"DisplayName": "JARVIS", "DisplayVersion": __version__, "Publisher": "Personal",
                            "DisplayIcon": f"{exe},0", "InstallLocation": str(paths.REPO),
                            "UninstallString": f'"{exe}" uninstall', "URLInfoAbout": ""}.items():
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)
        for name, value in {"NoModify": 1, "NoRepair": 1, "EstimatedSize": int(size_kb)}.items():
            winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, value)
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, APP_PATHS_KEY) as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, exe)
        winreg.SetValueEx(k, "Path", 0, winreg.REG_SZ, str(paths.REPO))
    links = [create_shortcut("startmenu"), create_shortcut("desktop")]
    if os.path.isfile(shortcut_path("startup")):
        create_shortcut("startup", "run --background")      # keep an existing autostart pointing at the exe
    return {"exe": exe, "shortcuts": links, "registered": True}


def unregister() -> dict:
    """Remove the app registration and shortcuts. Leaves your data, settings and the code alone."""
    removed = []
    for key in (UNINSTALL_KEY, APP_PATHS_KEY):
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
            removed.append(key)
        except OSError:
            pass
    for kind in ("startmenu", "desktop", "startup"):
        link = shortcut_path(kind)
        if os.path.isfile(link):
            os.remove(link)
            removed.append(link)
    return {"removed": removed}


def is_registered() -> bool:
    try:
        winreg.CloseKey(winreg.OpenKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY))
        return True
    except OSError:
        return False
