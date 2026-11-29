"""Execution engine: lifecycle, approvals, retries, timeouts, cancellation, power, recovery."""
import time

import pytest

from conftest import run, until
from jarvis import power, workflows
from jarvis.engine import Engine
from jarvis.power import Suspended
from jarvis.tools import ToolError


def test_read_tool_completes_and_is_verified(rt):
    t = run(rt, "note_add", text="hello")
    assert t["state"] == "completed"
    assert t["steps"][0]["verified"] == 1 and t["result"]["verified"] is True
    assert rt.db.one("SELECT COUNT(*) n FROM memory")["n"] == 1


def test_consequential_waits_for_approval_then_runs_once(rt, counters):
    t = run(rt, "t_conseq", tag="a")
    assert t["state"] == "awaiting_approval" and counters["conseq"]["n"] == 0
    a = rt.engine.approvals()[0]
    assert a["tier_name"] == "consequential"
    rt.engine.decide(a["id"], True)
    t = rt.engine.wait(t["id"], 10)
    assert t["state"] == "completed" and counters["conseq"]["n"] == 1
    with pytest.raises(ToolError):
        rt.engine.decide(a["id"], True)          # a second click cannot run it again
    assert counters["conseq"]["n"] == 1


def test_denied_approval_cancels_without_side_effect(rt, counters):
    t = run(rt, "t_conseq", origin="agent")
    rt.engine.decide(rt.engine.approvals()[0]["id"], False)
    t = rt.engine.wait(t["id"], 5)
    assert t["state"] == "cancelled" and counters["conseq"]["n"] == 0


def test_idempotency_key_deduplicates(rt):
    a = rt.engine.run_tool("note_add", {"text": "once"}, "agent", idem_key="k1")
    b = rt.engine.run_tool("note_add", {"text": "once"}, "agent", idem_key="k1")
    assert a["id"] == b["id"]
    rt.engine.wait(a["id"], 5)
    assert rt.db.one("SELECT COUNT(*) n FROM memory")["n"] == 1


def test_invalid_arguments_fail_cleanly(rt):
    t = run(rt, "note_add", bogus=1)
    assert t["state"] == "failed" and "unknown argument" in t["error"]
    assert t["steps"][0]["error_kind"] == "invalid_input"


def test_unexpected_tool_exception_is_contained(rt):
    t = run(rt, "t_boom")
    assert t["state"] == "failed" and "kaboom" in t["error"]
    assert run(rt, "note_add", text="still alive")["state"] == "completed"   # engine survived


def test_retry_policy_retries_only_retryable(rt, counters):
    t = rt.engine.submit("flaky", [{"id": "f", "tool": "t_flaky", "retry": {"max": 3, "delay": 0}}], "user")
    t = rt.engine.wait(t["id"], 10)
    assert t["state"] == "completed" and t["steps"][0]["attempts"] == 3


def test_no_retry_without_policy(rt, counters):
    t = run(rt, "t_flaky")
    assert t["state"] == "failed" and t["steps"][0]["attempts"] == 1


def test_timeout_fails_step(rt):
    t = run(rt, "t_sleep", seconds=30, wait=15)      # tool timeout is 2 s
    assert t["state"] == "failed" and t["steps"][0]["error_kind"] == "timeout"


def test_cancel_running_task(rt):
    t = rt.engine.run_tool("wait", {"seconds": 60}, "user")
    assert until(lambda: rt.engine.get(t["id"])["state"] == "executing")
    rt.engine.cancel(t["id"])
    t = rt.engine.wait(t["id"], 10)
    assert t["state"] == "cancelled" and t["steps"][0]["state"] == "cancelled"


def test_workflow_dependencies_conditions_and_partial_failure(rt):
    steps = [
        {"id": "a", "tool": "note_add", "args": {"text": "first"}},
        {"id": "bad", "tool": "t_boom", "on_failure": "continue"},
        {"id": "dep", "tool": "note_add", "args": {"text": "never"}, "needs": ["bad"]},
        {"id": "skip", "tool": "note_add", "args": {"text": "nope"}, "when": "${steps.a.output.id} > 100"},
        {"id": "last", "tool": "note_add", "args": {"text": "id was ${steps.a.output.id}"}, "needs": ["a"]},
    ]
    t = rt.engine.wait(rt.engine.submit("wf", steps, "workflow", kind="workflow")["id"], 10)
    states = {s["step_id"]: s["state"] for s in t["steps"]}
    assert states == {"a": "completed", "bad": "failed", "dep": "skipped", "skip": "skipped", "last": "completed"}
    assert t["state"] == "completed" and t["result"]["warnings"]          # finished, but honestly flags the failure
    assert rt.db.one("SELECT text FROM memory ORDER BY id DESC")["text"] == "id was 1"


def test_workflow_stops_on_failure_by_default(rt):
    steps = [{"id": "bad", "tool": "t_boom"}, {"id": "after", "tool": "note_add", "args": {"text": "x"}}]
    t = rt.engine.wait(rt.engine.submit("wf", steps, "workflow")["id"], 10)
    assert t["state"] == "failed" and t["steps"][1]["state"] == "pending"
    assert rt.db.one("SELECT COUNT(*) n FROM memory")["n"] == 0


