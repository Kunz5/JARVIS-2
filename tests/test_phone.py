"""Telegram phone bridge (fake Telegram, no network) and PDF combining."""
import pytest

from conftest import run, until


@pytest.fixture
def phone(rt, monkeypatch):
    sent, calls = [], []
    tg = rt.telegram
    monkeypatch.setattr(tg, "token", lambda: "TOKEN")

    def fake_call(method, token=None, http_timeout=20, **params):
        calls.append((method, params))
        if method == "sendMessage":
            sent.append(params)
        if method == "getUpdates":
            import time
            time.sleep(0.2)
            return []
        return {"username": "jarvis_test_bot"} if method == "getMe" else True
    monkeypatch.setattr(tg, "_call", fake_call)
    tg.pair_code = "123456"
    return tg, sent, calls


def msg(sender, text, chat_type="private"):
    return {"update_id": 1, "message": {"chat": {"id": sender, "type": chat_type}, "from": {"id": sender}, "text": text}}


def test_only_the_paired_account_is_obeyed(rt, phone, monkeypatch):
    tg, sent, _ = phone
    asked = []
    monkeypatch.setattr(rt, "ask_ai", lambda text, context_tool=None, title=None: asked.append(text) or {"id": "x"})
    monkeypatch.setattr(tg, "_reply", lambda tid: None)
    tg._handle(msg(999, "find my files"))                 # stranger before pairing
    tg._handle(msg(999, "000000"))                        # wrong code
    assert tg.chat_id() is None and sent == [] and asked == []
    tg._handle(msg(42, "/start 123456"))                  # right code
    assert tg.chat_id() == 42 and "Paired" in sent[-1]["text"]
    tg._handle(msg(999, "find my files"))                 # stranger after pairing: silence
    assert asked == []
    tg._handle(msg(42, "find my certificates"))
    assert asked and asked[0].startswith("find my certificates") and "send_to_phone" in asked[0]


def test_phone_gets_approval_buttons_and_can_approve(rt, phone, counters):
    tg, sent, calls = phone
    rt.settings.update({"telegram": {"chat_id": 42}})
    t = run(rt, "t_conseq")
    tg.tasks[t["id"]] = 42
    a = rt.engine.approvals()[0]
    tg._on_event("approval", {"id": a["id"], "state": "pending", "task_id": t["id"], "summary": "risky"})
    assert until(lambda: any("reply_markup" in s and s["reply_markup"] for s in sent))
    tg._handle({"update_id": 2, "callback_query": {"id": "cq", "from": {"id": 42}, "data": f"ap:{a['id']}:y"}})
    assert until(lambda: counters["conseq"]["n"] == 1)
    tg._handle({"update_id": 3, "callback_query": {"id": "cq2", "from": {"id": 999}, "data": f"ap:{a['id']}:y"}})
    assert counters["conseq"]["n"] == 1                   # a stranger's button press does nothing


def test_bridge_stops_with_the_master_switch(rt, phone):
    tg, _, _ = phone
    rt.settings.update({"telegram": {"chat_id": 42}})
    tg.start()
    assert until(tg.running)
    rt.set_power(False)
    assert until(lambda: not tg.running(), timeout=5)
    rt.set_power(True)
    tg.stop()


def test_pdf_merge_combines_in_order(rt):
    from pypdf import PdfReader, PdfWriter
    paths = []
    for i, n in enumerate((1, 2, 3)):
        w = PdfWriter()
        for _ in range(n):
            w.add_blank_page(width=100 + i, height=100)
        p = rt.sandbox / f"cert{i}.pdf"
        with open(p, "wb") as f:
            w.write(f)
        paths.append(str(p))
    (rt.sandbox / "broken.pdf").write_text("not a pdf")
    t = run(rt, "pdf_merge", paths=paths + [str(rt.sandbox / "broken.pdf")], output=str(rt.sandbox / "all certificates"))
    out = t["steps"][0]["output"]
    assert t["state"] == "completed" and t["steps"][0]["verified"] == 1 and out["pages"] == 6
    assert len(out["skipped"]) == 1 and out["saved_to"].endswith("all certificates.pdf")
    widths = [float(pg.mediabox.width) for pg in PdfReader(out["saved_to"]).pages]
    assert widths == [100, 101, 101, 102, 102, 102]


def test_send_to_phone_needs_a_paired_phone_and_is_private(rt):
    from jarvis.tools import REGISTRY
    assert REGISTRY["send_to_phone"].private
    (rt.sandbox / "a.txt").write_text("x")
    t = run(rt, "send_to_phone", path=str(rt.sandbox / "a.txt"))
    assert t["state"] == "failed" and "paired" in t["error"]
