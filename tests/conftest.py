"""Test harness: every test gets an isolated JARVIS home, a sandbox work folder and a headless
runtime on its own port. Secrets go to a separate Credential Manager namespace."""
import os
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["JARVIS_SECRET_NS"] = "JARVIS-test"
SCRATCH = ROOT / ".test-scratch"          # outside AppData so the path guard treats it like user space

from jarvis import permissions, tools  # noqa: E402
from jarvis.permissions import Tier  # noqa: E402
from jarvis.tools import Result, ToolError, tool  # noqa: E402

_flaky = {"n": 0}


@tool("t_flaky", "fails twice with a retryable error, then succeeds", Tier.READ, agent=False)
def t_flaky(ctx):
    _flaky["n"] += 1
    if _flaky["n"] < 3:
        raise ToolError("transient", "external", retryable=True)
    return Result({"attempts": _flaky["n"]}, verified=True, evidence="ok")


@tool("t_sleep", "sleeps, honouring cancel", Tier.READ, params={"seconds": {"type": "number"}}, timeout=2, agent=False)
def t_sleep(ctx, seconds=30):
    if ctx.cancel.wait(seconds):
        raise ToolError("cancelled", "cancelled")
    return Result({"slept": seconds}, verified=True, evidence="slept")


_counter = {"n": 0}


@tool("t_conseq", "a consequential side effect we can count", Tier.CONSEQUENTIAL, params={"tag": {"type": "string"}})
def t_conseq(ctx, tag=""):
    _counter["n"] += 1
    return Result({"count": _counter["n"], "tag": tag}, verified=True, evidence="counted")


@tool("t_boom", "raises an unexpected exception", Tier.READ, agent=False)
def t_boom(ctx):
    raise RuntimeError("kaboom")


@pytest.fixture
def counters():
    _flaky["n"] = 0
    _counter["n"] = 0
    return {"flaky": _flaky, "conseq": _counter}


@pytest.fixture
def sandbox():
    d = SCRATCH / uuid.uuid4().hex[:10]
    (d / "home").mkdir(parents=True)
    (d / "work").mkdir()
    old = os.environ.get("JARVIS_HOME")
    os.environ["JARVIS_HOME"] = str(d / "home")
    yield d / "work"
    if old is None:
        os.environ.pop("JARVIS_HOME", None)
    else:
        os.environ["JARVIS_HOME"] = old
    shutil.rmtree(d, ignore_errors=True)


_port = [47900 + (os.getpid() % 400)]


@pytest.fixture
def rt(sandbox, counters):
    from jarvis import config, paths
    from jarvis.core import Runtime
    _port[0] += 11
    s = config.Settings()
    s.update({"api": {"port": _port[0]}, "index": {"roots": [str(sandbox)]}, "projects": {"roots": [str(sandbox)]},
              "permissions": {"write_roots": [str(sandbox)]}, "notifications": {"enabled": False}})
    runtime = Runtime(headless=True)
    runtime.sandbox = sandbox
    runtime.start()
    yield runtime
    runtime.power.set("active") if False else None
    runtime.shutdown()
    paths.state_path().unlink(missing_ok=True)


def run(rt, tool_name, origin="user", wait=20, **args):
    t = rt.engine.run_tool(tool_name, args, origin)
    return rt.engine.wait(t["id"], wait)


def until(pred, timeout=8.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    return pred()
