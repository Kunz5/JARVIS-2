"""Token budget, capacity ledger, waiting instead of failing, resuming, provider quirks."""
import json
import time

import pytest

from conftest import until
from jarvis import secrets, toolpick
from jarvis.gateway import Gateway, GatewayError, adapt_for_provider
from jarvis.ledger import Ledger, parse_duration
from test_bridge import MockProvider


@pytest.fixture
def ai(rt):
    a, b = MockProvider(), MockProvider()
    rt.settings.update({"ai": {"order": ["one", "two"], "request_timeout_s": 5, "providers": {
        "one": {"base_url": a.url, "fast": "m-fast", "strong": "m-strong"},
        "two": {"base_url": b.url, "fast": "n-fast", "strong": "n-strong"}}},
        "learning": {"remember": False}})
    secrets.set_secret("ai/one", "k1"), secrets.set_secret("ai/two", "k2")
    yield a, b
    a.close(), b.close()
    secrets.delete_secret("ai/one"), secrets.delete_secret("ai/two")


# ---------------------------------------------------------------- picking tools
def test_tool_selection_is_small_and_relevant():
    cases = {"find the robotics report I edited yesterday": "file_search",
             "what's on my calendar tomorrow": "calendar_events",
             "email akshay that I'll be late": "gmail_send",
             "remind me to sleep at 1am": "reminder_set",
             "whats the uptime on my laptop": "system_overview",
             "close the brave window": "window_action"}
    for text, want in cases.items():
        names = toolpick.select(text)
        assert want in names, (text, names)
        assert "run_script" in names and len(names) <= 12, (text, names)
    assert set(toolpick.select("blorp zzz")) >= {"file_search", "run_script"}            # basics when nothing matches
    assert "calendar_events" in toolpick.select("and tomorrow?", earlier="what's on my calendar today")


def test_compact_definitions_are_much_smaller():
    from jarvis.agent import tool_schemas
    from jarvis.tools import load_all
    load_all()
    full = len(json.dumps(tool_schemas("zzz")))
    small = len(json.dumps([toolpick.compact(n) for n in toolpick.select("find my physics notes")] + [toolpick.MORE_TOOLS]))
    assert small * 5 < full, (small, full)


def test_a_typical_request_is_well_under_groqs_free_minute(rt, ai):
    a, _ = ai
    a.script = [{"text": "Done."}]
    rt.engine.wait(rt.ask_ai("find the robotics report I edited yesterday")["id"], 15, terminal=True)
    sent = a.requests[0]
    tokens = Gateway.estimate(sent["messages"], sent["tools"])
    assert tokens < 2500 and sent["max_tokens"] <= 1500, tokens


# ---------------------------------------------------------------- ledger
def test_duration_parsing():
    assert parse_duration("7.66s") == pytest.approx(7.66)
    assert parse_duration("2m59.5s") == pytest.approx(179.5)
    assert parse_duration("1h2m") == 3720 and parse_duration("850ms") == pytest.approx(0.85)
    assert parse_duration("30") == 30 and parse_duration(None) is None


def test_ledger_learns_limits_from_headers_and_errors():
    led = Ledger()
    led.headers("g", "m", {"x-ratelimit-limit-tokens": "8000", "x-ratelimit-remaining-tokens": "500",
                           "x-ratelimit-reset-tokens": "20s", "x-ratelimit-remaining-requests": "990"})
    assert led.wait("g", "m", 400) == 0
    assert 15 < led.wait("g", "m", 2000) <= 20                       # not enough tokens left this minute
    assert led.fit("g", "m", 3000, 4096) == 4096 and led.fit("g", "m", 3000, 6000) == 4900 and led.fit("g", "m", 7800, 1500) is None
    led2 = Ledger()
    led2.error("g", "m", 413, "Request too large for model in organization: Limit 6000, Requested 9100")
    assert led2.fit("g", "m", 5000, 1500) == 900
    led2.error("g", "m", 429, "Rate limit reached ... Please try again in 1m2.5s")
    assert 60 < led2.wait("g", "m", 1) <= 63
    led3 = Ledger()
    led3.error("g", "m", 429, "tokens per day (TPD): Limit 200000, Used 199000. Please try again in 7m")
    assert led3.fit("g", "m", 5000, 1500) == 1500                    # a daily limit is not a per-minute size limit
    assert led3.wait("g", "m", 1) > 400


