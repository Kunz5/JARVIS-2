"""Deterministic command router for the palette.

`suggest()` runs on every keystroke and is purely local: no model, no network. It turns text
into ranked, executable actions. Only an explicit "Ask AI" action ever reaches a cloud model.
"""
from __future__ import annotations

import ast
import operator
import os
import re
import time
from typing import Any

from . import fuzzy
from .index import KINDS
from .tools import apps as apps_tools
from .tools import projects as project_tools

_QUESTION = re.compile(r"^(why|how|what|when|where|who|which|should|can|could|is|are|does|do|explain|summari[sz]e|"
                       r"tell me|help me|write|draft|compare|analy[sz]e|plan)\b", re.I)
_OPEN = re.compile(r"^(open|launch|start|run|go to|show me)\s+(?:my\s+|the\s+|current\s+)*(.+)$", re.I)
_FIND = re.compile(r"^(find|search for|search|locate|show|list|where is|where are)\s+(.+)$", re.I)
_CLOSE = re.compile(r"^(close|quit|exit)\s+(.+)$", re.I)
_KILL = re.compile(r"^(kill|force quit|force close|end task)\s+(.+)$", re.I)
_FOCUS = re.compile(r"^(focus|switch to|go to window|bring up)\s+(.+)$", re.I)
_TESTS = re.compile(r"^(?:run\s+)?(?:the\s+)?(?:(.+?)\s+tests?|tests?\s+(?:for|in|on)\s+(.+))$", re.I)
_REMIND = re.compile(r"^remind me (?:to\s+)?(.+?)\s+(in\s+\d+(?:\.\d+)?\s*(?:min(?:ute)?s?|h(?:ou)?rs?|m|h)|"
                     r"(?:(?:today|tomorrow)\s+)?at\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?|tomorrow)$", re.I)
_NOTE = re.compile(r"^(?:note|remember|save note)[:\s]+(.+)$", re.I)
_WEB = re.compile(r"^(?:google|search the web for|search web for|web search|look up)\s+(.+)$", re.I)
_URL = re.compile(r"^(https?://\S+|www\.\S+|[\w-]+(?:\.[\w-]+)*\.(?:com|org|net|io|dev|in|edu|gov|ai|app|co|me|tv)(?:/\S*)?)$", re.I)
_CALC = re.compile(r"^[\d\s.+\-*/()%^,]+$")
_DIAG = re.compile(r"(overheat|too hot|heating|\bhot\b|fan|noise|loud|slow|lag|freez|stutter|crash|blue ?screen|battery|"
                   r"storage|disk space|out of space|memory|\bram\b|performance)", re.I)
_WHEN = [(re.compile(r"\b(?:from|edited|modified|changed|created|downloaded)?\s*today\b", re.I), 1),
         (re.compile(r"\b(?:from|edited|modified|changed|created|downloaded)?\s*yesterday\b", re.I), 2),
         (re.compile(r"\b(?:from|edited|modified|changed)?\s*(?:this|past|last)\s+week\b", re.I), 7),
         (re.compile(r"\b(?:from|edited|modified|changed)?\s*(?:this|past|last)\s+month\b", re.I), 31),
         (re.compile(r"\brecent(?:ly)?(?:\s+(?:edited|modified|changed))?\b", re.I), 3)]
_IN = re.compile(r"\b(?:in|inside|from|under)\s+(?:my\s+|the\s+)?(downloads|documents|desktop|pictures|videos|music)\b", re.I)
_FILLER = re.compile(r"\b(all|my|the|files?|named|called|that|i|a|an|of|folder)\b", re.I)

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Mod: operator.mod, ast.Pow: operator.pow, ast.USub: operator.neg, ast.UAdd: operator.pos,
        ast.FloorDiv: operator.floordiv}


def calc(expr: str) -> float | int | None:
    """Arithmetic only, evaluated over the AST (never eval)."""
    def ev(n: ast.AST) -> Any:
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            a, b = ev(n.left), ev(n.right)
            if isinstance(n.op, ast.Pow) and (abs(b) > 200 or abs(a) > 1e6):
                raise ValueError("too large")
            return _OPS[type(n.op)](a, b)
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.operand))
        raise ValueError("unsupported")
    try:
        v = ev(ast.parse(expr.replace("^", "**").replace(",", ""), mode="eval").body)
        return round(v, 10) if isinstance(v, float) else v
    except (ValueError, SyntaxError, ZeroDivisionError, TypeError, OverflowError, RecursionError):
        return None


