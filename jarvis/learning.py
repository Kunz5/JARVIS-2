"""Learning: what makes JARVIS get better at working with one particular person.

  conversation   recent exchanges are carried into the next request, so follow-ups make sense
  memory         durable facts and preferences, extracted after each exchange, recalled by relevance
  habits         which apps and windows you work in, and when (titles only; no screen, no keys)
  picks          the suggestion you chose for a phrase ranks first next time

Everything is stored locally in SQLite, is visible and deletable in the Memory page, and stops
when JARVIS is switched off. Only the small, relevant slice needed for a request is ever sent to
the cloud model.
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import re
import threading
import time
from ctypes import wintypes
from typing import Any

from . import win32

log = logging.getLogger("jarvis.learning")

SCHEMA = """
CREATE TABLE IF NOT EXISTS convo(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, user TEXT, answer TEXT);
CREATE TABLE IF NOT EXISTS picks(phrase TEXT, action TEXT, title TEXT, n INTEGER DEFAULT 0, last REAL, PRIMARY KEY(phrase, action));
CREATE TABLE IF NOT EXISTS activity(id INTEGER PRIMARY KEY AUTOINCREMENT, start REAL, seconds REAL, process TEXT, title TEXT);
CREATE INDEX IF NOT EXISTS activity_start ON activity(start);
"""
_STOP = set("the a an and or of to in on for with my me i is are was be it this that what how why when where do does "
            "can you please your from at as by about into have has had will would should could "
            "user prefers prefer wants want likes like usually always often being called".split())
_PRIVATE_TITLE = re.compile(r"inprivate|incognito|private browsing|private window|password|bitwarden|1password|keepass|"
                            r"lastpass|bank|net ?banking|otp|cvv|sign in|log ?in", re.I)
_SKIP_PROCESS = {"lockapp.exe", "searchhost.exe", "shellexperiencehost.exe", "startmenuexperiencehost.exe",
                 "pythonw.exe", "python.exe", "keepass.exe", "bitwarden.exe", "1password.exe", "credentialuibroker.exe"}
_WINEVENTPROC = ctypes.WINFUNCTYPE(None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND, wintypes.LONG,
                                   wintypes.LONG, wintypes.DWORD, wintypes.DWORD)
win32.user32.SetWinEventHook.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, _WINEVENTPROC,
                                         wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
win32.user32.SetWinEventHook.restype = wintypes.HANDLE
win32.user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]

REFLECT = """You maintain long-term memory about one user of a personal assistant. From the exchange below, extract at most 2 things worth remembering for FUTURE requests:
- "preference": how they want to be addressed or answered, tone, format, defaults they chose, corrections they made
- "fact": stable facts about them - their projects, subjects, tools, schedule, people, goals
Do NOT save: one-off task details; file names from a single search; instructions that apply only to this one answer ("one line", "briefly", "in a table") unless the user says always/from now on; anything already in "Known", even if worded differently. Write each as one short third-person sentence ("Prefers ...", "Is preparing for ...").
Return ONLY a JSON array like [{"kind":"preference","text":"..."}]. Return [] if nothing qualifies - that is the usual answer."""


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]{3,}", text.lower()) if w not in _STOP}


def _phrase(text: str) -> str:
    return " ".join(text.lower().split())[:120]


def action_key(action: dict) -> str:
    """Stable identity of a suggestion, so 'the thing you picked last time' can be recognised."""
    a = {k: v for k, v in action.items() if k != "context_tool"}
    return json.dumps(a, sort_keys=True, default=str)[:400]


# Only exchanges where the user talks about themselves or how they want things are worth learning from.
_PERSONAL = re.compile(r"\b(i|i'm|im|my|me|mine|call me|from now on|always|never|prefer|remember|don't|dont|"
                       r"stop|instead|wrong|didn'?t work|not what)\b", re.I)


class Learning:
    def __init__(self, rt: Any):
        self.rt = rt
        rt.db.conn().executescript(SCHEMA)
        try:
            rt.db.run("ALTER TABLE memory ADD COLUMN source TEXT")
        except Exception:  # noqa: BLE001 — column already exists
            pass
        self._hook = None
        self._proc = _WINEVENTPROC(self._on_foreground)       # must stay referenced while hooked
        self._current: dict | None = None
        self._last_reflect = 0.0
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ lifecycle
    def enabled(self, what: str) -> bool:
        return bool(self.rt.settings.get(f"learning.{what}", True)) and self.rt.power.active

    def start(self) -> None:
        """Begin observing foreground-window changes (event-driven: Windows calls us, we never poll)."""
        if not self.enabled("observe_activity") or self._hook or not self.rt.shell:
            return

        def install() -> None:
            self._hook = win32.user32.SetWinEventHook(3, 3, None, self._proc, 0, 0, 0)   # EVENT_SYSTEM_FOREGROUND
        self.rt.shell.post(install)

    def stop(self) -> None:
        if self._hook and self.rt.shell:
            hook, self._hook = self._hook, None
            self.rt.shell.post(lambda: win32.user32.UnhookWinEvent(hook))
        self._close_session()

    def observing(self) -> bool:
        return bool(self._hook)

    # ------------------------------------------------------------------ habits (activity)
    def _on_foreground(self, _hook: int, _event: int, hwnd: int, *_rest: int) -> None:
        try:
            if not hwnd or not self.enabled("observe_activity"):
                return
            n = win32.user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(n + 1)
            win32.user32.GetWindowTextW(hwnd, buf, n + 1)
            pid = wintypes.DWORD()
            win32.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            self.observe(win32._process_name(pid.value), buf.value)
        except Exception:  # noqa: BLE001 — never let a hook callback raise into Windows
            log.exception("activity hook failed")

    def observe(self, process: str, title: str, now: float | None = None) -> None:
        """Record that the user switched to this window. Private-looking windows are not recorded."""
        now = now or time.time()
        self._close_session(now)
        proc_l = (process or "").lower()
        if not proc_l or proc_l in _SKIP_PROCESS or _PRIVATE_TITLE.search(title or ""):
            return
        self._current = {"start": now, "process": proc_l, "title": (title or "")[:120]}

    def _close_session(self, now: float | None = None) -> None:
        cur, self._current = self._current, None
        if not cur:
            return
        seconds = (now or time.time()) - cur["start"]
        if 3 <= seconds <= 4 * 3600:                    # ignore flicker; cap sessions left open overnight
            self.rt.db.run("INSERT INTO activity(start,seconds,process,title) VALUES(?,?,?,?)",
                           (cur["start"], seconds, cur["process"], cur["title"]))

    def habits(self, days: int = 14) -> dict:
        since = time.time() - days * 86400
        self.rt.db.run("DELETE FROM activity WHERE start < ?", (time.time() - 45 * 86400,))     # retention
        apps = self.rt.db.all("SELECT process, ROUND(SUM(seconds)/3600.0, 1) hours, COUNT(*) switches FROM activity "
                              "WHERE start>? GROUP BY process ORDER BY SUM(seconds) DESC LIMIT 8", (since,))
        hours = self.rt.db.all("SELECT CAST(strftime('%H', start, 'unixepoch', 'localtime') AS INTEGER) h, SUM(seconds) s "
                               "FROM activity WHERE start>? GROUP BY h ORDER BY s DESC LIMIT 3", (since,))
        titles = self.rt.db.all("SELECT title, process, ROUND(SUM(seconds)/60.0) minutes FROM activity WHERE start>? "
                                "AND title<>'' GROUP BY title, process ORDER BY SUM(seconds) DESC LIMIT 8", (since,))
        total = self.rt.db.one("SELECT COALESCE(SUM(seconds),0) s, COUNT(*) n FROM activity WHERE start>?", (since,))
        now = self._current
        return {"days": days, "hours_observed": round(total["s"] / 3600, 1), "sessions": total["n"],
                "top_apps": apps, "busiest_hours": [f"{r['h']:02d}:00" for r in hours], "top_windows": titles,
                "current": {"process": now["process"], "title": now["title"]} if now else None}

    def habits_line(self) -> str:
        """A compact summary for the model's context (kept short: it is sent with requests)."""
        h = self.habits()
        parts = []
        if h["current"]:
            parts.append(f"Right now the user is in {h['current']['process']} ({h['current']['title'][:60]}).")
        if h["top_apps"]:
            parts.append("Most-used apps lately: " + ", ".join(f"{a['process'].replace('.exe', '')} {a['hours']}h" for a in h["top_apps"][:5]) + ".")
        if h["busiest_hours"]:
            parts.append("Usually active around " + ", ".join(h["busiest_hours"]) + ".")
        return " ".join(parts)

    # ------------------------------------------------------------------ memory
    def recall(self, text: str, limit: int = 6) -> list[str]:
        want = _words(text)
        rows = self.rt.db.all("SELECT kind, text, ts FROM memory ORDER BY ts DESC LIMIT 400")
        prefs = [r["text"] for r in rows if r["kind"] == "preference"][:10]
        scored = []
        for r in rows:
            if r["kind"] == "preference":
                continue
            overlap = len(want & _words(r["text"]))
            if overlap:
                scored.append((overlap, r["ts"], r["text"]))
        scored.sort(reverse=True)
        return prefs + [t for _, _, t in scored[:limit]]

    def remember(self, text: str, kind: str = "fact", source: str = "learned") -> int | None:
        """Store unless something equivalent is already known. Returns the row id or None."""
        text = " ".join(text.split())[:400]
        new = _words(text)
        if not new:
            return None
        for r in self.rt.db.all("SELECT text FROM memory ORDER BY ts DESC LIMIT 400"):
            old = _words(r["text"])
            if old and (len(new & old) / len(new | old) >= 0.5 or new <= old or old <= new):
                return None
        cur = self.rt.db.run("INSERT INTO memory(ts,kind,text,source) VALUES(?,?,?,?)", (time.time(), kind, text, source))
        self.rt.bus.publish("learned", {"id": cur.lastrowid, "kind": kind, "text": text})
        return cur.lastrowid

    # ------------------------------------------------------------------ conversation
    def conversation(self, minutes: float = 30, turns: int = 3) -> list[dict]:
        rows = self.rt.db.all("SELECT user, answer FROM convo WHERE ts>? ORDER BY id DESC LIMIT ?",
                              (time.time() - minutes * 60, turns))
        out: list[dict] = []
        for r in reversed(rows):
            out += [{"role": "user", "content": r["user"][:400]}, {"role": "assistant", "content": r["answer"][:500]}]
        return out

    def context_block(self, text: str) -> str:
        parts = []
        if self.rt.settings.get("learning.remember", True):
            rows = self.rt.db.all("SELECT text FROM memory WHERE kind='preference' ORDER BY ts DESC LIMIT 10")
            prefs = [r["text"][:200] for r in rows]
            facts = [k[:200] for k in self.recall(text) if k not in prefs]
            if prefs:
                parts.append("The user's standing preferences - follow every one of these in every reply: " + " | ".join(prefs))
            if facts:
                parts.append("What you know about the user: " + " | ".join(facts))
        if self.rt.settings.get("learning.observe_activity", True):
            line = self.habits_line()
            if line:
                parts.append(line)
        return "\n".join(parts)

    def after_exchange(self, user: str, answer: str) -> None:
        """Called when an AI request finishes: keep the turn, then (off the hot path) learn from it."""
        if not answer:
            return
        self.rt.db.run("INSERT INTO convo(ts,user,answer) VALUES(?,?,?)", (time.time(), user[:2000], answer[:4000]))
        self.rt.db.run("DELETE FROM convo WHERE id NOT IN (SELECT id FROM convo ORDER BY id DESC LIMIT 200)")
        if not self.enabled("remember") or time.time() - self._last_reflect < 20:
            return
        if not _PERSONAL.search(user):
            return                                       # nothing personal said: don't spend free quota on it
        self._last_reflect = time.time()
        threading.Thread(target=self._reflect, args=(user, answer), name="reflect", daemon=True).start()

    def _reflect(self, user: str, answer: str) -> None:
        try:
            if self.rt.busy():
                return                                   # learning is optional work: never compete with the user
            known = " | ".join(self.recall(user)[:8]) or "(nothing yet)"
            res = self.rt.gateway.chat(optional=True, messages=[{"role": "system", "content": REFLECT},
                 {"role": "user", "content": f"Known: {known}\n\nUser said: {user[:1200]}\n\nAssistant answered: {answer[:800]}"}],
                tier="fast", max_tokens=600, temperature=0)
            m = re.search(r"\[.*\]", res["content"], re.S)
            items = json.loads(m.group(0)) if m else []
            for it in items[:2] if isinstance(items, list) else []:
                if isinstance(it, dict) and isinstance(it.get("text"), str) and it.get("kind") in ("preference", "fact"):
                    self.remember(it["text"], it["kind"])
        except Exception as e:  # noqa: BLE001 — learning must never surface as an error to the user
            log.info("reflection skipped: %s", e)
        finally:
            self.rt.db.close_thread()

    # ------------------------------------------------------------------ picks
    def picked(self, phrase: str, action: dict, title: str) -> None:
        p = _phrase(phrase)
        if not p or action.get("type") in ("fill",):
            return
        self.rt.db.run("INSERT INTO picks(phrase,action,title,n,last) VALUES(?,?,?,1,?) ON CONFLICT(phrase,action) "
                       "DO UPDATE SET n=n+1, last=excluded.last", (p, action_key(action), title[:120], time.time()))

    def boosts(self, phrase: str) -> dict[str, float]:
        """action key -> score bonus for this phrase, from what was chosen before."""
        rows = self.rt.db.all("SELECT action, n FROM picks WHERE phrase=?", (_phrase(phrase),))
        return {r["action"]: min(60.0, 30.0 + r["n"] * 6.0) for r in rows}

    def status(self) -> dict:
        m = self.rt.db.one("SELECT COUNT(*) n, SUM(CASE WHEN source='learned' THEN 1 ELSE 0 END) learned FROM memory")
        return {"observing": self.observing(), "memories": m["n"], "learned": m["learned"] or 0,
                "conversations": self.rt.db.one("SELECT COUNT(*) n FROM convo")["n"],
                "activity_sessions": self.rt.db.one("SELECT COUNT(*) n FROM activity")["n"]}