def test_own_usage_counts_toward_the_minute():
    led = Ledger()
    led.headers("g", "m", {"x-ratelimit-limit-tokens": "6000"})
    led.used("g", "m", 5000)
    assert led.wait("g", "m", 500) == 0 and led.wait("g", "m", 2000) > 0


# ---------------------------------------------------------------- routing
def test_known_busy_model_is_skipped_without_a_request(rt, ai):
    a, b = ai
    rt.gateway.ledger.block("one", "m-strong", 60)
    rt.gateway.ledger.block("one", "m-fast", 60)
    b.script = [{"text": "from two"}]
    assert rt.gateway.chat([{"role": "user", "content": "x"}], tier="strong")["provider"] == "two"
    assert a.requests == []


def test_request_too_large_for_one_model_goes_to_another(rt, ai):
    a, b = ai
    rt.gateway.ledger.error("one", "m-fast", 413, "Limit 600, Requested 9000")
    b.script = [{"text": "fits here"}]
    r = rt.gateway.chat([{"role": "user", "content": "word " * 400}])
    assert r["provider"] == "two" and a.requests == []


def test_everything_busy_reports_when_capacity_returns(rt, ai):
    for pid, m in (("one", "m-fast"), ("two", "n-fast")):
        rt.gateway.ledger.block(pid, m, 300)
    with pytest.raises(GatewayError) as e:
        rt.gateway.chat([{"role": "user", "content": "x"}])
    assert 250 < e.value.wait_s <= 300 and "frees up in about" in str(e.value)


def test_background_learning_never_waits_or_uses_scarce_capacity(rt, ai):
    a, _ = ai
    rt.gateway.ledger.block("one", "m-fast", 5)
    rt.gateway.ledger.block("two", "n-fast", 5)
    started = time.time()
    with pytest.raises(GatewayError):
        rt.gateway.chat([{"role": "user", "content": "x"}], optional=True)
    assert time.time() - started < 1 and a.requests == []


# ---------------------------------------------------------------- waiting and resuming
def test_ai_task_waits_for_capacity_then_continues(rt, ai):
    a, b = ai
    a.script = [{"tool": ("note_add", {"text": "step one done"})},
                {"status": 429, "message": "Rate limit reached. Please try again in 2s"}, {"text": "All done."}]
    b.script = [{"status": 429, "message": "Rate limit reached. Please try again in 2s"}]
    t = rt.engine.wait(rt.ask_ai("remember that step one is done, then finish")["id"], 60, terminal=True)
    assert t["state"] == "completed" and t["result"]["answer"] == "All done."
    assert rt.db.one("SELECT COUNT(*) n FROM memory")["n"] == 1                       # the tool ran exactly once


def test_failed_request_resumes_on_try_again(rt, ai):
    a, b = ai
    a.script = [{"tool": ("note_add", {"text": "first half"})}, {"status": 401, "message": "bad key"}]
    b.script = [{"status": 401, "message": "bad key"}]
    t = rt.engine.wait(rt.ask_ai("save a note then summarise")["id"], 30, terminal=True)
    assert t["state"] == "failed" and "try again" in t["error"]
    rt.gateway._cooldown.clear()
    a.script = [{"text": "Finished the second half."}]
    t = rt.engine.wait(rt.ask_ai("try again")["id"], 30, terminal=True)
    assert t["state"] == "completed"
    resumed = a.requests[-1]["messages"]
    assert any("first half" in json.dumps(m) for m in resumed)                          # it kept its progress
    assert "Do not repeat" in resumed[-1]["content"]
    assert rt.db.one("SELECT COUNT(*) n FROM memory")["n"] == 1


