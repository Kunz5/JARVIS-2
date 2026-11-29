"""Permissions, input validation, real file operations, index, router, triggers, processes."""
import os
import time
import zipfile

import pytest

from conftest import run, until
from jarvis import permissions, proc, router, secrets, triggers, win32, workflows
from jarvis.config import Settings
from jarvis.gateway import Gateway
from jarvis.permissions import ALLOW, ASK, DENY, PermissionDenied, Tier
from jarvis.tools import REGISTRY, ToolError, validate


# ---------------------------------------------------------------- permission policy
def test_policy_matrix(sandbox):
    s = Settings()
    assert permissions.decide(s, "x", Tier.READ, "agent") == ALLOW
    assert permissions.decide(s, "x", Tier.CONSEQUENTIAL, "user") == ASK
    assert permissions.decide(s, "x", Tier.DESTRUCTIVE, "workflow", trusted_workflow=True) == ASK
    assert permissions.decide(s, "x", Tier.CONSEQUENTIAL, "workflow", trusted_workflow=True) == ALLOW


def test_agents_cannot_be_configured_into_unattended_consequential_actions(sandbox):
    s = Settings()
    s.update({"permissions": {"policy": {"agent": ["allow"] * 4, "ai": ["allow"] * 4, "user": ["allow"] * 4}}})
    for origin in ("agent", "ai"):
        assert permissions.decide(s, "x", Tier.CONSEQUENTIAL, origin) == ASK
        assert permissions.decide(s, "x", Tier.DESTRUCTIVE, origin) == ASK
    assert permissions.decide(s, "x", Tier.DESTRUCTIVE, "user") == ASK      # destructive always asks


def test_overrides_only_tighten(sandbox):
    s = Settings()
    s.update({"permissions": {"tool_overrides": {"note_add": "deny", "t_conseq": "allow"}}})
    assert permissions.decide(s, "note_add", Tier.REVERSIBLE, "user") == DENY
    assert permissions.decide(s, "t_conseq", Tier.CONSEQUENTIAL, "user") == ASK


def test_path_guard(sandbox):
    s = Settings()
    s.update({"permissions": {"write_roots": [str(sandbox)]}})
    ok = permissions.check_path(s, sandbox / "a.txt", True, "agent")
    assert ok.endswith("a.txt")
    for bad in (r"C:\Windows\System32\drivers\etc\hosts", os.environ["JARVIS_HOME"] + r"\jarvis.db",
                os.path.expanduser(r"~\.ssh\id_rsa"), r"\\server\share\x.txt", ""):
        with pytest.raises(PermissionDenied):
            permissions.check_path(s, bad, False, "agent")
    with pytest.raises(PermissionDenied):                       # secrets are invisible to agents…
        permissions.check_path(s, sandbox / ".env", False, "agent")
    permissions.check_path(s, sandbox / ".env", False, "user")  # …but not to the user
    with pytest.raises(PermissionDenied):                       # writes stay inside the writable roots
        permissions.check_path(s, sandbox.parent.parent.parent / "outside.txt", True, "user")


def test_validation():
    t = REGISTRY["file_search"]
    assert validate(t, {"query": "a", "limit": "5"})["limit"] == 5
    assert validate(t, {})["limit"] == 20
    for bad in ({"nope": 1}, {"limit": 100000}, {"limit": "abc"}, {"query": 5}, {"query": "a\x00b"}, "not a dict"):
        with pytest.raises(ToolError):
            validate(t, bad)
    with pytest.raises(ToolError):
        validate(REGISTRY["file_read"], {})


# ---------------------------------------------------------------- real file operations
def test_write_then_overwrite_needs_approval_and_keeps_backup(rt):
    p = str(rt.sandbox / "note.txt")
    t = run(rt, "file_write", path=p, content="one")
    assert t["state"] == "completed" and t["steps"][0]["verified"] == 1 and open(p).read() == "one"
    t = run(rt, "file_write", path=p, content="two")
    assert t["state"] == "awaiting_approval" and open(p).read() == "one"
    rt.engine.decide(rt.engine.approvals()[0]["id"], True)
    t = rt.engine.wait(t["id"], 5)
    assert open(p).read() == "two"
    assert open(t["steps"][0]["output"]["backup"]).read() == "one"


