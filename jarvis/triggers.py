"""Automation triggers: schedules, reminders and folder watches.

Everything here blocks on OS primitives. The scheduler sleeps until the next due time (or
forever when nothing is scheduled); folder watches use FindFirstChangeNotification, so there
is no polling and no directory scanning until Windows reports a change.
"""
from __future__ import annotations

import ctypes
import logging
import os
import re
import threading
import time
from ctypes import wintypes
from typing import Any

log = logging.getLogger("jarvis.triggers")

_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_PARTIAL = (".crdownload", ".part", ".tmp", ".download", ".partial")

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.FindFirstChangeNotificationW.argtypes = [wintypes.LPCWSTR, wintypes.BOOL, wintypes.DWORD]
_k32.FindFirstChangeNotificationW.restype = wintypes.HANDLE
_k32.FindNextChangeNotification.argtypes = [wintypes.HANDLE]
_k32.FindCloseChangeNotification.argtypes = [wintypes.HANDLE]
_k32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
_k32.CreateEventW.restype = wintypes.HANDLE
_k32.SetEvent.argtypes = [wintypes.HANDLE]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.WaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL, wintypes.DWORD]
_k32.WaitForMultipleObjects.restype = wintypes.DWORD
_k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_k32.WaitForSingleObject.restype = wintypes.DWORD
_INVALID = wintypes.HANDLE(-1).value
_INFINITE = 0xFFFFFFFF


def parse_interval(text: str) -> float:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(s|m|h|d)\s*", str(text).lower())
    if not m:
        raise ValueError(f"bad interval '{text}' (use e.g. 30m, 2h, 1d)")
    seconds = float(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
    return max(60.0, seconds)  # never tighter than a minute


def next_fire(trigger: dict, after: float) -> float:
    """Next fire time strictly after `after` for a schedule trigger. Raises ValueError if malformed."""
    if trigger.get("every"):
        return after + parse_interval(trigger["every"])
    daily = trigger.get("daily")
    if not daily:
        raise ValueError("schedule trigger needs `every` or `daily`")
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(daily).strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValueError(f"bad time '{daily}' (use HH:MM)")
    days = [str(d).lower()[:3] for d in trigger.get("days", [])] or _DAYS
    if any(d not in _DAYS for d in days):
        raise ValueError(f"bad day in {trigger.get('days')}")
    lt = time.localtime(after)
    base = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, int(m.group(1)), int(m.group(2)), 0, 0, 0, -1))
    for add in range(0, 8):
        t = time.localtime(base + add * 86400)
        # rebuild from calendar fields so DST shifts cannot move the wall-clock time
        cand = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, int(m.group(1)), int(m.group(2)), 0, 0, 0, -1))
        if cand > after and _DAYS[time.localtime(cand).tm_wday] in days:
            return cand
    raise ValueError("could not compute next run")


