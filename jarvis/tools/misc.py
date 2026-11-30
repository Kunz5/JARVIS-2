"""Utility tools: approval gate, notes/memory, reminders, clipboard, notifications, index, speech."""
from __future__ import annotations


import json
import time

from .. import win32
from ..permissions import Tier
from . import Ctx, Result, ToolError, tool


@tool("approval", "Workflow gate: pause until the user approves. Use between a planning step and the "
      "steps that act on it.", Tier.READ, group="control", agent=False,
      params={"message": {"type": "string", "default": "Continue?"}, "details": {"type": "array", "items": {"type": "string"}}},
      explain=lambda rt, a: {"summary": a.get("message", "Continue?"), "affected": a.get("details") or []})
def approval(ctx: Ctx, message: str = "Continue?", details: list | None = None) -> Result:
    return Result({"approved": True}, verified=True, evidence="approved by the user")


@tool("wait", "Pause a workflow for a number of seconds.", Tier.READ, group="control",
      params={"seconds": {"type": "number", "minimum": 0, "maximum": 3600}}, required=["seconds"], timeout=3700)
def wait(ctx: Ctx, seconds: float) -> Result:
    if ctx.cancel.wait(seconds):
        raise ToolError("cancelled", "cancelled")
    return Result({"waited_s": seconds})


@tool("notify", "Show a Windows notification.", Tier.REVERSIBLE, group="control",
      params={"title": {"type": "string", "maxLength": 60}, "message": {"type": "string", "maxLength": 250}},
      required=["title", "message"])
def notify(ctx: Ctx, title: str, message: str) -> Result:
    ctx.rt.notify(title, message, force=True)
    return Result({"shown": True})


@tool("note_add", "Save a note or fact to JARVIS memory.", Tier.REVERSIBLE, group="memory",
      params={"text": {"type": "string", "maxLength": 4000},
              "kind": {"type": "string", "enum": ["note", "preference", "fact"], "default": "note"}}, required=["text"])
def note_add(ctx: Ctx, text: str, kind: str = "note") -> Result:
    cur = ctx.rt.db.run("INSERT INTO memory(ts,kind,text) VALUES(?,?,?)", (time.time(), kind, text.strip()))
    ok = ctx.rt.db.one("SELECT id FROM memory WHERE id=?", (cur.lastrowid,)) is not None
    return Result({"id": cur.lastrowid}, verified=ok, evidence="row present in memory")


@tool("note_search", "Search saved notes and facts (all words must appear). Empty query lists the newest.",
      Tier.READ, group="memory",
      params={"query": {"type": "string", "default": ""}, "limit": {"type": "integer", "default": 15, "maximum": 100}})
def note_search(ctx: Ctx, query: str = "", limit: int = 15) -> Result:
    words = [w for w in query.lower().split() if w]
    sql, params = "SELECT id, ts, kind, text FROM memory", []
    if words:
        sql += " WHERE " + " AND ".join("lower(text) LIKE ?" for _ in words)
        params = [f"%{w}%" for w in words]
    rows = ctx.rt.db.all(sql + " ORDER BY ts DESC LIMIT ?", params + [limit])
    for r in rows:
        r["when"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(r.pop("ts")))
    return Result({"count": len(rows), "notes": rows}, verified=True, evidence="read from memory")


@tool("note_delete", "Delete a saved note by id.", Tier.DESTRUCTIVE, group="memory",
      params={"id": {"type": "integer"}}, required=["id"],
      explain=lambda rt, a: {"summary": f"Delete note #{a['id']}", "reversible": False,
                             "affected": [(rt.db.one('SELECT text FROM memory WHERE id=?', (a['id'],)) or {}).get('text', '(missing)')[:200]]})
def note_delete(ctx: Ctx, id: int) -> Result:  # noqa: A002
    cur = ctx.rt.db.run("DELETE FROM memory WHERE id=?", (id,))
    if cur.rowcount == 0:
        raise ToolError("no such note", "not_found")
    return Result({"deleted": id}, verified=True, evidence="row removed")


@tool("reminder_set", "Set a reminder that fires a notification. `at` is local time 'YYYY-MM-DD HH:MM', "
      "or use in_minutes.", Tier.REVERSIBLE, group="memory",
      params={"text": {"type": "string", "maxLength": 300}, "at": {"type": "string"},
              "in_minutes": {"type": "number", "minimum": 0.1, "maximum": 525600}}, required=["text"])