def test_trusted_workflow_runs_consequential_but_agent_never_does(rt, counters):
    spec = [{"id": "c", "tool": "t_conseq"}]
    t = rt.engine.wait(rt.engine.submit("trusted", spec, "workflow", trusted=True)["id"], 5)
    assert t["state"] == "completed" and counters["conseq"]["n"] == 1
    t = rt.engine.wait(rt.engine.submit("agent", spec, "agent", trusted=True)["id"], 5)
    assert t["state"] == "awaiting_approval" and counters["conseq"]["n"] == 1


def test_approval_gate_step(rt):
    steps = [{"id": "gate", "tool": "approval", "args": {"message": "Go?"}},
             {"id": "do", "tool": "note_add", "args": {"text": "after gate"}, "needs": ["gate"]}]
    t = rt.engine.wait(rt.engine.submit("gated", steps, "workflow", trusted=True)["id"], 5)
    assert t["state"] == "awaiting_approval"
    rt.engine.decide(rt.engine.approvals()[0]["id"], True)
    assert rt.engine.wait(t["id"], 5)["state"] == "completed"


def test_approval_expires(rt, counters):
    t = run(rt, "t_conseq")
    rt.db.run("UPDATE approvals SET created_at = created_at - 100000")
    rt.engine.expire_approvals()
    assert rt.engine.get(t["id"])["state"] == "cancelled" and counters["conseq"]["n"] == 0


def test_cycle_and_unknown_tool_rejected(rt):
    with pytest.raises(workflows.WorkflowError):
        rt.engine.submit("x", [{"id": "a", "tool": "note_add", "needs": ["b"]}, {"id": "b", "tool": "note_add", "needs": ["a"]}], "user")
    with pytest.raises(workflows.WorkflowError):
        rt.engine.submit("x", [{"id": "a", "tool": "does_not_exist"}], "user")


# ---------------------------------------------------------------- master switch
def test_power_off_stops_running_work_and_blocks_new(rt):
    t = rt.engine.run_tool("wait", {"seconds": 60}, "user")
    assert until(lambda: rt.engine.get(t["id"])["state"] == "executing")
    started = time.time()
    rt.set_power(False)
    assert time.time() - started < 6
    paused = rt.engine.get(t["id"])
    assert paused["state"] == "paused" and paused["steps"][0]["state"] == "interrupted"
    assert rt.engine.counts()["running_now"] == 0 and not rt.triggers.running()
    with pytest.raises(Suspended):
        rt.engine.run_tool("note_add", {"text": "x"}, "user")
    with pytest.raises(Suspended):
        rt.engine.resume(t["id"])
    assert power.read_state() == "suspended"                 # survives a restart
    rt.set_power(True)
    time.sleep(0.5)
    assert rt.engine.get(t["id"])["state"] == "paused"       # switching on does NOT resume work
    rt.engine.cancel(t["id"])


def test_approval_cannot_be_granted_while_off(rt, counters):
    run(rt, "t_conseq")
    a = rt.engine.approvals()[0]
    rt.set_power(False)
    with pytest.raises(Suspended):
        rt.engine.decide(a["id"], True)
    assert counters["conseq"]["n"] == 0
    rt.set_power(True)


def test_resume_after_pause_completes(rt):
    steps = [{"id": "w", "tool": "wait", "args": {"seconds": 0.6}}, {"id": "n", "tool": "note_add", "args": {"text": "resumed"}}]
    t = rt.engine.submit("pausable", steps, "user")
    assert until(lambda: rt.engine.get(t["id"])["state"] == "executing")
    rt.engine.pause(t["id"])
    assert until(lambda: rt.engine.get(t["id"])["state"] == "paused")
    assert rt.engine.wait(rt.engine.resume(t["id"])["id"], 10)["state"] == "completed"


def test_crash_recovery_never_auto_resumes_and_reasks_for_consequential(rt, counters):
    """Simulate a crash mid-step: rows left in 'executing' with an approval already granted."""
    t = run(rt, "t_conseq")
    rt.engine.decide(rt.engine.approvals()[0]["id"], True)
    rt.engine.wait(t["id"], 5)
    assert counters["conseq"]["n"] == 1
    rt.db.run("UPDATE tasks SET state='executing', finished_at=NULL WHERE id=?", (t["id"],))
    rt.db.run("UPDATE steps SET state='executing' WHERE task_id=?", (t["id"],))
    fresh = Engine(rt)                                        # what a restarted process would build
    assert fresh.recover() == 1
    row = fresh.get(t["id"])
    assert row["state"] == "paused" and row["steps"][0]["state"] == "interrupted"
    time.sleep(0.4)
    assert counters["conseq"]["n"] == 1                       # nothing ran on its own
    fresh.resume(t["id"])
    row = fresh.wait(t["id"], 5)
    assert row["state"] == "awaiting_approval"                # previous approval is not reused
    assert "interrupted" in row["approvals"][0]["details"]["warning"]
    assert counters["conseq"]["n"] == 1
    fresh.shutdown()


def test_starts_suspended_when_left_off(sandbox):
    from jarvis import config
    from jarvis.core import Runtime
    power.write_state("suspended")
    config.Settings().update({"api": {"port": 47877}})
    r = Runtime(headless=True)
    r.start()
    try:
        assert not r.power.active and not r.triggers.running()
        with pytest.raises(Suspended):
            r.engine.run_tool("note_add", {"text": "x"}, "user")
    finally:
        r.shutdown()
        power.write_state("active")