def test_move_never_overwrites_and_undo_restores(rt):
    a, b = rt.sandbox / "a.txt", rt.sandbox / "b.txt"
    a.write_text("A"), b.write_text("B")
    t = run(rt, "file_move", source=str(a), destination=str(b))
    moved = t["steps"][0]["output"]["moved_to"]
    assert moved.endswith("b (2).txt") and b.read_text() == "B" and not a.exists()
    t = run(rt, "file_undo", task_id=t["id"])
    rt.engine.decide(rt.engine.approvals()[0]["id"], True)
    assert rt.engine.wait(t["id"], 5)["state"] == "completed" and a.read_text() == "A"


def test_organize_workflow_plans_then_asks_then_moves_and_verifies(rt):
    d = rt.sandbox / "dl"
    d.mkdir()
    for n in ("a.pdf", "b.png", "c.zip", "dup1.txt", "weird.xyz"):
        (d / n).write_text(n)
    (d / "dup2.txt").write_text("dup1.txt")              # same bytes as dup1.txt
    (d / "partial.crdownload").write_text("x")
    wf = workflows.load_file(workflows.paths.BUILTIN_WORKFLOWS / "organize-downloads.toml")
    steps = workflows.normalize_steps(wf["steps"], set(REGISTRY))
    t = rt.engine.wait(rt.engine.submit("org", steps, "workflow", inputs={"folder": str(d)})["id"], 10)
    assert t["state"] == "awaiting_approval"
    assert sorted(os.listdir(d)) == sorted(["a.pdf", "b.png", "c.zip", "dup1.txt", "dup2.txt", "weird.xyz", "partial.crdownload"])
    plan = t["steps"][0]["output"]
    assert plan["by_category"] == {"Documents": 3, "Images": 1, "Archives": 1, "Other": 1} and len(plan["duplicate_groups"]) == 1
    ap = rt.engine.approvals()[0]
    assert len(ap["details"]["affected"]) == 6 and ap["details"]["reversible"] is True
    rt.engine.decide(ap["id"], True)
    t = rt.engine.wait(t["id"], 10)
    assert t["state"] == "completed" and t["steps"][1]["verified"] == 1
    assert (d / "Documents" / "a.pdf").exists() and (d / "Other" / "weird.xyz").exists()
    assert (d / "partial.crdownload").exists()            # in-flight downloads are left alone


def test_delete_goes_to_recycle_bin_only_after_approval(rt):
    p = rt.sandbox / "trash-me.txt"
    p.write_text("x")
    for origin in ("agent", "user"):
        t = run(rt, "file_delete", origin=origin, path=str(p))
        assert t["state"] == "awaiting_approval" and p.exists()
        if origin == "agent":
            rt.engine.decide(rt.engine.approvals()[0]["id"], False)
    rt.engine.decide(rt.engine.approvals()[0]["id"], True)
    t = rt.engine.wait(t["id"], 10)
    assert t["state"] == "completed" and t["steps"][0]["verified"] == 1 and not p.exists()


def test_read_guards(rt):
    (rt.sandbox / "bin.dat").write_bytes(b"\x00\x01\x02")
    (rt.sandbox / ".env").write_text("SECRET=1")
    assert run(rt, "file_read", path=str(rt.sandbox / "bin.dat"))["state"] == "failed"
    t = run(rt, "file_read", origin="agent", path=str(rt.sandbox / ".env"))
    assert t["state"] == "failed" and t["steps"][0]["error_kind"] == "permission"
    assert run(rt, "file_read", origin="agent", path=r"C:\Windows\win.ini")["state"] == "failed"
    assert run(rt, "file_read", path=str(rt.sandbox / "missing.txt"))["steps"][0]["error_kind"] == "not_found"