def parse_when(text: str) -> float | None:
    """'in 10 minutes' | 'at 5pm' | 'tomorrow at 9:30am' | 'tomorrow' -> epoch seconds."""
    t = text.strip().lower()
    m = re.fullmatch(r"in\s+(\d+(?:\.\d+)?)\s*(min(?:ute)?s?|m|h(?:ou)?rs?|h)", t)
    if m:
        return time.time() + float(m.group(1)) * (3600 if m.group(2).startswith("h") else 60)
    day = 1 if "tomorrow" in t else 0
    m = re.search(r"at\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", t)
    hour, minute = 9, 0
    if m:
        hour, minute = int(m.group(1)), int(m.group(2) or 0)
        if m.group(3) == "pm" and hour < 12:
            hour += 12
        if m.group(3) == "am" and hour == 12:
            hour = 0
        if hour > 23 or minute > 59:
            return None
    elif not day:
        return None
    lt = time.localtime()
    due = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + day, hour, minute, 0, 0, 0, -1))
    if due <= time.time() and not day:
        due += 86400 if m and m.group(3) else 0
        if due <= time.time():
            due = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + 1, hour, minute, 0, 0, 0, -1))
    return due


def parse_file_query(text: str) -> dict:
    """'all pdfs in downloads from yesterday' -> file_search arguments."""
    args: dict[str, Any] = {}
    rest = text
    for rx, days in _WHEN:
        if rx.search(rest):
            args["modified_within_days"] = days
            rest = rx.sub(" ", rest)
            break
    m = _IN.search(rest)
    if m:
        from . import win32
        args["folder"] = win32.known_folder(m.group(1))
        rest = _IN.sub(" ", rest)
    words = []
    for w in rest.split():
        lw = w.lower().strip(",.")
        if lw in KINDS and "kind" not in args:
            args["kind"] = lw
        elif lw in ("folders", "directories", "folder", "directory") and "folders_only" not in args and lw.endswith("s"):
            args["folders_only"] = True
        else:
            words.append(w)
    args["query"] = " ".join(_FILLER.sub(" ", " ".join(words)).split())
    return args


def _item(title: str, subtitle: str, kind: str, action: dict, score: float, **extra: Any) -> dict:
    return {"title": title, "subtitle": subtitle, "kind": kind, "action": action, "score": round(score, 1), **extra}


def _tool(tool: str, **args: Any) -> dict:
    return {"type": "tool", "tool": tool, "args": args}


BUILTINS = [
    ("JARVIS: switch off", "Suspend everything — tasks, automations, hotkeys, bridge", "power", {"type": "builtin", "name": "power_off"}, ["jarvis off", "off", "disable jarvis", "suspend", "switch off", "turn off jarvis"]),
    ("JARVIS: switch on", "Resume normal operation", "power", {"type": "builtin", "name": "power_on"}, ["jarvis on", "on", "enable jarvis", "resume", "switch on", "turn on jarvis"]),
    ("Quit JARVIS", "Exit completely, including the background process", "power", {"type": "builtin", "name": "quit"}, ["quit jarvis", "exit jarvis"]),
    ("Open JARVIS", "Main window", "command", {"type": "builtin", "name": "open_main", "page": "command"}, ["jarvis", "open jarvis", "main window", "home"]),
    ("Activity", "Running tasks, approvals and history", "command", {"type": "builtin", "name": "open_main", "page": "activity"}, ["activity", "tasks", "approvals", "history", "running"]),
    ("Workflows", "Saved automations", "command", {"type": "builtin", "name": "open_main", "page": "workflows"}, ["workflows", "automations"]),
    ("System", "Live diagnostics", "command", {"type": "builtin", "name": "open_main", "page": "system"}, ["system", "diagnostics", "system status", "monitor"]),
    ("Settings", "Providers, permissions, shortcuts", "command", {"type": "builtin", "name": "open_main", "page": "settings"}, ["settings", "preferences", "options", "api keys"]),
    ("Keyboard shortcuts", "", "command", {"type": "builtin", "name": "open_main", "page": "settings"}, ["hotkey", "hotkeys", "shortcut", "shortcuts", "keyboard shortcuts", "keys", "help"]),
    ("Rebuild file index", "Rescan the indexed folders now", "command", _tool("index_refresh"), ["reindex", "rebuild index", "refresh index", "index files"]),
    ("Lock screen", "Lock this computer", "system", _tool("lock_screen"), ["lock", "lock screen", "lock computer"]),
    ("System overview", "CPU, memory, disks, top processes", "system", _tool("system_overview"), ["cpu", "memory usage", "ram usage", "system overview", "top processes"]),
    ("GPU status", "Utilisation, VRAM and temperature", "system", _tool("system_gpu"), ["gpu", "vram", "gpu temperature"]),
    ("Startup programs", "What launches with Windows", "system", _tool("system_startup"), ["startup programs", "startup apps", "startup items"]),
    ("Recent crashes", "Application and system errors from the event log", "system", _tool("system_events"), ["crashes", "recent crashes", "event log", "errors"]),
    ("Open windows", "List application windows", "system", _tool("window_list"), ["windows", "open windows", "list windows"]),
    ("Pending reminders", "List reminders", "command", _tool("reminder_list"), ["reminders", "my reminders"]),
    ("Recent notes", "List saved notes", "command", _tool("note_search"), ["notes", "my notes", "memory"]),
]


