"""Subprocess execution with cancellation, timeouts, bounded output capture and tree kill.

Never uses shell=True. Commands are argv lists; .cmd/.bat shims are wrapped in `cmd /c` only
after rejecting shell metacharacters.
"""
from __future__ import annotations

import collections
import os
import shutil
import subprocess
import threading
import time
from typing import Callable

NO_WINDOW = 0x08000000
NEW_GROUP = 0x00000200
_META = set("&|<>^%\"\n\r")


class ProcError(Exception):
    pass


def resolve_argv(argv: list[str], cwd: str | None = None) -> list[str]:
    if not argv or not all(isinstance(a, str) and a for a in argv):
        raise ProcError("command must be a non-empty list of strings")
    exe = argv[0]
    found = shutil.which(exe, path=(cwd + os.pathsep if cwd else "") + os.environ.get("PATH", ""))
    if found is None and os.path.isfile(exe):
        found = exe
    if found is None:
        raise ProcError(f"program not found: {exe}")
    if found.lower().endswith((".cmd", ".bat")):
        if any(ch in _META for a in argv[1:] for ch in a):
            raise ProcError("arguments contain shell metacharacters, which are not allowed for batch programs")
        return [os.environ.get("ComSpec", "cmd.exe"), "/d", "/c", found] + argv[1:]
    return [found] + argv[1:]


def kill_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)


class _Capture:
    """Keeps the first `head` and last `tail` lines so huge outputs stay bounded but useful."""

    def __init__(self, head: int = 150, tail: int = 500):
        self.head: list[str] = []
        self.tail: collections.deque[str] = collections.deque(maxlen=tail)
        self._head_max = head
        self.total = 0

    def add(self, line: str) -> None:
        self.total += 1
        if len(self.head) < self._head_max:
            self.head.append(line)
        else:
            self.tail.append(line)

    def text(self) -> str:
        dropped = self.total - len(self.head) - len(self.tail)
        mid = [f"\n… {dropped} line(s) omitted …\n"] if dropped > 0 else []
        return "".join(self.head + mid + list(self.tail))[-80_000:]


def run(argv: list[str], cwd: str | None = None, timeout: float = 120.0,
        cancel: threading.Event | None = None, progress: Callable[[str], None] | None = None,
        env: dict | None = None) -> dict:
    """Run to completion. Returns exit_code/stdout/stderr/duration; raises ProcError on
    launch failure. `timed_out`/`cancelled` are reported, never silently swallowed."""
    full = resolve_argv(argv, cwd)
    started = time.time()
    try:
        p = subprocess.Popen(full, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                             creationflags=NO_WINDOW | NEW_GROUP, env=env)
    except OSError as e:
        raise ProcError(f"could not start {argv[0]}: {e}")
    out, err = _Capture(), _Capture()
    last = [0.0]

    def pump(stream, cap: _Capture) -> None:
        for line in stream:
            cap.add(line)
            if progress and time.time() - last[0] > 1.0:
                last[0] = time.time()
                progress(line.strip()[:200])
        stream.close()

    threads = [threading.Thread(target=pump, args=(p.stdout, out), daemon=True),
               threading.Thread(target=pump, args=(p.stderr, err), daemon=True)]
    for t in threads:
        t.start()
    timed_out = cancelled = False
    while True:
        try:
            p.wait(0.2)
            break
        except subprocess.TimeoutExpired:
            if cancel is not None and cancel.is_set():
                cancelled = True
            elif time.time() - started > timeout:
                timed_out = True
            if cancelled or timed_out:
                kill_tree(p.pid)
                try:
                    p.wait(5)
                except subprocess.TimeoutExpired:
                    p.kill()
                break
    for t in threads:
        t.join(2)
    return {"exit_code": p.returncode, "stdout": out.text(), "stderr": err.text(),
            "duration_s": round(time.time() - started, 2), "timed_out": timed_out, "cancelled": cancelled,
            "command": argv}


def powershell(script: str, timeout: float = 30.0) -> str:
    """One-shot, hidden, non-interactive PowerShell for data Windows only exposes that way."""
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-Command", "[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + script],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout, creationflags=NO_WINDOW, stdin=subprocess.DEVNULL)
    if r.returncode != 0 and not r.stdout.strip():
        raise ProcError(r.stderr.strip()[:400] or f"powershell exited with {r.returncode}")
    return r.stdout