class Triggers:
    def __init__(self, rt: Any):
        self.rt = rt
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._sched_thread: threading.Thread | None = None
        self._watch_thread: threading.Thread | None = None
        self._watch_stop: int | None = None
        self._lock = threading.Lock()
        self.schedule: list[dict] = []     # {slug, name, trigger, next, deferrals}
        self.watches: list[dict] = []      # {slug, name, path}
        self.errors: list[str] = []

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        with self._lock:
            if self._sched_thread and self._sched_thread.is_alive():
                return
            self._stop.clear()
            self._load()
            self._sched_thread = threading.Thread(target=self._scheduler, name="scheduler", daemon=True)
            self._sched_thread.start()
            self._start_watcher()

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            self._wake.set()
            if self._watch_stop:
                _k32.SetEvent(self._watch_stop)
            for t in (self._sched_thread, self._watch_thread):
                if t and t.is_alive():
                    t.join(4)
            self._sched_thread = self._watch_thread = None
            self.schedule, self.watches = [], []

    def reload(self) -> None:
        if self.rt.power.active:
            self.stop()
            self.start()

    def wake(self) -> None:
        self._wake.set()

    def running(self) -> bool:
        return bool(self._sched_thread and self._sched_thread.is_alive())

    def describe(self) -> dict:
        return {"running": self.running(),
                "schedules": [{"workflow": s["name"], "next": s["next"]} for s in self.schedule],
                "watches": [{"workflow": w["name"], "path": w["path"]} for w in self.watches],
                "errors": self.errors}

    def _load(self) -> None:
        self.schedule, self.watches, self.errors = [], [], []
        now = time.time()
        for wf in self.rt.workflow_list():
            for trig in wf.get("triggers", []):
                try:
                    kind = trig.get("type")
                    if kind == "schedule":
                        self.schedule.append({"slug": wf["slug"], "name": wf["name"], "trigger": trig,
                                              "next": next_fire(trig, now), "deferrals": 0})
                    elif kind == "folder":
                        path = os.path.abspath(os.path.expandvars(os.path.expanduser(str(trig.get("path", "")))))
                        if not os.path.isdir(path):
                            raise ValueError(f"folder does not exist: {path}")
                        self.watches.append({"slug": wf["slug"], "name": wf["name"], "path": path})
                    else:
                        raise ValueError(f"unknown trigger type '{kind}'")
                except ValueError as e:
                    self.errors.append(f"{wf['name']}: {e}")

    # ------------------------------------------------------------------ scheduler
    def _scheduler(self) -> None:
        while not self._stop.is_set():
            try:
                timeout = self._tick()
            except Exception:  # noqa: BLE001 — the scheduler must survive anything a workflow throws at it
                log.exception("scheduler tick failed")
                timeout = 60.0
            self._wake.wait(timeout)
            self._wake.clear()
        self.rt.db.close_thread()

    def _tick(self) -> float | None:
        """Fire what is due; return seconds until the next due item (None = sleep until woken)."""
        rt, now = self.rt, time.time()
        upcoming: list[float] = []
        for r in rt.db.all("SELECT id, text, action FROM reminders WHERE fired=0 AND due<=?", (now,)):
            rt.db.run("UPDATE reminders SET fired=1 WHERE id=?", (r["id"],))
            if r["action"]:
                self._run_timed(r)
                continue
            rt.notify("Reminder", r["text"], force=True)
            rt.bus.publish("reminder", {"id": r["id"], "text": r["text"]})
            threading.Thread(target=self._reminder_card, args=(r["text"],), name="reminder-card", daemon=True).start()
        nxt = rt.db.one("SELECT MIN(due) d FROM reminders WHERE fired=0")
        if nxt and nxt["d"]:
            upcoming.append(nxt["d"])
        for s in self.schedule:
            if s["next"] <= now:
                due = s["next"]
                if rt.busy() and s["deferrals"] < 6 and not s["trigger"].get("urgent"):
                    s["deferrals"] += 1          # the laptop is under load: step aside for 5 minutes
                    s["next"] = now + 300
                    log.info("deferred '%s' (system busy)", s["name"])
                else:
                    s["deferrals"] = 0
                    s["next"] = next_fire(s["trigger"], now)
                    self._fire(s["slug"], "schedule", {"scheduled_for": due}, f"sched:{s['slug']}:{int(due)}")
            upcoming.append(s["next"])
        rt.engine.expire_approvals()
        pend = rt.db.one("SELECT MIN(created_at) c FROM approvals WHERE state='pending'")
        if pend and pend["c"]:
            upcoming.append(pend["c"] + float(rt.settings.get("permissions.approval_timeout_minutes", 30)) * 60 + 1)
        if not upcoming:
            return None
        return max(1.0, min(min(upcoming) - time.time(), 3600.0))

    def _reminder_card(self, text: str) -> None:
        """A reminder you can't miss: it is spoken, and a card stays on top until you answer it."""
        try:
            self.rt.voice.say(f"Reminder: {text}", force=True)
        except Exception:  # noqa: BLE001 — speech is a bonus; the card is the reminder
            pass
        box = ctypes.WinDLL("user32").MessageBoxW
        box.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
        # YES/NO, information icon, topmost, system-modal, brought to the front
        answer = box(None, f"{text}\n\nSnooze for 10 minutes?", "JARVIS reminder", 0x4 | 0x40 | 0x40000 | 0x1000 | 0x10000)
        if answer == 6 and self.rt.power.active:          # Yes
            self.rt.db.run("INSERT INTO reminders(due,text) VALUES(?,?)", (time.time() + 600, text))
            self.wake()
        self.rt.db.close_thread()

    def _run_timed(self, r: dict) -> None:
        """A one-off action you scheduled ("send this at 9:57"). You approved it when you scheduled it,
        so it runs like a trusted workflow; deleting still asks."""
        import json
        try:
            spec = json.loads(r["action"])
            self.rt.engine.submit(r["text"][:200], [{"id": "s1", "tool": spec["tool"], "args": spec.get("args", {})}],
                                  "workflow", kind="workflow", trusted=True, idem_key=f"timed:{r['id']}")
        except Exception as e:  # noqa: BLE001 — report, don't kill the scheduler
            log.warning("timed action %s failed to start: %s", r["id"], e)
            self.rt.notify("Scheduled action failed", f"{r['text']}: {e}"[:200], force=True)

    def _fire(self, slug: str, origin: str, trigger: dict, idem: str) -> None:
        try:
            self.rt.run_workflow(slug, origin=origin, trigger=trigger, idem_key=idem)
        except Exception as e:  # noqa: BLE001 — one bad workflow must not stop the others
            log.warning("trigger for %s failed: %s", slug, e)
            self.rt.notify("Automation failed to start", f"{slug}: {e}"[:200])

    # ------------------------------------------------------------------ folder watches
    def _start_watcher(self) -> None:
        if not self.watches:
            return
        self._watch_stop = _k32.CreateEventW(None, True, False, None)
        self._watch_thread = threading.Thread(target=self._watcher, name="folder-watch", daemon=True)
        self._watch_thread.start()

    @staticmethod
    def _listing(path: str) -> set[str]:
        try:
            return {e.name for e in os.scandir(path) if e.is_file() and not e.name.lower().endswith(_PARTIAL)}
        except OSError:
            return set()

    def _watcher(self) -> None:
        stop = self._watch_stop
        watches = self.watches[:60]
        handles, live = [], []
        for w in watches:
            h = _k32.FindFirstChangeNotificationW(w["path"], False, 0x1 | 0x10)  # FILE_NAME | LAST_WRITE
            if h and h != _INVALID:
                handles.append(h)
                live.append({**w, "seen": self._listing(w["path"])})
            else:
                self.errors.append(f"{w['name']}: cannot watch {w['path']}")
        arr = (wintypes.HANDLE * (len(handles) + 1))(stop, *handles)
        try:
            while True:
                rc = _k32.WaitForMultipleObjects(len(arr), arr, False, _INFINITE)
                if rc == 0 or rc >= len(arr):      # stop event, or a wait failure
                    break
                w = live[rc - 1]
                # Debounce: let the burst of writes settle, then look once.
                while True:
                    _k32.FindNextChangeNotification(handles[rc - 1])
                    if _k32.WaitForSingleObject(stop, 2500) == 0:
                        return
                    if _k32.WaitForSingleObject(handles[rc - 1], 0) != 0:
                        break
                now = self._listing(w["path"])
                new = sorted(now - w["seen"])
                w["seen"] = now
                if new and self.rt.power.active:
                    files = [os.path.join(w["path"], n) for n in new]
                    self._fire(w["slug"], "schedule", {"path": w["path"], "files": files, "file": files[0]},
                               f"watch:{w['slug']}:{files[0]}:{int(os.path.getmtime(files[0])) if os.path.exists(files[0]) else 0}")
        finally:
            for h in handles:
                _k32.FindCloseChangeNotification(h)
            _k32.CloseHandle(stop)
            self._watch_stop = None
            self.rt.db.close_thread()
