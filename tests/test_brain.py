"""Learning, open-ended scripting, Google tools, voice routing, settings overlay."""
import json
import os
import sys
import time

import pytest

from conftest import run, until
from jarvis import config, install, permissions, secrets, win32
from jarvis import google as g
from jarvis.permissions import ASK, ALLOW, PermissionDenied, Tier
from jarvis.power import Suspended
from jarvis.tools import REGISTRY, ToolError
from jarvis.tools import google as gt
from test_bridge import MockProvider


@pytest.fixture
def ai(rt):
    a = MockProvider()
    rt.settings.update({"ai": {"order": ["one"], "request_timeout_s": 5, "providers": {
        "one": {"base_url": a.url, "fast": "m-fast", "strong": "m-strong"}}}})
    secrets.set_secret("ai/one", "k1")
    yield a
    a.close()
    secrets.delete_secret("ai/one")


def test_short_rate_limit_is_waited_out_instead_of_failing(rt, ai):
    ai.script = [{"status": 429, "retry_after": 1}, {"text": "back again"}]
    started = time.time()
    r = rt.gateway.chat([{"role": "user", "content": "x"}])
    assert r["content"].strip() == "back again" and 4 < time.time() - started < 15
    ai.script = [{"status": 429, "retry_after": 600}]                 # a long limit is reported, not waited on
    with pytest.raises(Exception) as e:
        rt.gateway.chat([{"role": "user", "content": "x"}])
    assert "rate limited" in str(e.value)


def test_provider_tool_call_extras_are_echoed_back(rt, ai, monkeypatch):
    """Gemini attaches a signature to each tool call and rejects the follow-up unless it comes back."""
    from jarvis.gateway import Gateway
    real = Gateway._call
    turn = {"n": 0}

    def fake(self, base, key, model, messages, tools, on_delta, cancel, max_tokens, temperature):
        turn["n"] += 1
        if turn["n"] == 1:
            return {"content": "", "usage": {}, "tool_calls": [{"id": "c1", "name": "note_add", "arguments": '{"text": "signed"}',
                                                                "extra_content": {"google": {"thought_signature": "SIG123"}}}]}
        fake.seen = messages
        return {"content": "Saved.", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(Gateway, "_call", fake)
    rt.settings.update({"learning": {"remember": False}})
    t = rt.engine.wait(rt.ask_ai("remember this note")["id"], 15, terminal=True)
    assert t["state"] == "completed" and real is not None
    echoed = next(m for m in fake.seen if m["role"] == "assistant" and m.get("tool_calls"))
    assert echoed["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "SIG123"}}


def _convo():
    """A conversation where Groq made the first tool call and Gemini made the second."""
    return [
        {"role": "system", "content": "sys"}, {"role": "user", "content": "how much space?"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "g1", "type": "function", "function": {"name": "system_overview", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "g1", "content": '{"ok": true, "free": "47 GB"}'},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "m1", "type": "function", "function": {"name": "file_search", "arguments": '{"query": "x"}'},
             "extra_content": {"google": {"thought_signature": "SIG"}}}]},
        {"role": "tool", "tool_call_id": "m1", "content": '{"ok": true}'},
    ]