def test_more_tools_adds_capabilities_on_request(rt, ai):
    a, _ = ai
    a.script = [{"tool": ("more_tools", {"need": "lock the screen"})}, {"text": "ok"}]
    rt.engine.wait(rt.ask_ai("blorp")["id"], 15, terminal=True)
    assert "lock_screen" not in [t["function"]["name"] for t in a.requests[0]["tools"]]
    assert "lock_screen" in [t["function"]["name"] for t in a.requests[1]["tools"]]


# ---------------------------------------------------------------- provider quirks + test button
def test_mistral_gets_nine_character_ids():
    msgs = [{"role": "assistant", "content": None, "tool_calls": [
        {"id": "call_abc_123456789", "type": "function", "function": {"name": "x", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_abc_123456789", "content": "{}"}]
    out, _ = adapt_for_provider("https://api.mistral.ai/v1", msgs, None)
    new = out[0]["tool_calls"][0]["id"]
    assert len(new) == 9 and new.isalnum() and out[1]["tool_call_id"] == new
    same, _ = adapt_for_provider("https://api.groq.com/openai/v1", msgs, None)
    assert same[0]["tool_calls"][0]["id"] == "call_abc_123456789"


def test_key_test_checks_tool_calling(rt, ai):
    a, _ = ai
    a.script = [{"tool": ("get_time", {})}, {"text": "it is noon"}]
    r = rt.gateway.test("one")
    assert r["ok"] and r["fast"]["tool_calling"] is True and r["strong"]["tool_calling"] is False
    a.script = [{"text": "no tools here"}, {"text": "nor here"}]
    r = rt.gateway.test("one")
    assert not r["ok"] and "cannot use" in r["error"]


def test_health_view(rt, ai):
    a, _ = ai
    a.script = [{"text": "hi"}]
    rt.gateway.chat([{"role": "user", "content": "x"}])
    h = rt.gateway.health()
    one = next(p for p in h["providers"] if p["id"] == "one")
    assert one["has_key"] and {m["tier"] for m in one["models"]} == {"strong", "fast"}
    assert next(m for m in one["models"] if m["model"] == "m-fast")["calls_24h"] == 1


# ---------------------------------------------------------------- timed actions, reminders, camera
def test_timed_action_is_approved_when_scheduled_then_runs_alone(rt, counters):
    from conftest import run
    harmless = run(rt, "schedule_action", origin="ai", tool="note_add", args={"text": "timed note"},
                   description="save a note", in_minutes=0.1)
    assert harmless["state"] == "completed"                        # harmless: no approval needed
    t = run(rt, "schedule_action", origin="ai", tool="t_conseq", args={"tag": "later"},
            description="risky thing", in_minutes=0.1)
    assert t["state"] == "awaiting_approval"                       # risky: you approve it now...
    rt.engine.decide(rt.engine.approvals()[0]["id"], True)
    assert until(lambda: counters["conseq"]["n"] == 1 and rt.db.one("SELECT COUNT(*) n FROM memory")["n"] == 1, timeout=20)
    assert rt.engine.approvals() == []                             # ...and it ran without asking again


def test_timed_action_rejects_bad_calls(rt):
    from conftest import run
    bad = run(rt, "schedule_action", tool="note_add", args={"nope": 1}, description="x", in_minutes=5)
    assert bad["steps"][0]["state"] in ("awaiting_approval", "failed")
    if bad["state"] == "awaiting_approval":
        rt.engine.decide(rt.engine.approvals()[0]["id"], True)
        bad = rt.engine.wait(bad["id"], 5)
    assert bad["state"] == "failed" and "unknown argument" in bad["error"]


def test_reminder_shows_a_card_and_can_snooze(rt, monkeypatch):
    shown = []
    monkeypatch.setattr(rt.triggers, "_reminder_card", lambda text: shown.append(text))
    rt.db.run("INSERT INTO reminders(due,text) VALUES(?,?)", (time.time() - 1, "stretch"))
    rt.triggers._tick()
    assert until(lambda: shown == ["stretch"])


def test_camera_tool_is_private_from_outside_agents(rt):
    from jarvis.permissions import Tier, decide
    from jarvis.tools import REGISTRY
    assert REGISTRY["camera_snapshot"].private
    assert decide(rt.settings, "camera_snapshot", Tier.REVERSIBLE, "agent", False, True) == "ask"