def reminder_set(ctx: Ctx, text: str, at: str | None = None, in_minutes: float | None = None) -> Result:
    if in_minutes:
        due = time.time() + in_minutes * 60
    elif at:
        try:
            due = time.mktime(time.strptime(at.strip().replace("T", " ")[:16], "%Y-%m-%d %H:%M"))
        except ValueError:
            raise ToolError("`at` must look like 2026-11-12 17:30", "invalid_input")
    else:
        raise ToolError("give either `at` or `in_minutes`", "invalid_input")
    if due < time.time() - 60:
        raise ToolError("that time is in the past", "invalid_input")
    cur = ctx.rt.db.run("INSERT INTO reminders(due,text) VALUES(?,?)", (due, text))
    ctx.rt.triggers.wake()
    return Result({"id": cur.lastrowid, "due": time.strftime("%Y-%m-%d %H:%M", time.localtime(due))},
                  verified=True, evidence="reminder stored and scheduler notified")


@tool("reminder_list", "List pending reminders.", Tier.READ, group="memory")
def reminder_list(ctx: Ctx) -> Result:
    rows = ctx.rt.db.all("SELECT id, due, text FROM reminders WHERE fired=0 ORDER BY due")
    for r in rows:
        r["due"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["due"]))
    return Result({"count": len(rows), "reminders": rows}, verified=True, evidence="read from store")


@tool("clipboard_get", "Read the text on the clipboard.", Tier.READ, group="control", agent=False)
def clipboard_get(ctx: Ctx) -> Result:
    try:
        return Result({"text": win32.clipboard_get()[:50000]}, verified=True, evidence="read")
    except OSError as e:
        raise ToolError(str(e), "external", retryable=True)


@tool("clipboard_set", "Put text on the clipboard.", Tier.REVERSIBLE, group="control",
      params={"text": {"type": "string", "maxLength": 200000}}, required=["text"])
def clipboard_set(ctx: Ctx, text: str) -> Result:
    try:
        win32.clipboard_set(text)
        ok = win32.clipboard_get() == text
    except OSError as e:
        raise ToolError(str(e), "external", retryable=True)
    return Result({"chars": len(text)}, verified=ok, evidence="clipboard read back and matches")


@tool("lock_screen", "Lock the workstation.", Tier.REVERSIBLE, group="control")
def lock_screen(ctx: Ctx) -> Result:
    if not win32.lock_workstation():
        raise ToolError("Windows refused to lock", "external")
    return Result({"locked": True})


@tool("index_refresh", "Rebuild the file index now (names and metadata of the configured folders).",
      Tier.READ, group="files", timeout=1800)
def index_refresh(ctx: Ctx) -> Result:
    r = ctx.rt.index.refresh(cancel=ctx.cancel, busy=ctx.rt.busy, progress=ctx.progress)
    if "skipped" in r:
        raise ToolError(r["skipped"], "unavailable", retryable=True)
    return Result(r, verified=r["complete"], evidence=f"{r['indexed']:,} items in {r['seconds']}s")


@tool("skill_save", "Save a sequence of tool steps as a named, reusable skill so the user can run it again by "
      "name from the palette or by voice. Each step is {id, tool, args, needs?}. Saved skills still ask for approval "
      "on consequential steps.", Tier.REVERSIBLE, group="execution",
      params={"name": {"type": "string", "maxLength": 60}, "description": {"type": "string", "maxLength": 200},
              "steps": {"type": "array", "maxItems": 30, "items": {"type": "object"}}},
      required=["name", "description", "steps"])
def skill_save(ctx: Ctx, name: str, description: str, steps: list) -> Result:
    from .. import workflows
    from . import REGISTRY
    try:
        path = workflows.save_json(name, description, steps, None, None, set(REGISTRY))
    except workflows.WorkflowError as e:
        raise ToolError(f"that skill is not valid: {e}", "invalid_input")
    ctx.rt._wf_cache = None
    ok = any(w["name"] == name for w in ctx.rt.workflow_list())
    return Result({"saved": name, "file": str(path), "run_with": f'type or say "{name.lower()}"'}, verified=ok,
                  evidence="skill appears in the workflow list" if ok else "skill file written but not loaded")