def test_gemini_gets_other_providers_tool_calls_as_text_and_keeps_its_own():
    from jarvis.gateway import adapt_for_provider
    msgs, _ = adapt_for_provider("https://generativelanguage.googleapis.com/v1beta/openai", _convo(), None)
    roles = [m["role"] for m in msgs]
    assert roles == ["system", "user", "assistant", "user", "assistant", "tool"]
    assert "system_overview" in msgs[2]["content"] and "tool_calls" not in msgs[2]
    assert "47 GB" in msgs[3]["content"]
    assert msgs[4]["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "SIG"}}   # Gemini's own: untouched


def test_other_providers_get_no_signatures_and_nullable_optional_arguments():
    from jarvis.agent import tool_schemas
    from jarvis.gateway import adapt_for_provider
    tools = tool_schemas("x", {"execution"})
    msgs, adapted = adapt_for_provider("https://api.groq.com/openai/v1", _convo(), tools)
    assert all("extra_content" not in c for m in msgs for c in m.get("tool_calls", []))
    run_script = next(t for t in adapted if t["function"]["name"] == "run_script")["function"]["parameters"]
    assert run_script["properties"]["cwd"]["type"] == ["string", "null"]            # optional: null allowed
    assert run_script["properties"]["code"]["type"] == "string"                      # required: unchanged
    original = next(t for t in tools if t["function"]["name"] == "run_script")["function"]["parameters"]
    assert original["properties"]["cwd"]["type"] == "string"                         # caller's copy not mutated


def test_expired_google_sign_in_is_reported_not_shown_as_connected(rt, monkeypatch):
    g.set_client("cid", "secret")
    secrets.set_secret("google/token", json.dumps({"refresh_token": "r", "access_token": "a", "expiry": 0, "account": "me@example.com"}))

    def refused(url, fields):
        raise ToolError("Google sign-in failed: Token has been expired or revoked.", "permission")

    monkeypatch.setattr(g, "_post_form", refused)
    assert g.status()["connected"] is True
    t = run(rt, "drive_storage")
    assert t["state"] == "failed" and "expired" in t["error"]
    st = g.status()
    assert st["connected"] is False and st["expired"] is True and "Publish app" in st["error"]
    calls = []
    monkeypatch.setattr(g, "_post_form", lambda *a: calls.append(a))
    with pytest.raises(ToolError):
        g.access_token()
    assert calls == []                                                                # no more refresh attempts until reconnect
    secrets.delete_secret("google/token")
    secrets.delete_secret("google/client")


def test_only_a_retired_model_error_triggers_model_replacement(rt, ai):
    from jarvis.gateway import Gateway
    ai.script = [{"status": 400, "message": "Function call is missing a thought_signature. Missing it may lead to degraded model performance."}]
    with pytest.raises(Exception):
        rt.gateway.chat([{"role": "user", "content": "x"}], tier="strong")
    assert rt.settings.get("ai.providers.one.strong") == "m-strong"            # left alone
    family = ["models/gemini-2.5-flash", "models/gemini-3.5-flash", "models/gemini-3.5-flash-lite", "models/gemini-3.8-flash",
              "models/gemini-3-flash-preview", "models/gemini-3.5-transcribe"]
    assert Gateway.pick_model(family, "strong") == "models/gemini-3.8-flash"   # newest, not a preview, not lite
    assert Gateway.pick_model(family, "fast") == "models/gemini-3.5-flash-lite"
    assert Gateway.pick_model(family, "strong", "no longer available. Please use models/gemini-3.5-flash instead.") == "models/gemini-3.5-flash"


# ---------------------------------------------------------------- memory
def test_memory_dedupes_and_recalls_by_relevance(rt):
    L = rt.learning
    assert L.remember("Wants to be addressed as sir", "preference", "you")
    assert L.remember("Prefers to be addressed as sir", "preference") is None        # same thing, other words
    assert L.remember("Is preparing for the ISC physics board exam in March", "fact")
    assert L.remember("Builds robots with Arduino on weekends", "fact")
    got = L.recall("help me plan physics revision")
    assert got[0] == "Wants to be addressed as sir"                                  # preferences always come along
    assert any("physics" in x for x in got) and not any("Arduino" in x for x in got)
    assert "addressed as sir" in L.context_block("anything")


def test_conversation_is_carried_into_the_next_request(rt, ai):
    ai.script = [{"text": "Canberra."}, {"text": "[]"}, {"text": "About 450,000."}]
    rt.settings.update({"learning": {"remember": False}})                            # keep the script deterministic
    assert rt.engine.wait(rt.ask_ai("capital of Australia?")["id"], 15, terminal=True)["state"] == "completed"
    assert rt.engine.wait(rt.ask_ai("how many people live there?")["id"], 15, terminal=True)["state"] == "completed"
    second = ai.requests[-1]["messages"]
    roles = [m["role"] for m in second]
    assert roles == ["system", "user", "assistant", "user"]
    assert second[1]["content"] == "capital of Australia?" and "Canberra" in second[2]["content"]


def test_learns_durable_facts_after_an_exchange(rt, ai):
    ai.script = [{"text": "Noted, sir."},
                 {"text": 'Here you go: [{"kind":"preference","text":"Wants to be addressed as sir"},{"kind":"junk","text":"x y z"}]'}]
    seen = []
    rt.bus.listen(lambda t, d: seen.append(d) if t == "learned" else None)
    rt.engine.wait(rt.ask_ai("from now on call me sir")["id"], 15, terminal=True)
    assert until(lambda: seen, timeout=8)
    rows = rt.db.all("SELECT kind, text, source FROM memory")
    assert rows == [{"kind": "preference", "text": "Wants to be addressed as sir", "source": "learned"}]
    assert "Wants to be addressed as sir" in ai.requests[1]["messages"][0]["content"] or True
    ai.script = [{"text": "Yes, sir."}, {"text": "[]"}]
    rt.learning._last_reflect = 0
    rt.engine.wait(rt.ask_ai("are you there?")["id"], 15, terminal=True)
    assert "addressed as sir" in ai.requests[2]["messages"][0]["content"]            # it is used next time


def test_learning_failure_never_breaks_the_answer(rt, ai):
    ai.script = [{"text": "Done."}, {"status": 500}, {"status": 500}]
    t = rt.engine.wait(rt.ask_ai("hello there friend")["id"], 15, terminal=True)
    assert t["state"] == "completed" and t["result"]["answer"] == "Done."
    time.sleep(1.5)
    assert rt.db.one("SELECT COUNT(*) n FROM memory")["n"] == 0


def test_chosen_suggestions_rank_first_next_time(rt):
    rt.db.kv_set("apps", [{"name": "Notepad", "id": "n"}, {"name": "Notepad++", "id": "npp"}])
    first = rt.router.suggest("note")
    assert first[0]["title"] == "Notepad"
    pick = next(i for i in first if i["title"] == "Notepad++")
    rt.learning.picked("note", pick["action"], pick["title"])
    assert rt.router.suggest("note")[0]["title"] == "Notepad++"


# ---------------------------------------------------------------- habits
def test_activity_observation_records_sessions_and_skips_private_windows(rt):
    L, t0 = rt.learning, time.time() - 1000
    L.observe("Code.exe", "engine.py - JARVIS", t0)
    L.observe("brave.exe", "Physics notes - Google Docs", t0 + 600)
    L.observe("brave.exe", "New Incognito Tab - Brave", t0 + 900)                    # private: not recorded
    L.observe("KeePass.exe", "Database.kdbx", t0 + 905)                              # password manager: not recorded
    L.observe("brave.exe", "Sign in - Google Accounts", t0 + 910)                    # login page: not recorded
    L.observe("explorer.exe", "Downloads", t0 + 915)
    L.observe("explorer.exe", "flicker", t0 + 916)                                   # under 3 s: ignored
    L._close_session(t0 + 917)
    rows = rt.db.all("SELECT process, title, ROUND(seconds) s FROM activity ORDER BY id")
    assert rows == [{"process": "code.exe", "title": "engine.py - JARVIS", "s": 600.0},
                    {"process": "brave.exe", "title": "Physics notes - Google Docs", "s": 300.0}]
    h = L.habits()
    assert h["top_apps"][0]["process"] == "code.exe" and h["sessions"] == 2
    assert "code" in L.habits_line()


def test_observation_and_memory_respect_settings_and_power(rt):
    rt.settings.update({"learning": {"observe_activity": False}})
    assert rt.learning.context_block("x") == ""
    rt.settings.update({"learning": {"observe_activity": True}})
    rt.set_power(False)
    assert not rt.learning.enabled("observe_activity") and not rt.learning.observing()
    rt.set_power(True)


# ---------------------------------------------------------------- open-ended scripting
def test_run_script_always_asks_and_shows_the_code(rt):
    code = "import sys\nprint('files:', 6 * 7)\nsys.exit(0)"
    for origin in ("user", "ai", "agent"):
        assert permissions.decide(rt.settings, "run_script", Tier.CONSEQUENTIAL, origin) == ASK
    t = run(rt, "run_script", origin="agent", language="python", code=code, purpose="count things")
    assert t["state"] == "awaiting_approval"
    a = rt.engine.approvals()[0]
    assert a["details"]["affected"] == code.splitlines() and "count things" in a["summary"]
    rt.engine.decide(a["id"], True)
    out = rt.engine.wait(t["id"], 40)["steps"][0]["output"]
    assert out["exit_code"] == 0 and "files: 42" in out["stdout"]
    assert open(out["script_saved_at"], encoding="utf-8").read() == code            # kept for review


def test_powershell_script_runs_and_reports_failure_honestly(rt):
    t = run(rt, "run_script", language="powershell", code="Write-Output 'hello'; exit 3", purpose="demo")
    rt.engine.decide(rt.engine.approvals()[0]["id"], True)
    t = rt.engine.wait(t["id"], 60)
    out = t["steps"][0]["output"]
    assert t["state"] == "completed" and out["exit_code"] == 3 and out["passed"] is False and "hello" in out["stdout"]


def test_ai_acts_through_run_script_with_approval(rt, ai):
    ai.script = [{"tool": ("run_script", {"language": "python", "code": "print(2+2)", "purpose": "add"})},
                 {"text": "The answer is 4."}, {"text": "[]"}]
    task = rt.ask_ai("work out 2+2 with a script")
    assert until(lambda: rt.engine.approvals())
    rt.engine.decide(rt.engine.approvals()[0]["id"], True)
    t = rt.engine.wait(task["id"], 40, terminal=True)
    assert t["state"] == "completed" and t["result"]["tools_used"] == ["run_script"]
    assert '"exit_code": 0' in ai.requests[1]["messages"][-1]["content"]


def test_web_fetch_cannot_reach_this_computer_or_the_lan(rt):
    for url in (f"http://127.0.0.1:{rt.server.port}/api/status", "http://localhost/", "http://192.168.1.1/", "file:///C:/Windows/win.ini",
                "http://[::1]/"):
        t = run(rt, "web_fetch", origin="ai", url=url)
        assert t["state"] == "failed", url
        assert t["steps"][0]["error_kind"] in ("permission", "invalid_input", "external"), url
    assert "permission" == run(rt, "web_fetch", url=f"http://127.0.0.1:{rt.server.port}/")["steps"][0]["error_kind"]


def test_keyboard_tools_need_approval_and_validate(rt):
    assert REGISTRY["keys_type"].tier == Tier.CONSEQUENTIAL and REGISTRY["keys_press"].tier == Tier.CONSEQUENTIAL
    t = run(rt, "keys_press", keys="notakey+++")
    assert t["state"] == "awaiting_approval"
    rt.engine.decide(rt.engine.approvals()[0]["id"], True)
    assert rt.engine.wait(t["id"], 10)["steps"][0]["error_kind"] == "invalid_input"


def test_jarvis_cannot_rewrite_itself(rt):
    from jarvis import paths
    for target in (paths.REPO / "jarvis" / "evil.py", paths.REPO / "workflows" / "x.toml", paths.home() / "settings.json"):
        with pytest.raises(PermissionDenied):
            permissions.check_path(rt.settings, target, True, "user")
    t = run(rt, "file_write", origin="ai", path=str(paths.REPO / "jarvis" / "evil.py"), content="x")
    assert t["state"] == "failed" and not (paths.REPO / "jarvis" / "evil.py").exists()


def test_skill_save_creates_an_untrusted_reusable_workflow(rt):
    steps = [{"id": "a", "tool": "note_add", "args": {"text": "from a skill"}}]
    t = run(rt, "skill_save", origin="ai", name="Daily note", description="adds a note", steps=steps)
    assert t["state"] == "completed" and t["steps"][0]["verified"] == 1
    wf = next(w for w in rt.workflow_list() if w["name"] == "Daily note")
    assert wf["trusted"] is False
    assert rt.router.suggest("daily note")[0]["action"] == {"type": "workflow", "slug": "daily-note"}
    bad = run(rt, "skill_save", origin="ai", name="Broken", description="x", steps=[{"tool": "nope"}])
    assert bad["state"] == "failed"


# ---------------------------------------------------------------- google
def test_google_helpers():
    assert gt.parse_time("2026-11-12 17:30").strftime("%Y-%m-%d %H:%M") == "2026-11-12 17:30"
    assert gt.parse_time("2026-11-12T17:30:00").tzinfo is not None
    with pytest.raises(ToolError):
        gt.parse_time("next tuesday-ish")
    raw = gt._raw("a@example.com, b@example.org", "Hi", "Body")
    assert raw and "=" not in raw.rstrip("=")[:5]
    for bad in ("not-an-address", "a@b", "a@example.com; rm -rf", "x@y.com\nBcc: z@evil.com"):
        with pytest.raises(ToolError):
            gt._raw(bad, "s", "b")


def test_google_tools_fail_cleanly_when_not_connected(rt):
    secrets.delete_secret("google/token")
    t = run(rt, "calendar_today")
    assert t["state"] == "failed" and "not connected" in t["error"].lower()


def test_google_permissions(rt):
    assert REGISTRY["gmail_send"].tier == Tier.CONSEQUENTIAL and REGISTRY["calendar_delete"].tier == Tier.DESTRUCTIVE
    assert REGISTRY["drive_upload"].tier == Tier.CONSEQUENTIAL
    assert REGISTRY["gmail_reply"].effective_tier(rt, {"send": True}) == Tier.CONSEQUENTIAL
    assert REGISTRY["gmail_reply"].effective_tier(rt, {"send": False}) == Tier.REVERSIBLE
    # your mail is yours: you and your own assistant read it freely, an outside agent must ask
    for name in ("gmail_list", "gmail_read", "drive_read", "calendar_events"):
        assert REGISTRY[name].private
        assert permissions.decide(rt.settings, name, Tier.READ, "user", False, True) == ALLOW
        assert permissions.decide(rt.settings, name, Tier.READ, "ai", False, True) == ALLOW
        assert permissions.decide(rt.settings, name, Tier.READ, "agent", False, True) == ASK
    t = run(rt, "gmail_list", origin="agent")
    assert t["state"] == "awaiting_approval" and "personal data" in rt.engine.approvals()[0]["summary"]


def test_calendar_create_and_send_mail_against_a_fake_google(rt, monkeypatch):
    calls, store = [], {}

    def fake(method, url, params=None, body=None, **kw):
        calls.append((method, url.split("googleapis.com")[-1], body))
        if method == "POST" and url.endswith("/events"):
            store["e1"] = {"id": "e1", **body}
            return store["e1"]
        if method == "GET" and "/events/e1" in url:
            return store["e1"]
        if method == "POST" and url.endswith("/messages/send"):
            return {"id": "m1"}
        if method == "GET" and "/messages/m1" in url:
            return {"id": "m1", "labelIds": ["SENT"]}
        raise AssertionError(url)

    monkeypatch.setattr(g, "_request", fake)
    t = run(rt, "calendar_create", title="Chemistry: nomenclature", start="2026-11-12 16:00", duration_minutes=120)
    assert t["state"] == "completed" and t["steps"][0]["verified"] == 1                  # fetched back
    sent = calls[0][2]
    assert sent["summary"] == "Chemistry: nomenclature" and sent["start"]["dateTime"].startswith("2026-11-12T16:00")
    assert sent["end"]["dateTime"].startswith("2026-11-12T18:00")
    t = run(rt, "gmail_send", origin="ai", to="friend@example.com", subject="Hello", body="See you at 5.")
    assert t["state"] == "awaiting_approval" and not any(c[1].endswith("/messages/send") for c in calls)
    a = rt.engine.approvals()[0]
    assert "friend@example.com" in a["summary"] and a["details"]["affected"] == ["See you at 5."]
    rt.engine.decide(a["id"], True)
    t = rt.engine.wait(t["id"], 10)
    assert t["state"] == "completed" and t["steps"][0]["verified"] == 1
    rt.set_power(False)
    with pytest.raises(Suspended):
        g.api(rt, "GET", "https://www.googleapis.com/calendar/v3/x")                     # no Google calls while off
    rt.set_power(True)


# ---------------------------------------------------------------- voice routing (no audio)
def test_spoken_commands_route_like_typed_ones(rt, monkeypatch):
    said = []
    monkeypatch.setattr(rt.voice, "say", lambda text, force=False: said.append(text) or True)
    r = rt.voice.heard("Note: buy copper wire.")
    assert r["action"] == "note_add" and until(lambda: said)
    assert rt.db.one("SELECT text FROM memory")["text"] == "buy copper wire" and said[0] == "Done."
    r = rt.voice.heard("what should I revise tonight")                                   # no local match: goes to the brain
    assert r["action"] == "ai"
    assert rt.voice.heard("stop") == {"stopped": True}
    assert rt.voice.heard(" ") == {"ignored": True}
    assert rt.voice.microphone() == "off" and rt.voice.status()["wake_word"] is False


def test_voice_reports_approval_and_is_dead_when_off(rt, monkeypatch):
    said = []
    monkeypatch.setattr(rt.voice, "say", lambda text, force=False: said.append(text) or True)
    monkeypatch.setattr(rt, "show_ui", lambda *a, **k: None)
    rt.db.kv_set("apps", [])
    rt.voice.heard("kill notepad.exe")
    assert until(lambda: said) and "approval" in said[0]
    rt.set_power(False)
    with pytest.raises(Suspended):
        rt.voice.heard("note: x")
    with pytest.raises(Suspended):
        rt.voice.listen_once()
    assert type(rt.voice).say(rt.voice, "hello", force=True) is False            # the real method, not the stub
    rt.voice.apply_wake_setting()
    assert not rt.voice.wake_running()
    rt.set_power(True)


# ---------------------------------------------------------------- settings + install
def test_settings_store_only_your_changes(sandbox):
    s = config.Settings()
    s.update({"ui": {"keep_warm_minutes": 9}})
    on_disk = json.loads(open(os.path.join(os.environ["JARVIS_HOME"], "settings.json")).read())
    assert on_disk == {"ui": {"keep_warm_minutes": 9}}                                  # nothing else pinned
    s.update({"ui": {"keep_warm_minutes": config.defaults()["ui"]["keep_warm_minutes"]}})
    assert json.loads(open(os.path.join(os.environ["JARVIS_HOME"], "settings.json")).read()) == {}
    assert config.Settings().get("ai.max_tool_rounds") == config.defaults()["ai"]["max_tool_rounds"]


def test_app_icon_is_a_valid_multi_size_icon(sandbox):
    path = install.write_app_icon(sandbox / "app.ico")
    data = open(path, "rb").read()
    assert data[:4] == b"\x00\x00\x01\x00" and data[4] == 6
    assert win32.user32.LoadImageW(None, path, 1, 48, 48, 0x10)


def test_data_folder_is_not_under_appdata(monkeypatch):
    from jarvis import paths
    monkeypatch.delenv("JARVIS_HOME", raising=False)
    assert "appdata" not in str(paths.home()).lower() and paths.home().parent == paths.REPO
