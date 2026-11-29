"""Local API security, MCP bridge, and the AI gateway against a mock OpenAI-compatible provider."""
import http.client
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from conftest import ROOT, until
from jarvis import secrets
from jarvis.gateway import Gateway, GatewayError


def call(rt, method, path, body=None, token="ui", headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", rt.server.port, timeout=40)
    h = {"Host": f"127.0.0.1:{rt.server.port}"}
    tok = {"ui": rt.ui_token, "agent": rt.agent_token}.get(token, token)
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    h.update(headers or {})
    data = json.dumps(body).encode() if body is not None else None
    if data:
        h["Content-Type"] = "application/json"
    conn.request(method, path, body=data, headers=h)
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    try:
        return r.status, json.loads(raw) if raw else None
    except json.JSONDecodeError:
        return r.status, raw


def rpc(rt, method, params=None, token="agent", mid=1):
    return call(rt, "POST", "/mcp", {"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}, token)


# ---------------------------------------------------------------- API security
def test_authentication_and_origin_checks(rt):
    assert call(rt, "GET", "/api/status", token=None)[0] == 401
    assert call(rt, "GET", "/api/status", token="wrong-token")[0] == 401
    assert call(rt, "GET", "/api/status")[0] == 200
    assert call(rt, "GET", "/api/status", headers={"Host": "evil.example:80"})[0] == 403          # DNS rebinding
    assert call(rt, "GET", "/api/status", headers={"Origin": "https://evil.example"})[0] == 403    # browser CSRF
    assert call(rt, "GET", "/ui/../jarvis/core.py", token=None)[0] == 404                          # no traversal
    assert call(rt, "GET", "/ui/app.html", token=None)[0] == 200
    assert call(rt, "POST", "/api/tools/call", token="ui", headers={"Content-Length": "99999999"})[0] == 413


def test_agent_token_cannot_approve_configure_or_power(rt, counters):
    s, t = call(rt, "POST", "/api/tools/call", {"tool": "t_conseq", "args": {}, "wait": 5}, "agent")
    assert s == 200 and t["state"] == "awaiting_approval"
    aid = rt.engine.approvals()[0]["id"]
    assert call(rt, "POST", f"/api/approvals/{aid}", {"decision": "approve"}, "agent")[0] == 403
    assert call(rt, "GET", "/api/approvals", token="agent")[0] == 403
    assert call(rt, "POST", "/api/settings", {"patch": {"permissions": {"policy": {"agent": ["allow"] * 4}}}}, "agent")[0] == 403
    assert call(rt, "POST", "/api/power", {"state": "active"}, "agent")[0] == 403
    assert call(rt, "GET", "/api/bridge", token="agent")[0] == 403
    assert call(rt, "GET", "/api/events", token="agent")[0] == 403
    assert call(rt, "POST", f"/api/tasks/{t['id']}/resume", {}, "agent")[0] == 403
    assert call(rt, "POST", "/api/tools/call", {"tool": "clipboard_get", "args": {}}, "agent")[0] == 404
    assert counters["conseq"]["n"] == 0
    assert call(rt, "POST", f"/api/approvals/{aid}", {"decision": "approve"}, "ui")[0] == 200
    assert until(lambda: counters["conseq"]["n"] == 1)


def test_bridge_closes_when_switched_off(rt):
    assert rpc(rt, "tools/list")[0] == 200
    assert call(rt, "POST", "/api/power", {"state": "suspended"})[0] == 200
    assert rpc(rt, "tools/list")[0] == 503
    assert call(rt, "POST", "/api/tools/call", {"tool": "note_add", "args": {"text": "x"}}, "agent")[0] == 503
    assert call(rt, "GET", "/api/status", token="agent")[0] == 503
    assert call(rt, "POST", "/api/execute", {"action": {"type": "tool", "tool": "note_add", "args": {"text": "x"}}})[0] == 503
    assert rt.db.one("SELECT COUNT(*) n FROM memory")["n"] == 0
    s, st = call(rt, "GET", "/api/status")                                # the UI can still see state…
    assert s == 200 and st["power"] == "suspended" and st["bridge"]["open"] is False
    assert call(rt, "POST", "/api/power", {"state": "active"})[0] == 200  # …and switch back on
    assert rpc(rt, "ping")[0] == 200


def test_rate_limit(rt):
    rt.server.agent_limit.tokens = 2
    codes = [call(rt, "GET", "/api/status", token="agent")[0] for _ in range(4)]
    assert codes.count(429) >= 1 and codes[0] == 200


# ---------------------------------------------------------------- MCP
def test_mcp_handshake_and_tool_catalogue(rt):
    s, r = rpc(rt, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
    assert s == 200 and r["result"]["serverInfo"]["name"] == "jarvis" and r["result"]["protocolVersion"] == "2025-06-18"
    assert call(rt, "POST", "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"}, "agent")[0] == 202
    names = {t["name"] for t in rpc(rt, "tools/list")[1]["result"]["tools"]}
    assert {"file_search", "project_run", "system_diagnose", "task_wait", "workflow_run"} <= names
    assert not ({"clipboard_get", "approval", "t_sleep"} & names)         # not for agents
    assert rpc(rt, "nope/nope")[1]["error"]["code"] == -32601
    assert call(rt, "POST", "/mcp", {"not": "jsonrpc"}, "agent")[1]["error"]["code"] == -32600
    assert rpc(rt, "tools/list", token=None)[0] == 401


def test_mcp_tool_call_returns_real_verified_result(rt):
    (rt.sandbox / "spec.md").write_text("# robot arm spec")
    rt.index.refresh()
    s, r = rpc(rt, "tools/call", {"name": "file_search", "arguments": {"query": "spec"}})
    body = json.loads(r["result"]["content"][0]["text"])
    assert r["result"]["isError"] is False and body["status"] == "completed" and body["verified"] is True
    assert body["output"]["results"][0]["name"] == "spec.md"
    s, r = rpc(rt, "tools/call", {"name": "file_read", "arguments": {"path": str(rt.sandbox / "spec.md")}})
    assert "robot arm" in json.loads(r["result"]["content"][0]["text"])["output"]["content"]
    r = rpc(rt, "tools/call", {"name": "file_search", "arguments": {"bogus": 1}})[1]["result"]
    assert r["isError"] is True


def test_mcp_consequential_call_waits_for_the_user(rt, counters):
    s, r = rpc(rt, "tools/call", {"name": "t_conseq", "arguments": {"tag": "from-claude"}})
    body = json.loads(r["result"]["content"][0]["text"])
    assert body["status"] == "awaiting_approval" and counters["conseq"]["n"] == 0
    threading.Timer(0.5, lambda: rt.engine.decide(rt.engine.approvals()[0]["id"], True)).start()
    s, r = rpc(rt, "tools/call", {"name": "task_wait", "arguments": {"task_id": body["task_id"], "timeout_s": 10}})
    done = json.loads(r["result"]["content"][0]["text"])
    assert done["status"] == "completed" and done["output"]["tag"] == "from-claude" and counters["conseq"]["n"] == 1
    s, r = rpc(rt, "tools/call", {"name": "t_conseq", "arguments": {}})          # and a refusal is final
    tid = json.loads(r["result"]["content"][0]["text"])["task_id"]
    rt.engine.decide(rt.engine.approvals()[0]["id"], False)
    r = rpc(rt, "tools/call", {"name": "task_status", "arguments": {"task_id": tid}})[1]["result"]
    assert r["isError"] is True and "Do not retry" in r["content"][0]["text"] and counters["conseq"]["n"] == 1


def test_mcp_stdio_shim_end_to_end(rt):
    secrets.set_secret("bridge/agent-token", rt.agent_token)
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    p = subprocess.Popen([sys.executable, "-m", "jarvis", "mcp"], cwd=str(ROOT), env=env, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        def ask(msg):
            p.stdin.write((json.dumps(msg) + "\n").encode())
            p.stdin.flush()
            return json.loads(p.stdout.readline())
        r = ask({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        assert r["result"]["serverInfo"]["name"] == "jarvis"
        p.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        r = ask({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "note_add", "arguments": {"text": "via stdio"}}})
        assert json.loads(r["result"]["content"][0]["text"])["status"] == "completed"
        assert rt.db.one("SELECT text FROM memory")["text"] == "via stdio"
        rt.set_power(False)
        r = ask({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        assert "switched off" in r["error"]["message"]
        rt.set_power(True)
    finally:
        p.stdin.close()
        p.wait(10)


# ---------------------------------------------------------------- AI gateway (mock provider)
class MockProvider:
    """Scriptable OpenAI-compatible endpoint. script = list of behaviours consumed per request."""

    def __init__(self):
        self.script, self.requests = [], []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                body = json.dumps({"data": [{"id": "whisper-large"}, {"id": "acme/gpt-oss-120b"}, {"id": "tiny-8b"}]}).encode()
                self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(req)
                step = outer.script.pop(0) if outer.script else {"text": "ok"}
                if "status" in step:
                    body = json.dumps({"error": {"message": step.get("message", "err")}}).encode()
                    self.send_response(step["status"])
                    if step.get("retry_after"):
                        self.send_header("retry-after", str(step["retry_after"]))
                    self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
                    return
                self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
                chunks = []
                if "tool" in step:
                    name, args = step["tool"]
                    a = json.dumps(args)
                    chunks.append({"tool_calls": [{"index": 0, "id": "c1", "function": {"name": name, "arguments": a[:5]}}]})
                    chunks.append({"tool_calls": [{"index": 0, "function": {"arguments": a[5:]}}]})
                for piece in step.get("text", "").split(" ") if step.get("text") else []:
                    chunks.append({"content": piece + " "})
                for c in chunks:
                    self.wfile.write(f"data: {json.dumps({'choices': [{'delta': c}]})}\n\n".encode()); self.wfile.flush()
                    time.sleep(step.get("slow", 0))
                self.wfile.write(b"data: [DONE]\n\n")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


@pytest.fixture
def ai(rt):
    a, b = MockProvider(), MockProvider()
    rt.settings.update({"ai": {"order": ["one", "two"], "request_timeout_s": 5, "providers": {
        "one": {"base_url": a.url, "fast": "m-fast", "strong": "m-strong"},
        "two": {"base_url": b.url, "fast": "n-fast", "strong": "n-strong"}}}})
    secrets.set_secret("ai/one", "k1"), secrets.set_secret("ai/two", "k2")
    yield a, b
    a.close(), b.close()
    secrets.delete_secret("ai/one"), secrets.delete_secret("ai/two")


def test_streaming_and_usage(rt, ai):
    a, _ = ai
    a.script = [{"text": "hello from the cloud"}]
    seen = []
    r = rt.gateway.chat([{"role": "user", "content": "hi"}], on_delta=seen.append)
    assert r["content"].strip() == "hello from the cloud" and r["provider"] == "one" and r["model"] == "m-fast"
    assert len(seen) == 4 and a.requests[0]["stream"] is True
    assert rt.db.one("SELECT ok, provider FROM usage") == {"ok": 1, "provider": "one"}


def test_rate_limit_falls_back_and_cools_down(rt, ai):
    a, b = ai
    a.script = [{"status": 429, "retry_after": 120}]
    b.script = [{"text": "from two"}, {"text": "again two"}]
    assert rt.gateway.chat([{"role": "user", "content": "x"}])["provider"] == "two"
    assert rt.gateway.chat([{"role": "user", "content": "x"}])["provider"] == "two"
    assert len(a.requests) == 1                                   # provider one is left alone while cooling down
    assert rt.gateway.status()[0]["cooling_down_s"] > 60


def test_strong_model_rate_limit_tries_the_fast_model_first(rt, ai):
    a, b = ai
    a.script = [{"status": 429, "retry_after": 60}, {"text": "light model answered"}]
    r = rt.gateway.chat([{"role": "user", "content": "x"}], tier="strong")
    assert r["provider"] == "one" and r["model"] == "m-fast" and b.requests == []
    assert [q["model"] for q in a.requests] == ["m-strong", "m-fast"]


def test_ai_sends_only_relevant_tool_groups(rt):
    from jarvis.agent import tool_schemas
    every = {t["function"]["name"] for t in tool_schemas("zzz")}
    files = {t["function"]["name"] for t in tool_schemas("find my physics pdf")}
    assert "file_search" in files and "system_gpu" not in files and len(files) < len(every)
    assert {t["function"]["name"] for t in tool_schemas("x", {"system"})} >= {"system_overview", "system_diagnose"}


def test_overloaded_model_is_skipped_for_a_while(rt, ai):
    a, b = ai
    a.script = [{"status": 503, "message": "This model is currently experiencing high demand."}, {"text": "light model"},
                {"text": "light again"}]
    r = rt.gateway.chat([{"role": "user", "content": "x"}], tier="strong")
    assert r["provider"] == "one" and r["model"] == "m-fast"
    assert [q["model"] for q in a.requests] == ["m-strong", "m-fast"]
    r = rt.gateway.chat([{"role": "user", "content": "x"}], tier="strong")          # next round: no time wasted
    assert r["model"] == "m-fast" and [q["model"] for q in a.requests][-1] == "m-fast" and len(a.requests) == 3


def test_server_error_retries_once_then_falls_back(rt, ai):
    a, b = ai
    a.script = [{"status": 500}, {"status": 503}]
    b.script = [{"text": "rescued"}]
    assert rt.gateway.chat([{"role": "user", "content": "x"}])["content"].strip() == "rescued"
    assert len(a.requests) == 2


def test_retired_model_is_replaced_automatically(rt, ai):
    a, _ = ai
    a.script = [{"status": 404, "message": "The model `m-strong` does not exist"}, {"text": "healed"}]
    r = rt.gateway.chat([{"role": "user", "content": "x"}], tier="strong")
    assert r["model"] == "acme/gpt-oss-120b" and rt.settings.get("ai.providers.one.strong") == "acme/gpt-oss-120b"
    assert Gateway.pick_model(["whisper-1", "text-embedding-3"], "fast") is None


def test_all_providers_failing_is_reported_not_hidden(rt, ai):
    a, b = ai
    a.script = [{"status": 401, "message": "bad key"}]
    b.script = [{"status": 500}, {"status": 500}]
    with pytest.raises(GatewayError) as e:
        rt.gateway.chat([{"role": "user", "content": "x"}])
    assert "key rejected" in str(e.value) and "HTTP 500" in str(e.value)
    secrets.delete_secret("ai/one"), secrets.delete_secret("ai/two")
    with pytest.raises(GatewayError) as e:
        Gateway(rt).chat([{"role": "user", "content": "x"}])
    assert "No AI provider has an API key" in str(e.value)


def test_no_network_while_off(rt, ai):
    a, _ = ai
    rt.set_power(False)
    with pytest.raises(Exception):
        rt.gateway.chat([{"role": "user", "content": "x"}])
    assert a.requests == []
    rt.set_power(True)


def test_ai_tool_loop_executes_through_the_engine(rt, ai):
    a, _ = ai
    a.script = [{"tool": ("note_add", {"text": "from the model"})}, {"text": "Saved your note."}]
    t = rt.engine.wait(rt.ask_ai("remember this")["id"], 15)
    assert t["state"] == "completed" and t["result"]["answer"] == "Saved your note." and t["result"]["tools_used"] == ["note_add"]
    assert rt.db.one("SELECT text FROM memory")["text"] == "from the model"
    tool_msg = a.requests[1]["messages"][-1]
    assert tool_msg["role"] == "tool" and json.loads(tool_msg["content"])["verified"] is True
    assert rt.db.one("SELECT origin, outcome FROM audit WHERE tool='note_add'") == {"origin": "ai", "outcome": "ok"}


def test_ai_cannot_bypass_approval(rt, ai, counters):
    a, _ = ai
    a.script = [{"tool": ("t_conseq", {"tag": "ai"})}, {"text": "The user declined."}]
    task = rt.ask_ai("do the risky thing")
    assert until(lambda: rt.engine.approvals())
    assert counters["conseq"]["n"] == 0 and rt.engine.get(task["id"])["state"] == "awaiting_approval"
    rt.engine.decide(rt.engine.approvals()[0]["id"], False)
    t = rt.engine.wait(task["id"], 15, terminal=True)
    assert t["state"] == "completed" and counters["conseq"]["n"] == 0
    assert "did not approve" in a.requests[1]["messages"][-1]["content"]


def test_ai_task_can_be_cancelled_mid_stream(rt, ai):
    a, _ = ai
    a.script = [{"text": "word " * 200, "slow": 0.05}]
    task = rt.ask_ai("talk for a while")
    assert until(lambda: rt.engine.get(task["id"])["state"] == "executing")
    time.sleep(0.4)
    rt.engine.cancel(task["id"])
    assert rt.engine.wait(task["id"], 10)["state"] == "cancelled"


def test_ai_failure_surfaces_as_failed_task(rt, ai):
    a, b = ai
    a.script, b.script = [{"status": 401}], [{"status": 401}]
    t = rt.engine.wait(rt.ask_ai("hello")["id"], 15)
    assert t["state"] == "failed" and "All AI providers failed" in t["error"]
