"""Command line entry point.

    jarvis run       start JARVIS (or bring the running one forward)
    jarvis off|on    master switch — works without the AI, the network, or the UI
    jarvis toggle    flip the master switch
    jarvis quit      exit completely
    jarvis status    show state
    jarvis doctor    watchdog: report JARVIS processes and anything unexpected
    jarvis install   create Start menu and Desktop shortcuts
    jarvis mcp       MCP stdio bridge for Claude and other agents
"""
from __future__ import annotations

import json
import os
import sys
import time

from . import client, paths, power


def _core_pid() -> int | None:
    try:
        pid = int(paths.pid_path().read_text("utf-8").strip())
    except (OSError, ValueError):
        return None
    import psutil
    try:
        p = psutil.Process(pid)
        return pid if "jarvis" in " ".join(p.cmdline()).lower() else None
    except psutil.Error:
        return None


def jarvis_processes() -> list[dict]:
    import psutil
    out = []
    for p in psutil.process_iter(["pid", "name", "cmdline", "create_time", "memory_info"]):
        cmd = " ".join(p.info["cmdline"] or [])
        if "python" in (p.info["name"] or "").lower() and "-m jarvis" in cmd and p.info["pid"] != os.getpid():
            role = "ui" if " ui" in cmd else "mcp" if " mcp" in cmd else "voice" if (" listen" in cmd or " say" in cmd) else "core" if " run" in cmd or cmd.rstrip().endswith("jarvis") else "cli"
            try:
                parent = p.ppid()
            except psutil.Error:
                parent = None
            out.append({"pid": p.info["pid"], "role": role, "mb": round(p.info["memory_info"].rss / 1048576, 1),
                        "started": time.strftime("%H:%M:%S", time.localtime(p.info["create_time"])), "ppid": parent})
    # A virtualenv's python(w).exe is a small launcher that re-executes the real interpreter with
    # the same command line. Report the real one and fold the launcher into it.
    launchers = {p["ppid"] for p in out if any(q["pid"] == p["ppid"] and q["role"] == p["role"] for q in out)}
    return [p for p in out if p["pid"] not in launchers and p["role"] != "cli"]


def _kill(pid: int) -> bool:
    import psutil
    try:
        p = psutil.Process(pid)
        for c in p.children(recursive=True):
            c.kill()
        p.kill()
        p.wait(5)
        return True
    except psutil.Error:
        return False


def cmd_run(headless: bool = False) -> int:
    if _core_pid():
        try:
            client.request("POST", "/api/ui/show", {"window": "main"})
            return 0
        except client.NotRunning:
            print("A JARVIS process exists but is not responding. Run `jarvis doctor`.")
            return 1
    from .core import Runtime
    rt = Runtime(headless=headless)
    rt.start()
    if not headless and "--background" not in sys.argv:
        rt.show_ui("main")
    try:
        rt.run_forever()
    except KeyboardInterrupt:
        rt.shutdown()
    return 0


def cmd_power(want: str) -> int:
    """Deterministic master switch. If the core cannot be reached, the state is still written to
    disk and an unresponsive core is terminated, so OFF always wins."""
    try:
        if want == "toggle":
            _, st = client.request("GET", "/api/status")
            want = "suspended" if st["power"] == "active" else "active"
        status, payload = client.request("POST", "/api/power", {"state": want}, timeout=10)
        if status == 200:
            print(f"JARVIS is {'ON' if payload['power'] == 'active' else 'OFF'}")
            return 0
        print(f"error: {payload}")
    except client.NotRunning:
        pass
    if want == "toggle":
        want = "suspended" if power.read_state() == "active" else "active"
    power.write_state(want)
    pid = _core_pid()
    if pid and want == "suspended":
        _kill(pid)
        print("JARVIS was not responding: it has been terminated and will start switched OFF.")
    else:
        print(f"JARVIS is not running. It will start {'ON' if want == 'active' else 'OFF'}.")
    return 0


def cmd_quit() -> int:
    try:
        client.request("POST", "/api/quit", {})
        for _ in range(30):
            if not _core_pid():
                break
            time.sleep(0.2)
    except client.NotRunning:
        pass
    pid = _core_pid()
    if pid:
        _kill(pid)
    for p in jarvis_processes():
        if p["role"] in ("core", "ui", "voice"):
            _kill(p["pid"])
    print("JARVIS has exited.")
    return 0


def cmd_status() -> int:
    try:
        _, st = client.request("GET", "/api/status")
    except client.NotRunning:
        print(f"JARVIS is not running (EXITED). Saved switch position: {'ON' if power.read_state() == 'active' else 'OFF'}.")
        return 0
    print(json.dumps(st, indent=2))
    return 0


def cmd_doctor() -> int:
    procs = jarvis_processes()
    core = _core_pid()
    print(f"Switch position on disk : {'ON' if power.read_state() == 'active' else 'OFF'}")
    print(f"Core process            : {core or 'not running'}")
    problems = []
    for p in procs:
        flag = ""
        if p["role"] == "core" and p["pid"] != core:
            flag = "  <-- unexpected: a core process that is not the registered one"
            problems.append(p)
        if p["role"] == "ui" and not core:
            flag = "  <-- unexpected: a window host with no core"
            problems.append(p)
        print(f"  pid {p['pid']:>6}  {p['role']:<5} {p['mb']:>7} MB  since {p['started']}{flag}")
    if not procs:
        print("  no JARVIS processes")
    if problems:
        print(f"\n{len(problems)} unexpected process(es). They were NOT restarted or killed. "
              "Run `jarvis quit` to terminate every JARVIS process.")
        return 2
    print("\nNo unexpected processes.")
    return 0


def cmd_install() -> int:
    from . import install
    r = install.register()
    print("built      ", r["exe"])
    for link in r["shortcuts"]:
        print("shortcut   ", link)
    print("registered  Settings > Apps > Installed apps > JARVIS  (and Win+R: jarvis)")
    return 0


def cmd_uninstall() -> int:
    from . import install
    cmd_quit()
    for item in install.unregister()["removed"]:
        print("removed", item)
    print("JARVIS is unregistered. Your data, settings and the D:\\JARVIS folder were left in place.")
    return 0


def main(argv: list[str] | None = None) -> int:
    if sys.stdout is None or sys.stderr is None:   # pythonw has no console: make print() harmless
        sys.stdout = sys.stderr = open(os.devnull, "w")  # noqa: SIM115
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "run"
    if cmd == "run":
        return cmd_run(headless="--headless" in args)
    if cmd in ("on", "off", "toggle"):
        return cmd_power({"on": "active", "off": "suspended", "toggle": "toggle"}[cmd])
    if cmd == "quit":
        return cmd_quit()
    if cmd == "status":
        return cmd_status()
    if cmd == "doctor":
        return cmd_doctor()
    if cmd == "install":
        return cmd_install()
    if cmd == "uninstall":
        return cmd_uninstall()
    if cmd == "say":
        from . import voice
        return voice.say_main(args[1:])
    if cmd == "listen":
        from . import listener
        return listener.main(args[1] if len(args) > 1 else "--once")
    if cmd == "mcp":
        from . import mcp_stdio
        return mcp_stdio.main()
    if cmd == "ui":
        from . import ui_host
        show = args[args.index("--show") + 1] if "--show" in args else "main"
        page = args[args.index("--page") + 1] if "--page" in args else None
        return ui_host.main(show, page)
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
