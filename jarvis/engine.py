"""Execution engine: durable tasks, steps, approvals, retries, cancellation, recovery, audit.

Task states : created → planned → executing → completed | failed | cancelled
              with detours through awaiting_approval and paused.
Step states : pending | awaiting_approval | executing | completed | failed | skipped |
              interrupted | cancelled

Invariants
  * Every state change is written to SQLite before anything else happens.
  * A task is run by at most one worker at a time.
  * Nothing resumes on its own after a restart or a power-off; resuming is always a user action.
  * A consequential step that was interrupted mid-flight needs fresh approval before re-running,
    because it may already have partially happened.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from . import permissions, workflows
from .db import j, unj
from .permissions import ALLOW, ASK, DENY, TIER_NAMES, Tier
from .power import Suspended
from .tools import REGISTRY, Ctx, Result, ToolError, validate

log = logging.getLogger("jarvis.engine")

TERMINAL = ("completed", "failed", "cancelled")
SETTLED = TERMINAL + ("awaiting_approval", "paused")
MAX_OUTPUT_CHARS = 60_000


def _id() -> str:
    return uuid.uuid4().hex[:12]


def _hash(tool: str, args: dict) -> str:
    return hashlib.sha256((tool + "\0" + json.dumps(args, sort_keys=True, default=str)).encode()).hexdigest()


def _clip(output: Any) -> Any:
    text = j(output)
    if len(text) <= MAX_OUTPUT_CHARS:
        return output
    return {"truncated": True, "preview": text[:MAX_OUTPUT_CHARS]}


class Engine:
    def __init__(self, rt: Any):
        self.rt = rt
        self.db = rt.db
        workers = int(rt.settings.get("resources.max_parallel_tasks", 3)) + 1
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="task")
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._active: set[str] = set()
        self._rerun: set[str] = set()
        self._cancels: dict[str, threading.Event] = {}
        self._reasons: dict[str, str] = {}

    # ------------------------------------------------------------------ queries
    def get(self, task_id: str, steps: bool = True) -> dict | None:
        t = self.db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        if not t:
            return None
        t["inputs"], t["result"] = unj(t["inputs"], {}), unj(t["result"])
        if steps:
            rows = self.db.all("SELECT * FROM steps WHERE task_id=? ORDER BY idx", (task_id,))
            for s in rows:
                s["args"], s["output"] = unj(s["args"]), unj(s["output"])
                s["title"] = unj(s.pop("spec"), {}).get("title", "")
                s["tier_name"] = TIER_NAMES[s["tier"]] if s["tier"] is not None else None
            t["steps"] = rows
            t["approvals"] = self.db.all(
                "SELECT id,step_idx,tool,tier,summary,details,state,created_at FROM approvals "
                "WHERE task_id=? AND state='pending'", (task_id,))
            for a in t["approvals"]:
                a["details"] = unj(a["details"], {})
        return t

    def list(self, limit: int = 50, states: list[str] | None = None) -> list[dict]:
        sql = ("SELECT id,title,kind,origin,state,workflow,error,note,created_at,updated_at,"
               "started_at,finished_at FROM tasks")
        params: list[Any] = []
        if states:
            sql += f" WHERE state IN ({','.join('?' * len(states))})"
            params += states
        return self.db.all(sql + " ORDER BY created_at DESC LIMIT ?", params + [min(limit, 500)])

    def counts(self) -> dict:
        rows = self.db.all("SELECT state, COUNT(*) n FROM tasks WHERE state NOT IN "
                           "('completed','failed','cancelled') GROUP BY state")
        out = {r["state"]: r["n"] for r in rows}
        out["pending_approvals"] = self.db.one("SELECT COUNT(*) n FROM approvals WHERE state='pending'")["n"]
        with self._lock:
            out["running_now"] = len(self._active)
        return out

    def approvals(self) -> list[dict]:
        self.expire_approvals()
        rows = self.db.all("SELECT a.*, t.title task_title, t.origin FROM approvals a JOIN tasks t "
                           "ON t.id=a.task_id WHERE a.state='pending' ORDER BY a.created_at")
        for a in rows:
            a["details"] = unj(a["details"], {})
            a["tier_name"] = TIER_NAMES[a["tier"]] if a["tier"] is not None else "approval"
        return rows

    # ------------------------------------------------------------------ submit
    def submit(self, title: str, steps: list[dict], origin: str, kind: str = "tool",
               workflow: str | None = None, trusted: bool = False, inputs: dict | None = None,
               trigger: dict | None = None, idem_key: str | None = None) -> dict:
        self.rt.power.require_active()
        if origin not in permissions.ORIGINS:
            raise ValueError(f"unknown origin {origin}")
        ordered = workflows.normalize_steps(steps, set(REGISTRY))
        if idem_key:
            existing = self.db.one("SELECT id FROM tasks WHERE idem_key=?", (idem_key,))
            if existing:
                return self.get(existing["id"])  # duplicate request: same task, no second run
        task_id, now = _id(), time.time()
        c = self.db.conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            c.execute("INSERT INTO tasks(id,title,kind,origin,state,workflow,trusted,inputs,idem_key,"
                      "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (task_id, title[:200], kind, origin, "planned", workflow, int(trusted),
                       j({"inputs": inputs or {}, "trigger": trigger or {}}), idem_key, now, now))
            c.executemany("INSERT INTO steps(task_id,idx,step_id,tool,spec,state) VALUES(?,?,?,?,?,?)",
                          [(task_id, i, s["id"], s["tool"], j(s), "pending") for i, s in enumerate(ordered)])
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            if idem_key:  # lost a race with an identical request
                existing = self.db.one("SELECT id FROM tasks WHERE idem_key=?", (idem_key,))
                if existing:
                    return self.get(existing["id"])
            raise
        self._emit(task_id)
        self._enqueue(task_id)
        return self.get(task_id)

    def run_tool(self, tool: str, args: dict, origin: str, title: str | None = None,
                 idem_key: str | None = None) -> dict:
        if tool not in REGISTRY:
            raise ToolError(f"unknown tool '{tool}'", "not_found")
        return self.submit(title or tool, [{"id": "s1", "tool": tool, "args": args}], origin,
                           idem_key=idem_key)

    def run_callable(self, title: str, origin: str, fn: Callable[[str, threading.Event], dict],
                     kind: str = "ai") -> dict:
        """Run an open-ended job (e.g. the AI tool loop) as a tracked, cancellable task."""
        self.rt.power.require_active()
        task_id, now = _id(), time.time()
        self.db.run("INSERT INTO tasks(id,title,kind,origin,state,inputs,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?)", (task_id, title[:200], kind, origin, "created", "{}", now, now))
        self._emit(task_id)
        cancel = threading.Event()
        with self._lock:
            self._active.add(task_id)
            self._cancels[task_id] = cancel

        def job() -> None:
            self._set_task(task_id, "executing", started_at=time.time())
            try:
                result = fn(task_id, cancel)
                if cancel.is_set():
                    self._finish(task_id, "cancelled", note=self._reason_note(task_id))
                else:
                    self._finish(task_id, "completed", result=result)
            except ToolError as e:
                state = "cancelled" if e.kind == "cancelled" else "failed"
                self._finish(task_id, state, error=str(e),
                             note=self._reason_note(task_id) if state == "cancelled" else None)
            except Suspended:
                self._finish(task_id, "cancelled", note="JARVIS was switched off")
            except Exception as e:  # noqa: BLE001 — task boundary: record, never crash the worker
                log.exception("task %s crashed", task_id)
                self._finish(task_id, "failed", error=f"internal error: {e}")
            finally:
                with self._lock:
                    self._active.discard(task_id)
                    self._cancels.pop(task_id, None)
                    self._reasons.pop(task_id, None)
                    self._cond.notify_all()

        self._pool.submit(job)
        return self.get(task_id)

    # ------------------------------------------------------------------ control
    def cancel(self, task_id: str, reason: str = "cancel") -> dict | None:
        t = self.get(task_id, steps=False)
        if not t or t["state"] in TERMINAL:
            return t
        with self._lock:
            ev = self._cancels.get(task_id)
            if ev is not None:
                self._reasons[task_id] = reason
                ev.set()
                self._cond.notify_all()
                return self.get(task_id)
        # Not running: settle it directly.
        if reason == "cancel":
            self.db.run("UPDATE approvals SET state='cancelled', decided_at=? WHERE task_id=? AND state='pending'",
                        (time.time(), task_id))
            self.db.run("UPDATE steps SET state='cancelled' WHERE task_id=? AND state IN "
                        "('pending','awaiting_approval','interrupted')", (task_id,))
            self._finish(task_id, "cancelled", note="cancelled by user")
        elif t["state"] == "planned":
            self._set_task(task_id, "paused", note="paused" if reason == "pause" else "JARVIS was switched off")
        return self.get(task_id)

    def pause(self, task_id: str) -> dict | None:
        return self.cancel(task_id, "pause")

    def resume(self, task_id: str) -> dict:
        self.rt.power.require_active()
        t = self.get(task_id, steps=False)
        if not t:
            raise ToolError("no such task", "not_found")
        if t["state"] != "paused":
            raise ToolError(f"task is {t['state']}, not paused", "invalid_input")
        if t["kind"] == "ai":
            raise ToolError("AI conversations cannot be resumed; run the request again", "invalid_input")
        self._set_task(task_id, "planned", note="resumed by user")
        self._enqueue(task_id)
        return self.get(task_id)

    def suspend_all(self, wait_s: float = 4.0) -> None:
        """Master switch OFF: stop everything now, keep all state, resume nothing automatically."""
        with self._lock:
            for tid, ev in self._cancels.items():
                self._reasons[tid] = "suspend"
                ev.set()
            self._cond.notify_all()
        deadline = time.time() + wait_s
        with self._cond:
            while self._active and time.time() < deadline:
                self._cond.wait(0.2)
        for row in self.db.all("SELECT id FROM tasks WHERE state IN ('planned','created')"):
            self._set_task(row["id"], "paused", note="JARVIS was switched off")

    def recover(self) -> int:
        """Run once at startup. A crash or restart is never permission to continue."""
        n = 0
        for t in self.db.all("SELECT id,kind FROM tasks WHERE state IN ('executing','planned','created')"):
            n += 1
            self.db.run("UPDATE steps SET state='interrupted', approved_hash=NULL WHERE task_id=? AND state='executing'",
                        (t["id"],))
            if t["kind"] == "ai":
                self._finish(t["id"], "failed", error="interrupted by a restart")
            else:
                self._set_task(t["id"], "paused", note="interrupted by a restart — resume manually")
        for t in self.db.all("SELECT id FROM tasks WHERE state='awaiting_approval' AND kind='ai'"):
            self.db.run("UPDATE approvals SET state='cancelled' WHERE task_id=? AND state='pending'", (t["id"],))
            self._finish(t["id"], "failed", error="interrupted by a restart")
        return n

    def wait(self, task_id: str, timeout: float = 20.0, terminal: bool = False) -> dict | None:
        """Block until the task settles (finished, paused, or needing approval). With
        terminal=True, keep waiting through an approval prompt until the task actually ends."""
        stop = TERMINAL + ("paused",) if terminal else SETTLED
        deadline = time.time() + timeout
        with self._cond:
            while True:
                t = self.db.one("SELECT state FROM tasks WHERE id=?", (task_id,))
                if not t or t["state"] in stop:
                    break
                left = deadline - time.time()
                if left <= 0:
                    break
                self._cond.wait(min(left, 1.0))
        return self.get(task_id)

    def shutdown(self) -> None:
        self.suspend_all(wait_s=3.0)
        self._pool.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------------ approvals
    def decide(self, approval_id: str, approve: bool) -> dict:
        if approve:
            self.rt.power.require_active()
        a = self.db.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
        if not a:
            raise ToolError("no such approval", "not_found")
        if a["state"] != "pending":
            raise ToolError(f"approval already {a['state']}", "invalid_input")
        now = time.time()
        # Compare-and-set so two clicks (or two clients) cannot both win.
        cur = self.db.run("UPDATE approvals SET state=?, decided_at=? WHERE id=? AND state='pending'",
                          ("approved" if approve else "denied", now, approval_id))
        if cur.rowcount != 1:
            raise ToolError("approval was already decided", "invalid_input")
        task = self.get(a["task_id"], steps=False)
        self._audit(task["origin"] if task else "?", a["task_id"], a["tool"], a["tier"], None,
                    "approved" if approve else "denied", a["summary"])
        self.rt.bus.publish("approval", {"id": approval_id, "state": "approved" if approve else "denied",
                                         "task_id": a["task_id"]})
        with self._cond:
            self._cond.notify_all()
        if task and task["kind"] != "ai" and task["state"] == "awaiting_approval":
            if approve:
                self.db.run("UPDATE steps SET approved_hash=?, state='pending' WHERE task_id=? AND idx=?",
                            (a["args_hash"], a["task_id"], a["step_idx"]))
                self._set_task(a["task_id"], "planned")
                self._enqueue(a["task_id"])
            else:
                self.db.run("UPDATE steps SET state='cancelled', error='denied by user' WHERE task_id=? "
                            "AND state IN ('pending','awaiting_approval','interrupted')", (a["task_id"],))
                self._finish(a["task_id"], "cancelled", note="approval denied")
        return self.get(a["task_id"])

    def expire_approvals(self) -> None:
        minutes = float(self.rt.settings.get("permissions.approval_timeout_minutes", 30))
        cutoff = time.time() - minutes * 60
        for a in self.db.all("SELECT id,task_id FROM approvals WHERE state='pending' AND created_at<?", (cutoff,)):
            cur = self.db.run("UPDATE approvals SET state='expired', decided_at=? WHERE id=? AND state='pending'",
                              (time.time(), a["id"]))
            if cur.rowcount != 1:
                continue
            t = self.get(a["task_id"], steps=False)
            if t and t["kind"] != "ai" and t["state"] == "awaiting_approval":
                self.db.run("UPDATE steps SET state='cancelled', error='approval expired' WHERE task_id=? "
                            "AND state IN ('pending','awaiting_approval')", (a["task_id"],))
                self._finish(a["task_id"], "cancelled", note="approval request expired")
            with self._cond:
                self._cond.notify_all()

    def _request_approval(self, task_id: str, idx: int, tool_name: str, tier: Tier | None, args: dict,
                          args_hash: str, interrupted: bool = False) -> str:
        t = REGISTRY[tool_name]
        details: dict = {}
        if t.explain:
            try:
                details = t.explain(self.rt, args) or {}
            except Exception:  # explanation is best-effort; the raw args are always shown
                log.exception("explain failed for %s", tool_name)
        details.setdefault("summary", f"{tool_name}")
        if t.private and tier is not None and tier == Tier.READ:
            details["summary"] = f"Let an outside agent use {tool_name} on your personal data"
            details.setdefault("risk", "The agent (for example Claude) will see what this returns: your mail, calendar "
                                       "or documents.")
            details["reversible"] = True
        details["args"] = _clip(args)
        details["reversible"] = details.get("reversible", tier is not None and tier <= Tier.REVERSIBLE)
        if interrupted:
            details["warning"] = ("This step was interrupted last time and may have partially run. "
                                  "Check before running it again.")
        aid = _id()
        self.db.run("INSERT INTO approvals(id,task_id,step_idx,tool,tier,summary,details,args_hash,state,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (aid, task_id, idx, tool_name, int(tier) if tier is not None else None,
                     str(details["summary"])[:300], j(details), args_hash, "pending", time.time()))
        self.db.run("UPDATE steps SET state='awaiting_approval', tier=?, args=? WHERE task_id=? AND idx=?",
                    (int(tier) if tier is not None else None, j(_clip(args)), task_id, idx))
        self._set_task(task_id, "awaiting_approval")
        self.rt.bus.publish("approval", {"id": aid, "state": "pending", "task_id": task_id,
                                         "summary": details["summary"]})
        self.rt.notify("JARVIS needs your approval", str(details["summary"])[:200])
        return aid

    # ------------------------------------------------------------------ runner
    def _enqueue(self, task_id: str) -> None:
        with self._lock:
            if task_id in self._active:
                self._rerun.add(task_id)
                return
            self._active.add(task_id)
        self._pool.submit(self._run_guarded, task_id)

    def _run_guarded(self, task_id: str) -> None:
        try:
            self._run(task_id)
        except Exception as e:  # noqa: BLE001 — never lose a task to an engine bug
            log.exception("engine failure on task %s", task_id)
            self._finish(task_id, "failed", error=f"engine error: {e}")
        finally:
            with self._lock:
                self._active.discard(task_id)
                self._cancels.pop(task_id, None)
                self._reasons.pop(task_id, None)
                again = task_id in self._rerun
                self._rerun.discard(task_id)
                self._cond.notify_all()
            if again:
                self._enqueue(task_id)

    def _run(self, task_id: str) -> None:
        task = self.db.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        if not task or task["state"] not in ("planned",):
            return
        if not self.rt.power.active:
            self._set_task(task_id, "paused", note="JARVIS was switched off")
            return
        cancel = threading.Event()
        with self._lock:
            self._cancels[task_id] = cancel
        self._set_task(task_id, "executing", started_at=task["started_at"] or time.time())
        meta = unj(task["inputs"], {})
        scope = workflows.base_scope(meta.get("inputs", {}), meta.get("trigger"))
        origin, trusted = task["origin"], bool(task["trusted"])
        steps = self.db.all("SELECT * FROM steps WHERE task_id=? ORDER BY idx", (task_id,))
        states = {s["step_id"]: s["state"] for s in steps}
        for s in steps:
            scope["steps"][s["step_id"]] = {"output": unj(s["output"], {}), "state": s["state"]}
        failed_stop: str | None = None

        for s in steps:
            if s["state"] in ("completed", "skipped", "failed", "cancelled"):
                continue
            if cancel.is_set():
                break
            spec, idx, sid = unj(s["spec"], {}), s["idx"], s["step_id"]
            tool = REGISTRY.get(s["tool"])
            if tool is None:
                self._step_fail(task_id, idx, origin, s["tool"], None, None, "tool is no longer registered", "not_found")
                states[sid], failed_stop = "failed", "tool is no longer registered"
                break
            blocked = [n for n in spec.get("needs", []) if states.get(n) != "completed"]
            if blocked:
                self._step_set(task_id, idx, state="skipped", error=f"needs '{blocked[0]}' which did not complete")
                states[sid] = scope["steps"][sid]["state"] = "skipped"
                continue
            try:
                if not workflows.condition(spec.get("when", ""), scope):
                    self._step_set(task_id, idx, state="skipped", error="condition was false")
                    states[sid] = scope["steps"][sid]["state"] = "skipped"
                    continue
                args = validate(tool, workflows.resolve(spec.get("args", {}), scope))
                tier = tool.effective_tier(self.rt, args)
            except (workflows.WorkflowError, ToolError, permissions.PermissionDenied) as e:
                self._step_fail(task_id, idx, origin, tool.name, None, None, str(e), "invalid_input")
                states[sid] = "failed"
                if spec.get("on_failure") == "continue":
                    continue
                failed_stop = str(e)
                break

            interrupted = s["state"] == "interrupted"
            gate = tool.name == "approval"
            decision = ASK if gate else permissions.decide(self.rt.settings, tool.name, tier, origin, trusted, tool.private)
            if interrupted and tier >= Tier.CONSEQUENTIAL and decision == ALLOW:
                decision = ASK
            args_hash = _hash(tool.name, args)
            if decision == DENY:
                self._step_fail(task_id, idx, origin, tool.name, tier, args, "blocked by permission policy", "permission")
                states[sid] = "failed"
                if spec.get("on_failure") == "continue":
                    continue
                failed_stop = "blocked by permission policy"
                break
            if decision == ASK and s["approved_hash"] != args_hash:
                self._request_approval(task_id, idx, tool.name, None if gate else tier, args, args_hash, interrupted)
                return  # worker is released; an approval decision re-enqueues the task

            ok, output = self._execute_step(task_id, idx, tool, args, tier, origin, trusted, cancel,
                                            spec.get("retry", {}), spec.get("timeout"))
            if cancel.is_set() and not ok:
                break
            states[sid] = "completed" if ok else "failed"
            scope["steps"][sid] = {"output": output if ok else {}, "state": states[sid]}
            if not ok and spec.get("on_failure") != "continue":
                failed_stop = (output or {}).get("error", "step failed")
                break

        if cancel.is_set():
            reason = self._reasons.get(task_id, "cancel")
            if reason == "cancel":
                self.db.run("UPDATE steps SET state='cancelled' WHERE task_id=? AND state IN "
                            "('pending','interrupted','awaiting_approval')", (task_id,))
                self._finish(task_id, "cancelled", note="cancelled by user")
            else:
                self._set_task(task_id, "paused",
                               note="paused by user" if reason == "pause" else "JARVIS was switched off")
            return
        if failed_stop is not None:
            self._finish(task_id, "failed", error=failed_stop, result=self._summary(task_id))
        else:
            self._finish(task_id, "completed", result=self._summary(task_id))

    def _execute_step(self, task_id: str, idx: int, tool: Any, args: dict, tier: Tier, origin: str,
                      trusted: bool, cancel: threading.Event, retry: dict, timeout: float | None
                      ) -> tuple[bool, dict]:
        max_retries, delay = int(retry.get("max", 0)), float(retry.get("delay", 2))
        attempt = 0
        while True:
            attempt += 1
            self._step_set(task_id, idx, state="executing", tier=int(tier), args=j(_clip(args)),
                           attempts=attempt, started_at=time.time(), error=None, error_kind=None)
            self._emit(task_id)
            ctx = Ctx(rt=self.rt, task_id=task_id, origin=origin, cancel=cancel, trusted=trusted,
                      progress=lambda m: self.rt.bus.publish("progress", {"task_id": task_id, "message": str(m)[:500]}))
            try:
                res = self._call(tool, ctx, args, timeout or tool.timeout)
                out = _clip(res.output)
                self._step_set(task_id, idx, state="completed", output=j(out), finished_at=time.time(),
                               verified=None if res.verified is None else int(res.verified),
                               evidence=res.evidence[:500])
                self._audit(origin, task_id, tool.name, tier, args,
                            "ok" if res.verified is not False else "ok-unverified", res.evidence[:300])
                self._emit(task_id)
                return True, res.output
            except ToolError as e:
                kind, msg, retryable = e.kind, str(e), e.retryable
            except permissions.PermissionDenied as e:
                kind, msg, retryable = "permission", str(e), False
            except Suspended as e:
                kind, msg, retryable = "cancelled", str(e), False
            except Exception as e:  # noqa: BLE001 — tool bug: classify, record, continue safely
                log.exception("tool %s raised", tool.name)
                kind, msg, retryable = "internal", f"{type(e).__name__}: {e}", False
            if cancel.is_set() or kind == "cancelled":
                state = "cancelled" if self._reasons.get(task_id, "cancel") == "cancel" else "interrupted"
                self._step_set(task_id, idx, state=state, error=msg, error_kind="cancelled",
                               finished_at=time.time(), approved_hash=None)
                self._audit(origin, task_id, tool.name, tier, args, state, msg)
                return False, {"error": msg}
            if retryable and attempt <= max_retries:
                self.rt.bus.publish("progress", {"task_id": task_id,
                                                 "message": f"{tool.name} failed ({msg}); retry {attempt}/{max_retries}"})
                if not cancel.wait(delay):
                    continue
                state = "cancelled" if self._reasons.get(task_id, "cancel") == "cancel" else "interrupted"
                self._step_set(task_id, idx, state=state, error=msg, error_kind="cancelled",
                               finished_at=time.time(), approved_hash=None)
                return False, {"error": msg}
            self._step_fail(task_id, idx, origin, tool.name, tier, args, msg, kind)
            return False, {"error": msg, "error_kind": kind}

    def _call(self, tool: Any, ctx: Ctx, args: dict, timeout: float) -> Result:
        """Run the tool function with a hard deadline. The function runs in its own thread so a
        hung tool can be abandoned; well-behaved tools stop when ctx.cancel is set."""
        box: dict[str, Any] = {}
        done = threading.Event()
        step_cancel = threading.Event()
        inner = Ctx(rt=ctx.rt, task_id=ctx.task_id, origin=ctx.origin, cancel=step_cancel,
                    progress=ctx.progress, trusted=ctx.trusted)

        def runner() -> None:
            try:
                r = tool.fn(inner, **args)
                box["r"] = r if isinstance(r, Result) else Result(output=r if isinstance(r, dict) else {"value": r})
            except BaseException as e:  # noqa: BLE001 — re-raised in the caller thread
                box["e"] = e
            finally:
                done.set()
                self.db.close_thread()

        threading.Thread(target=runner, name=f"tool-{tool.name}", daemon=True).start()
        deadline = time.time() + timeout
        while not done.wait(0.2):
            if ctx.cancel.is_set():
                step_cancel.set()
                done.wait(5.0)
                raise ToolError("cancelled", "cancelled")
            if time.time() > deadline:
                step_cancel.set()
                done.wait(3.0)
                raise ToolError(f"timed out after {int(timeout)}s", "timeout", retryable=True)
        if "e" in box:
            raise box["e"]
        return box["r"]

    # ------------------------------------------------------------------ inline (AI) steps
    def inline_step(self, task_id: str, tool_name: str, args: Any, origin: str,
                    cancel: threading.Event) -> dict:
        """Execute one dynamically-chosen step inside a run_callable task. Blocks while waiting
        for approval. Always returns a dict the caller can hand back to a model."""
        tool = REGISTRY.get(tool_name)
        if tool is None or not tool.agent:
            return {"ok": False, "error": f"unknown tool '{tool_name}'"}
        idx = (self.db.one("SELECT COALESCE(MAX(idx),-1)+1 n FROM steps WHERE task_id=?", (task_id,)) or {"n": 0})["n"]
        spec = {"id": f"s{idx + 1}", "tool": tool_name, "title": ""}
        self.db.run("INSERT INTO steps(task_id,idx,step_id,tool,spec,args,state) VALUES(?,?,?,?,?,?,?)",
                    (task_id, idx, spec["id"], tool_name, j(spec), j(_clip(args)), "pending"))
        try:
            args = validate(tool, args)
            tier = tool.effective_tier(self.rt, args)
        except (ToolError, permissions.PermissionDenied) as e:
            self._step_fail(task_id, idx, origin, tool_name, None, None, str(e), "invalid_input")
            return {"ok": False, "error": str(e)}
        decision = permissions.decide(self.rt.settings, tool_name, tier, origin, False, tool.private)
        if decision == DENY:
            self._step_fail(task_id, idx, origin, tool_name, tier, args, "blocked by permission policy", "permission")
            return {"ok": False, "error": "This action is blocked by the user's permission policy."}
        if decision == ASK:
            aid = self._request_approval(task_id, idx, tool_name, tier, args, _hash(tool_name, args))
            limit = time.time() + float(self.rt.settings.get("permissions.approval_timeout_minutes", 30)) * 60
            state = "pending"
            with self._cond:
                while state == "pending" and not cancel.is_set() and time.time() < limit:
                    self._cond.wait(1.0)
                    state = self.db.one("SELECT state FROM approvals WHERE id=?", (aid,))["state"]
            if state != "approved":
                if state == "pending":
                    self.db.run("UPDATE approvals SET state='cancelled', decided_at=? WHERE id=? AND state='pending'",
                                (time.time(), aid))
                self._step_set(task_id, idx, state="cancelled", error="not approved")
                if not cancel.is_set():
                    self._set_task(task_id, "executing")
                return {"ok": False, "error": "The user did not approve this action. Do not retry it."}
            self._set_task(task_id, "executing")
        ok, output = self._execute_step(task_id, idx, tool, args, tier, origin, False, cancel, {}, None)
        if ok:
            row = self.db.one("SELECT verified, evidence FROM steps WHERE task_id=? AND idx=?", (task_id, idx))
            return {"ok": True, "output": _clip(output),
                    "verified": None if row["verified"] is None else bool(row["verified"]),
                    "evidence": row["evidence"]}
        return {"ok": False, **output}

    # ------------------------------------------------------------------ persistence helpers
    def _summary(self, task_id: str) -> dict:
        rows = self.db.all("SELECT step_id,tool,state,output,error,verified,evidence FROM steps "
                           "WHERE task_id=? ORDER BY idx", (task_id,))
        done = [r for r in rows if r["state"] == "completed"]
        return {
            "steps": [{"id": r["step_id"], "tool": r["tool"], "state": r["state"], "error": r["error"],
                       "verified": None if r["verified"] is None else bool(r["verified"]),
                       "evidence": r["evidence"]} for r in rows],
            "output": unj(done[-1]["output"]) if done else None,
            "verified": (all(r["verified"] != 0 for r in done) and any(r["verified"] == 1 for r in done)) if done else False,
            "warnings": [f"{r['step_id']}: {r['error']}" for r in rows if r["state"] == "failed"],
        }

    def _step_set(self, task_id: str, idx: int, **cols: Any) -> None:
        sets = ",".join(f"{k}=?" for k in cols)
        self.db.run(f"UPDATE steps SET {sets} WHERE task_id=? AND idx=?", list(cols.values()) + [task_id, idx])

    def _step_fail(self, task_id: str, idx: int, origin: str, tool: str, tier: Tier | None,
                   args: dict | None, msg: str, kind: str) -> None:
        self._step_set(task_id, idx, state="failed", error=msg[:2000], error_kind=kind, finished_at=time.time())
        self._audit(origin, task_id, tool, tier, args, f"failed:{kind}", msg[:300])
        self._emit(task_id)

    def _set_task(self, task_id: str, state: str, **cols: Any) -> None:
        cols.update(state=state, updated_at=time.time())
        sets = ",".join(f"{k}=?" for k in cols)
        self.db.run(f"UPDATE tasks SET {sets} WHERE id=?", list(cols.values()) + [task_id])
        self._emit(task_id)
        with self._cond:
            self._cond.notify_all()

    def _finish(self, task_id: str, state: str, result: Any = None, error: str | None = None,
                note: str | None = None) -> None:
        cols: dict[str, Any] = {"finished_at": time.time()}
        if result is not None:
            cols["result"] = j(_clip(result))
        if error is not None:
            cols["error"] = error[:2000]
        if note:
            cols["note"] = note
        self._set_task(task_id, state, **cols)
        t = self.db.one("SELECT title, origin, started_at, finished_at FROM tasks WHERE id=?", (task_id,))
        if not t:
            return
        took = (t["finished_at"] or 0) - (t["started_at"] or t["finished_at"] or 0)
        if state == "failed":
            self.rt.notify("Task failed", f"{t['title']}: {error or 'see activity'}"[:200])
        elif state == "completed" and (took > 20 or t["origin"] in ("schedule", "agent")):
            self.rt.notify("Task completed", t["title"][:200], quiet=True)

    def _reason_note(self, task_id: str) -> str:
        return {"suspend": "JARVIS was switched off", "pause": "paused by user"}.get(
            self._reasons.get(task_id, ""), "cancelled by user")

    def _audit(self, origin: str, task_id: str, tool: str, tier: Any, args: Any, outcome: str, detail: str) -> None:
        text = j(args) if args is not None else None
        self.db.run("INSERT INTO audit(ts,origin,task_id,tool,tier,args,outcome,detail) VALUES(?,?,?,?,?,?,?,?)",
                    (time.time(), origin, task_id, tool, int(tier) if tier is not None else None,
                     text[:4000] if text else None, outcome, detail))

    def _emit(self, task_id: str) -> None:
        t = self.db.one("SELECT id,title,kind,origin,state,error,note,workflow,created_at,updated_at,"
                        "started_at,finished_at FROM tasks WHERE id=?", (task_id,))
        if t:
            self.rt.bus.publish("task", t)