class Router:
    def __init__(self, rt: Any):
        self.rt = rt

    # ------------------------------------------------------------------ sources
    def _apps(self, q: str, base: float = 0.0, limit: int = 5) -> list[dict]:
        try:
            catalogue = self.rt.db.kv_get("apps") or []
        except Exception:  # noqa: BLE001
            catalogue = []
        out = []
        for s, a in fuzzy.best(q, catalogue, key=lambda a: a["name"], minimum=40.0)[:limit]:
            out.append(_item(a["name"], "Application", "app", _tool("app_launch", name=a["name"]), s + base + 6))
        return out

    def _projects(self, q: str, base: float = 0.0, limit: int = 4) -> list[dict]:
        out = []
        for s, p in fuzzy.best(q, self.rt.db.kv_get("projects") or [], key=lambda p: p["name"], minimum=45.0)[:limit]:
            out.append(_item(p["name"], f"Project · {p['path']}", "project", _tool("project_open", name=p["path"]), s + base))
        return out

    def _workflows(self, q: str, base: float = 0.0, limit: int = 4) -> list[dict]:
        out = []
        for s, w in fuzzy.best(q, self.rt.workflow_list(), key=lambda w: w["name"], minimum=45.0)[:limit]:
            out.append(_item(w["name"], f"Workflow · {w.get('description') or str(len(w['steps'])) + ' steps'}",
                             "workflow", {"type": "workflow", "slug": w["slug"]}, s + base + 4))
        return out

    def _files(self, args: dict, base: float = 0.0, limit: int = 7) -> list[dict]:
        idx = self.rt.index
        exts = list(KINDS.get(args.get("kind", ""), []))
        after = time.time() - args["modified_within_days"] * 86400 if args.get("modified_within_days") else None
        rows = idx.search(args.get("query", ""), exts or None, args.get("folder"), after, None,
                          bool(args.get("folders_only")), limit)
        out = []
        for i, r in enumerate(rows):
            when = time.strftime("%d %b %Y", time.localtime(r["mtime"]))
            out.append(_item(r["name"], f"{r['dir']} · {when}", "folder" if r["is_dir"] else "file",
                             _tool("file_open", path=r["path"]), base + 48 - i * 1.5, path=r["path"]))
        return out

    def _builtins(self, q: str) -> list[dict]:
        out = []
        ql = q.lower()
        for title, sub, kind, action, keys in BUILTINS:
            s = max([fuzzy.score(ql, k) for k in keys] + [fuzzy.score(ql, title) * 0.9])
            if action.get("name") == "power_off" and not self.rt.power.active:
                continue
            if action.get("name") == "power_on" and self.rt.power.active:
                continue
            if title == "Keyboard shortcuts":
                reg = getattr(self.rt.shell, "registered", {}) or self.rt.settings.get("hotkeys", {})
                sub = f"Palette: {reg.get('palette', 'not set')} · On/off switch: {reg.get('toggle_power', 'not set')}"
            if s >= 55:
                out.append(_item(title, sub, kind, action, s + (10 if ql in keys else 0)))
        return out

    def _ai(self, q: str, score: float) -> dict:
        action: dict = {"type": "ai", "text": q}
        if _DIAG.search(q):
            concern = ("heat" if re.search(r"heat|hot|fan|noise|loud", q, re.I) else
                       "storage" if re.search(r"storage|disk|space", q, re.I) else
                       "crashes" if re.search(r"crash|blue", q, re.I) else "performance")
            action["context_tool"] = {"tool": "system_diagnose", "args": {"concern": concern}}
        configured = self.rt.gateway.configured()
        sub = "Cloud model with tools" if configured else "No AI provider key yet — add one in Settings"
        if "context_tool" in action:
            sub = "Collect diagnostics, then reason about them" + ("" if configured else " (needs an AI key)")
        return _item(f"Ask AI: {q}", sub, "ai", action, score)

    # ------------------------------------------------------------------ suggest
    def suggest(self, text: str, limit: int = 9) -> list[dict]:
        q = " ".join(text.split())
        if not q:
            return self._home()
        if not self.rt.power.active:
            # Switched off: the only thing the palette offers is the way back on (and out).
            return [i for i in self._builtins(q) if i["action"].get("name") in ("power_on", "quit", "open_main")] or \
                   [_item("JARVIS is switched off", "Type “on” to resume", "power", {"type": "builtin", "name": "power_on"}, 100)]
        items: list[dict] = []
        force_ai = q[0] in ">?"
        if force_ai:
            return [self._ai(q[1:].strip() or q, 100)]

        if _CALC.match(q) and re.search(r"[+\-*/%^]", q) and re.search(r"\d", q):
            v = calc(q)
            if v is not None:
                items.append(_item(f"= {v}", "Copy result to clipboard", "calc", _tool("clipboard_set", text=str(v)), 130))
        if _URL.match(q):
            items.append(_item(f"Open {q}", "In the default browser", "web", _tool("url_open", url=q), 120))
        m = _WEB.match(q)
        if m:
            items.append(_item(f"Search the web for “{m.group(1)}”", "Default browser", "web", _tool("web_search", query=m.group(1)), 125))
        m = _REMIND.match(q)
        if m:
            due = parse_when(m.group(2))
            if due:
                items.append(_item(f"Remind me: {m.group(1)}", time.strftime("%A %d %b, %H:%M", time.localtime(due)), "command",
                                   _tool("reminder_set", text=m.group(1), at=time.strftime("%Y-%m-%d %H:%M", time.localtime(due))), 130))
        m = _NOTE.match(q)
        if m:
            items.append(_item(f"Save note: {m.group(1)[:60]}", "To JARVIS memory", "command", _tool("note_add", text=m.group(1)), 125))
        m = _KILL.match(q)
        if m:
            items.append(_item(f"Force-kill {m.group(2)}", "Needs approval · unsaved work is lost", "system",
                               _tool("process_kill", target=m.group(2) if m.group(2).isdigit() or "." in m.group(2) else m.group(2) + ".exe"), 118))
        m = _CLOSE.match(q)
        if m and m.group(2).lower() not in ("jarvis",):
            items.append(_item(f"Close window: {m.group(2)}", "Polite close — the app may ask to save", "system",
                               _tool("window_action", query=m.group(2), action="close"), 116))
        m = _FOCUS.match(q)
        if m:
            items.append(_item(f"Switch to {m.group(2)}", "Bring window to front", "system", _tool("window_focus", query=m.group(2)), 116))
        m = _TESTS.match(q)
        if m:
            name = (m.group(1) or m.group(2) or "").strip()
            for s, p in fuzzy.best(name, self.rt.db.kv_get("projects") or [], key=lambda p: p["name"], minimum=45.0)[:2]:
                saved, detected = project_tools.commands_for(self.rt, p)
                if "test" in saved or "test" in detected:
                    items.append(_item(f"Run tests: {p['name']}", "Saved command" if "test" in saved else "Detected command · needs approval",
                                       "project", _tool("project_run", name=p["path"], command="test"), 112 + s / 10))

        m = _OPEN.match(q)
        if m:
            target = m.group(2)
            items += self._apps(target, 30) + self._workflows(target, 26) + self._projects(target, 24)
            items += self._files({"query": target}, 10, 5)
        m = _FIND.match(q)
        if m:
            fa = parse_file_query(m.group(2))
            if fa.get("query") or fa.get("kind") or fa.get("modified_within_days") or fa.get("folder"):
                files = self._files(fa, 55, 7)
                items += files
                desc = " · ".join(str(x) for x in [fa.get("kind"), fa.get("folder"),
                                                    f"last {fa['modified_within_days']}d" if fa.get("modified_within_days") else None] if x)
                items.append(_item(f"Search files: {fa.get('query') or 'everything'}", desc or "Full result list",
                                   "command", _tool("file_search", **{**fa, "limit": 50}), 100 if not files else 40))
        if not items or not (m or _OPEN.match(q)):
            items += self._builtins(q) + self._apps(q) + self._workflows(q) + self._projects(q)
            if len(q) >= 2:
                items += self._files(parse_file_query(q), 0, 6)

        strong = max((i["score"] for i in items), default=0)
        questionish = bool(_QUESTION.match(q)) or q.endswith("?") or len(q.split()) >= 7
        items.append(self._ai(q, 140 if questionish and strong < 110 else (62 if strong < 60 else 20)))
        boosts = self.rt.learning.boosts(q)            # what you chose for this phrase before ranks first
        if boosts:
            from .learning import action_key
            for it in items:
                it["score"] += boosts.get(action_key(it["action"]), 0)
        seen, out = set(), []
        for it in sorted(items, key=lambda i: -i["score"]):
            key = (it["title"], it["kind"])
            if key not in seen:
                seen.add(key)
                out.append(it)
        return out[:limit]

    def _home(self) -> list[dict]:
        items = []
        if not self.rt.power.active:
            return [_item("JARVIS is switched off", "Press Enter to switch on", "power", {"type": "builtin", "name": "power_on"}, 100)]
        counts = self.rt.engine.counts()
        if counts.get("pending_approvals"):
            items.append(_item(f"{counts['pending_approvals']} approval(s) waiting", "Review in Activity", "command",
                               {"type": "builtin", "name": "open_main", "page": "activity"}, 100))
        seen = set()
        for h in self.rt.db.all("SELECT text FROM history ORDER BY id DESC LIMIT 40"):
            if h["text"] not in seen and len(seen) < 6:
                seen.add(h["text"])
                items.append(_item(h["text"], "", "history", {"type": "fill", "text": h["text"]}, 50 - len(seen)))
        for w in self.rt.workflow_list()[:4]:
            items.append(_item(w["name"], f"Workflow · {w.get('description', '')}", "workflow", {"type": "workflow", "slug": w["slug"]}, 30))
        return items[:9]

    # ------------------------------------------------------------------ execute
    def execute(self, action: dict, text: str = "") -> dict:
        """Run a suggestion. Returns {task_id} for tracked work or {done, message} for instant ones."""
        rt, kind = self.rt, action.get("type")
        if text:
            rt.db.run("INSERT INTO history(ts,text,kind) VALUES(?,?,?)", (time.time(), text[:500], str(kind)))
            rt.learning.picked(text, action, text)
        if kind == "builtin":
            name = action.get("name")
            if name == "power_off":
                rt.set_power(False)
                return {"done": True, "message": "JARVIS is off"}
            if name == "power_on":
                rt.set_power(True)
                return {"done": True, "message": "JARVIS is on"}
            if name == "quit":
                rt.request_quit()
                return {"done": True, "message": "Quitting"}
            if name == "open_main":
                rt.show_ui("main", action.get("page", "command"))
                return {"done": True, "message": "", "close": True}
            raise ValueError(f"unknown builtin {name}")
        rt.power.require_active()
        if kind == "tool":
            t = rt.engine.run_tool(action["tool"], action.get("args", {}), "user", title=text or action["tool"])
            return {"task_id": t["id"]}
        if kind == "workflow":
            t = rt.run_workflow(action["slug"], origin="user", inputs=action.get("inputs"))
            return {"task_id": t["id"]}
        if kind == "ai":
            t = rt.ask_ai(action.get("text") or text, action.get("context_tool"))
            return {"task_id": t["id"]}
        raise ValueError(f"unknown action type {kind}")

    def warm(self) -> None:
        """Populate the app and project catalogues (called off the UI path, when the palette first opens)."""
        try:
            apps_tools.installed_apps(self.rt)
            project_tools.discover(self.rt)
        except Exception:  # noqa: BLE001 — warming is opportunistic
            pass