def _timed_tier(rt, args: dict) -> Tier:
    from . import REGISTRY
    t = REGISTRY.get(str(args.get("tool", "")))
    if t is None:
        return Tier.CONSEQUENTIAL
    try:
        return max(Tier.REVERSIBLE, t.effective_tier(rt, args.get("args") or {}))
    except Exception:  # noqa: BLE001
        return Tier.CONSEQUENTIAL


@tool("schedule_action", "Run one tool call later at a set time, e.g. send an email at 9:57. `at` is local "
      "'YYYY-MM-DD HH:MM' or use in_minutes. The user approves now, when scheduling; it then runs on its own.",
      Tier.CONSEQUENTIAL, group="memory", tier_fn=_timed_tier,
      params={"tool": {"type": "string"}, "args": {"type": "object"}, "description": {"type": "string", "maxLength": 200},
              "at": {"type": "string"}, "in_minutes": {"type": "number", "minimum": 0.1, "maximum": 525600}},
      required=["tool", "args", "description"],
      explain=lambda rt, a: {"summary": f"At {a.get('at') or str(a.get('in_minutes')) + ' min from now'}: {a.get('description')}",
                             "affected": [f"{a['tool']} {json.dumps(a.get('args'))[:600]}"],
                             "risk": "This will run later without asking again (deleting still asks).", "reversible": False})
def schedule_action(ctx: Ctx, tool: str, args: dict, description: str, at: str | None = None,
                    in_minutes: float | None = None) -> Result:
    from . import REGISTRY, validate
    t = REGISTRY.get(tool)
    if t is None or not t.agent or tool == "schedule_action":
        raise ToolError(f"cannot schedule '{tool}'", "invalid_input")
    validate(t, args)                                    # catch mistakes now, not at 9:57
    if in_minutes:
        due = time.time() + in_minutes * 60
    elif at:
        try:
            due = time.mktime(time.strptime(at.strip().replace("T", " ")[:16], "%Y-%m-%d %H:%M"))
        except ValueError:
            raise ToolError("`at` must look like 2026-11-12 17:30", "invalid_input")
    else:
        raise ToolError("give either `at` or `in_minutes`", "invalid_input")
    if due < time.time() - 60:
        raise ToolError("that time is in the past", "invalid_input")
    cur = ctx.rt.db.run("INSERT INTO reminders(due,text,action) VALUES(?,?,?)",
                        (due, description, json.dumps({"tool": tool, "args": args})))
    ctx.rt.triggers.wake()
    return Result({"id": cur.lastrowid, "runs_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(due))},
                  verified=True, evidence="scheduled")


@tool("camera_snapshot", "Take a photo with the laptop's camera and save it (Pictures/JARVIS by default).",
      Tier.REVERSIBLE, group="control", private=True, timeout=30,
      params={"folder": {"type": "string"}})
def camera_snapshot(ctx: Ctx, folder: str | None = None) -> Result:
    import os
    from .. import win32
    from ..permissions import PermissionDenied, check_path
    try:
        import cv2
    except ImportError:
        raise ToolError("camera support is not installed", "unavailable")
    try:
        dest = check_path(ctx.rt.settings, folder or os.path.join(win32.known_folder("pictures"), "JARVIS"), True, ctx.origin)
    except PermissionDenied as e:
        raise ToolError(str(e), "permission")
    cam = cv2.VideoCapture(0, cv2.CAP_DSHOW)
    try:
        if not cam.isOpened():
            raise ToolError("no camera available, or Windows privacy settings block camera access for desktop apps",
                            "unavailable")
        frame, ok = None, False
        for _ in range(12):                              # the first frames are dark while the sensor adjusts
            ok, frame = cam.read()
            ctx.check_cancel()
    finally:
        cam.release()
    if not ok or frame is None or frame.mean() < 2:
        raise ToolError("the camera returned no picture (is it covered or used by another app?)", "external")
    os.makedirs(dest, exist_ok=True)
    path = os.path.join(dest, time.strftime("snapshot-%Y%m%d-%H%M%S.jpg"))
    cv2.imwrite(path, frame)
    ok = os.path.isfile(path) and os.path.getsize(path) > 1000
    return Result({"saved_to": path, "size": f"{frame.shape[1]}x{frame.shape[0]}"}, verified=ok,
                  evidence="photo file written" if ok else "photo file missing")