def test_executable_open_is_escalated(rt):
    assert REGISTRY["file_open"].effective_tier(rt, {"path": "x.txt"}) == Tier.REVERSIBLE
    for ext in ("exe", "bat", "ps1", "lnk", "py"):
        assert REGISTRY["file_open"].effective_tier(rt, {"path": f"x.{ext}"}) == Tier.CONSEQUENTIAL


def test_zip_slip_is_refused(rt):
    z = rt.sandbox / "evil.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("../../escaped.txt", "x")
    t = run(rt, "archive_extract", path=str(z))
    assert t["state"] == "failed" and "escapes" in t["error"]
    assert not (rt.sandbox.parent / "escaped.txt").exists()
    good = rt.sandbox / "good.zip"
    with zipfile.ZipFile(good, "w") as f:
        f.writestr("inner/a.txt", "hello")
    t = run(rt, "archive_extract", path=str(good))
    assert t["state"] == "completed" and (rt.sandbox / "good" / "inner" / "a.txt").read_text() == "hello"


def test_index_refresh_search_and_reconcile(rt):
    (rt.sandbox / "RoboticsReport_v2.pdf").write_text("x")
    (rt.sandbox / "notes").mkdir()
    (rt.sandbox / "notes" / "physics lab.docx").write_text("x")
    (rt.sandbox / "node_modules").mkdir()
    (rt.sandbox / "node_modules" / "robotics.js").write_text("x")
    r = rt.index.refresh()
    assert r["complete"] and r["indexed"] == 3            # node_modules is excluded
    names = lambda **kw: [x["name"] for x in rt.index.search(**kw)]  # noqa: E731
    assert names(query="robotics rep") == ["RoboticsReport_v2.pdf"]      # camelCase + prefix
    assert names(query="physics", exts=["docx"]) == ["physics lab.docx"]
    assert names(query="robotics", exts=["docx"]) == []
    assert names(query='bad " quote (') == []                            # malformed input cannot break search
    os.remove(rt.sandbox / "RoboticsReport_v2.pdf")
    assert rt.index.refresh()["removed"] == 1 and names(query="robotics") == []
    t = run(rt, "file_search", query="physics")
    assert t["steps"][0]["output"]["count"] == 1


def test_run_command_needs_approval_and_reports_exit_code(rt):
    t = run(rt, "run_command", origin="agent", command=["python", "-c", "import sys; print('out'); sys.exit(3)"])
    assert t["state"] == "awaiting_approval"
    assert "python -c" in rt.engine.approvals()[0]["summary"]
    rt.engine.decide(rt.engine.approvals()[0]["id"], True)
    out = rt.engine.wait(t["id"], 20)["steps"][0]["output"]
    assert out["exit_code"] == 3 and out["passed"] is False and "out" in out["stdout"]


def test_process_helpers(sandbox):
    with pytest.raises(proc.ProcError):
        proc.resolve_argv(["definitely-not-a-program-xyz"])
    bat = sandbox / "t.bat"
    bat.write_text("@echo hi %1\n")
    with pytest.raises(proc.ProcError):
        proc.resolve_argv([str(bat), "a & calc.exe"])       # no shell injection through batch shims
    r = proc.run(["python", "-c", "import time; time.sleep(30)"], timeout=1.0)
    assert r["timed_out"] and r["duration_s"] < 10
    r = proc.run(["python", "-c", "print('x'*10); [print(i) for i in range(5000)]"])
    assert r["exit_code"] == 0 and "omitted" in r["stdout"]  # bounded capture


def test_project_discovery_and_saved_vs_detected_commands(rt):
    p = rt.sandbox / "robo"
    (p / "tests").mkdir(parents=True)
    (p / "requirements.txt").write_text("pytest\n")
    (p / "tests" / "test_x.py").write_text("def test_ok():\n    assert 1 + 1 == 2\n")
    t = run(rt, "project_list", refresh=True)
    assert [x["name"] for x in t["steps"][0]["output"]["projects"]] == ["robo"]
    t = run(rt, "project_run", origin="agent", name="robo", command="test")
    assert t["state"] == "awaiting_approval"                # detected command: ask first
    rt.engine.cancel(t["id"])
    import sys
    rt.settings.update({"projects": {"commands": {"robo": {"test": [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]}}}})
    t = run(rt, "project_run", origin="agent", name="robo", command="test", wait=90)
    assert t["state"] == "completed", t
    out = t["steps"][0]["output"]
    assert out["exit_code"] == 0 and "1 passed" in out["stdout"]


# ---------------------------------------------------------------- router (deterministic, no AI)
def test_router_local_intents(rt):
    rt.db.kv_set("apps", [{"name": "Google Chrome", "id": "Chrome"}, {"name": "Visual Studio Code", "id": "vsc"}])
    top = lambda q: rt.router.suggest(q)[0]  # noqa: E731
    assert top("chrome")["action"] == {"type": "tool", "tool": "app_launch", "args": {"name": "Google Chrome"}}
    assert top("open vsc")["title"] == "Visual Studio Code"
    assert top("12*(3+4)")["title"] == "= 84"
    assert top("github.com/anthropics")["action"]["tool"] == "url_open"
    assert top("organize downloads")["action"] == {"type": "workflow", "slug": "organize-downloads"}
    assert top("why is my laptop overheating?")["action"]["context_tool"]["args"]["concern"] == "heat"
    assert top("remind me to stretch in 30 minutes")["action"]["tool"] == "reminder_set"
    assert top("jarvis off")["action"]["name"] == "power_off"
    assert top("> anything at all")["kind"] == "ai"
    assert top("zzzzqqq unknown thing")["kind"] == "ai"
    assert router.parse_file_query("all pdfs in downloads from yesterday") == {
        "modified_within_days": 2, "folder": win32.known_folder("downloads"), "kind": "pdfs", "query": ""}


def test_router_never_calls_the_model(rt, monkeypatch):
    monkeypatch.setattr(Gateway, "chat", lambda *a, **k: (_ for _ in ()).throw(AssertionError("model called")))
    for q in ("chrome", "why is the sky blue?", "find report", "x", ""):
        rt.router.suggest(q)


def test_router_when_off_only_offers_power(rt):
    rt.set_power(False)
    items = rt.router.suggest("chrome")
    assert items and all(i["action"].get("name") in ("power_on", "quit", "open_main") for i in items)
    assert rt.router.suggest("on")[0]["action"]["name"] == "power_on"
    with pytest.raises(Exception):
        rt.router.execute({"type": "tool", "tool": "note_add", "args": {"text": "x"}})
    rt.router.execute({"type": "builtin", "name": "power_on"})
    assert rt.power.active


def test_calc_is_safe():
    assert router.calc("2^10") == 1024 and router.calc("1/0") is None
    assert router.calc("__import__('os').system('calc')") is None and router.calc("9**9**9") is None


# ---------------------------------------------------------------- triggers
def test_schedule_math():
    base = time.mktime((2026, 11, 10, 7, 0, 0, 0, 0, -1))           # a Tuesday, 07:00
    nxt = triggers.next_fire({"daily": "08:00"}, base)
    assert time.localtime(nxt)[:5] == (2026, 11, 10, 8, 0)
    nxt = triggers.next_fire({"daily": "06:00", "days": ["sat"]}, base)
    assert time.localtime(nxt)[:5] == (2026, 11, 14, 6, 0)
    assert triggers.next_fire({"every": "5s"}, base) == base + 60      # never tighter than a minute
    for bad in ({"daily": "25:00"}, {"every": "soon"}, {}, {"daily": "08:00", "days": ["funday"]}):
        with pytest.raises(ValueError):
            triggers.next_fire(bad, base)


def _write_wf(name, body):
    (workflows.paths.workflows_dir() / f"{name}.toml").write_text(body, "utf-8")


def test_scheduled_workflow_fires_once_and_defers_when_busy(rt, monkeypatch):
    _write_wf("tick", 'name = "Tick"\ntrusted = true\n[[triggers]]\ntype = "schedule"\nevery = "1h"\n'
                      '[[steps]]\nid = "n"\ntool = "note_add"\nargs = { text = "tick" }\n')
    rt.triggers.reload()
    assert [s["name"] for s in rt.triggers.schedule] == ["Tick"]
    sched = rt.triggers.schedule[0]
    monkeypatch.setattr(rt, "busy", lambda: True)
    sched["next"] = time.time() - 1
    rt.triggers._tick()
    assert sched["deferrals"] == 1 and rt.db.one("SELECT COUNT(*) n FROM memory")["n"] == 0   # stepped aside
    monkeypatch.setattr(rt, "busy", lambda: False)
    sched["next"] = due = time.time() - 1
    rt.triggers._tick()
    assert until(lambda: rt.db.one("SELECT COUNT(*) n FROM memory")["n"] == 1)
    sched["next"] = due
    rt.triggers._tick()                                              # same slot again: de-duplicated
    time.sleep(0.4)
    assert rt.db.one("SELECT COUNT(*) n FROM memory")["n"] == 1


def test_folder_trigger_is_event_driven(rt):
    inbox = rt.sandbox / "inbox"
    inbox.mkdir()
    _write_wf("watch", f'name = "Watch"\ntrusted = true\n[[triggers]]\ntype = "folder"\npath = \'{inbox}\'\n'
                       '[[steps]]\nid = "n"\ntool = "note_add"\nargs = { text = "saw ${trigger.file}" }\n')
    rt.triggers.reload()
    assert rt.triggers.describe()["watches"] and not rt.triggers.errors
    time.sleep(0.3)
    (inbox / "report.pdf").write_text("x")
    row = until(lambda: rt.db.one("SELECT text FROM memory"), timeout=12)
    assert row and row["text"].endswith("report.pdf")
    rt.set_power(False)                                              # off: watcher is gone
    (inbox / "second.pdf").write_text("x")
    time.sleep(3.5)
    assert rt.db.one("SELECT COUNT(*) n FROM memory")["n"] == 1
    rt.set_power(True)


def test_broken_workflow_file_is_reported_not_fatal(rt):
    _write_wf("broken", "name = 'Broken'\n[[steps]]\ntool = 'no_such_tool'\n")
    (workflows.paths.workflows_dir() / "garbage.toml").write_text("this is [not toml", "utf-8")
    assert "Organize Downloads" in [w["name"] for w in rt.workflow_list()]
    assert len(rt.workflow_errors()) == 2


def test_reminder_fires(rt):
    seen = []
    rt.bus.listen(lambda t, d: seen.append(d) if t == "reminder" else None)
    run(rt, "reminder_set", text="stand up", in_minutes=0.1)        # 6 seconds
    assert until(lambda: seen, timeout=12) and seen[0]["text"] == "stand up"


# ---------------------------------------------------------------- platform bits
def test_secrets_roundtrip():
    secrets.set_secret("unit/x", "s3cr3t-✓")
    assert secrets.get_secret("unit/x") == "s3cr3t-✓"
    assert secrets.delete_secret("unit/x") and secrets.get_secret("unit/x") is None


def test_hotkey_parsing_and_icon(sandbox):
    assert win32.parse_hotkey("ctrl+alt+shift+j") == (0x2 | 0x1 | 0x4, ord("J"))
    assert win32.parse_hotkey("alt+space") == (0x1, 0x20)
    for bad in ("j", "ctrl+", "ctrl+nonsense"):
        with pytest.raises(ValueError):
            win32.parse_hotkey(bad)
    ico = sandbox / "i.ico"
    win32.write_icon(str(ico), (1, 2, 3))
    assert win32.user32.LoadImageW(None, str(ico), 1, 0, 0, 0x10) is not None
    assert os.path.isdir(win32.known_folder("downloads"))
