"""Local API: loopback-only HTTP for the UI, the CLI and external agents (REST + MCP + SSE).

Security model
  * Binds 127.0.0.1 only; rejects non-loopback peers, foreign Host headers (DNS rebinding) and
    foreign Origins (a web page cannot drive JARVIS from the browser).
  * Two bearer tokens. `ui` (random per run) can do everything. `agent` (in Credential Manager)
    can call tools and manage its tasks, but can never approve, change settings, or power on.
  * While SUSPENDED the bridge is closed: agent calls get 503, and the UI can only read state
    and flip the switch.
"""
from __future__ import annotations

import hmac
import json
import logging
import mimetypes
import queue
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from . import mcp, paths, secrets
from .gateway import GatewayError, key_name
from .power import Suspended
from .tools import REGISTRY, ToolError
from .workflows import WorkflowError

log = logging.getLogger("jarvis.server")
MAX_BODY = 2_000_000


class HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class _RateLimit:
    def __init__(self, per_minute: int):
        self.capacity = per_minute
        self.tokens = float(per_minute)
        self.stamp = time.time()
        self.lock = threading.Lock()

    def take(self) -> bool:
        with self.lock:
            now = time.time()
            self.tokens = min(self.capacity, self.tokens + (now - self.stamp) * self.capacity / 60)
            self.stamp = now
            if self.tokens < 1:
                return False
            self.tokens -= 1
            return True


class ApiServer:
    def __init__(self, rt: Any):
        self.rt = rt
        self.port = int(rt.settings.get("api.port", 47800))
        self.agent_limit = _RateLimit(240)
        self._routes: list[tuple[str, re.Pattern, str, bool, Callable]] = []
        self._register()
        handler = self._make_handler()
        last: OSError | None = None
        for port in range(self.port, self.port + 10):
            try:
                self.httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
                self.port = port
                break
            except OSError as e:
                last = e
        else:
            raise RuntimeError(f"no free local port near {self.port}: {last}")
        self.httpd.daemon_threads = True
        # A client dropping its connection is routine (a window closing); don't print tracebacks for it.
        self.httpd.handle_error = lambda request, client_address: log.debug("client %s disconnected", client_address)
        (paths.home() / "port").write_text(str(self.port), "utf-8")
        self._thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 2.0},
                                        name="api", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    # ------------------------------------------------------------------ routing
    def route(self, method: str, pattern: str, role: str = "ui", when_off: bool = False) -> Callable:
        def deco(fn: Callable) -> Callable:
            self._routes.append((method, re.compile("^" + pattern + "$"), role, when_off, fn))
            return fn
        return deco

    def _register(self) -> None:
        rt, R = self.rt, self.route

        @R("GET", "/api/status", "any", True)
        def status(q, body, role):
            s = rt.status()
            if role == "agent":
                return {"power": s["power"], "version": s["version"], "tasks": s["tasks"]}
            return s

        @R("POST", "/api/power", "ui", True)
        def set_power(q, body, role):
            want = body.get("state")
            if want not in ("active", "suspended"):
                raise HttpError(400, "state must be active or suspended")
            rt.set_power(want == "active")
            return {"power": rt.power.state}

        @R("POST", "/api/quit", "ui", True)
        def quit_(q, body, role):
            threading.Timer(0.2, rt.request_quit).start()
            return {"quitting": True}

        @R("POST", "/api/ui/show", "ui", True)
        def ui_show(q, body, role):
            rt.show_ui(body.get("window", "main"), body.get("page"))
            return {"ok": True}

        @R("GET", "/api/suggest", "ui", True)
        def suggest(q, body, role):
            return {"items": rt.router.suggest(q.get("q", ""))}

        @R("POST", "/api/execute", "ui", True)
        def execute(q, body, role):
            action = body.get("action")
            if not isinstance(action, dict):
                raise HttpError(400, "action required")
            return rt.router.execute(action, str(body.get("text", "")))

        @R("GET", "/api/tasks", "any", True)
        def tasks(q, body, role):
            states = q["state"].split(",") if q.get("state") else None
            return {"tasks": rt.engine.list(int(q.get("limit", 50)), states)}

        @R("GET", "/api/tasks/([0-9a-f]{12})", "any", True)
        def task(q, body, role, tid):
            wait = min(float(q.get("wait", 0)), 50.0)
            t = rt.engine.wait(tid, wait, terminal=bool(q.get("terminal"))) if wait else rt.engine.get(tid)
            if not t:
                raise HttpError(404, "no such task")
            return t

        @R("POST", "/api/tasks/([0-9a-f]{12})/(cancel|pause|resume)", "any", True)
        def task_ctl(q, body, role, tid, verb):
            if verb == "resume" and role != "ui":
                raise HttpError(403, "only the user can resume a task")
            t = getattr(rt.engine, verb)(tid)
            if not t:
                raise HttpError(404, "no such task")
            return t

        @R("GET", "/api/approvals", "ui", True)
        def approvals(q, body, role):
            return {"approvals": rt.engine.approvals()}

        @R("POST", "/api/approvals/([0-9a-f]{12})", "ui", True)
        def approve(q, body, role, aid):
            if body.get("decision") not in ("approve", "deny"):
                raise HttpError(400, "decision must be approve or deny")
            return rt.engine.decide(aid, body["decision"] == "approve")

        @R("GET", "/api/tools", "any")
        def tools_(q, body, role):
            return {"tools": [{"name": t.name, "description": t.description, "group": t.group, "tier": int(t.tier),
                               "parameters": t.schema()} for t in REGISTRY.values() if role == "ui" or t.agent]}

        @R("POST", "/api/tools/call", "any")
        def tool_call(q, body, role):
            name = body.get("tool")
            t = REGISTRY.get(name)
            if t is None or (role == "agent" and not t.agent):
                raise HttpError(404, f"unknown tool '{name}'")
            task_ = rt.engine.run_tool(name, body.get("args") or {}, "agent" if role == "agent" else "user",
                                       idem_key=body.get("idempotency_key"))
            wait = min(float(body.get("wait", 0)), 50.0)
            return rt.engine.wait(task_["id"], wait) if wait else task_

        @R("GET", "/api/workflows", "any", True)
        def wf_list(q, body, role):
            return {"workflows": [{k: w[k] for k in ("name", "slug", "description", "trusted", "inputs", "triggers", "steps", "path")}
                                  for w in rt.workflow_list()],
                    "errors": rt.workflow_errors(), "folder": str(paths.workflows_dir()),
                    "automations": rt.triggers.describe()}

        @R("POST", "/api/workflows/run", "any")
        def wf_run(q, body, role):
            return rt.run_workflow(str(body.get("slug", "")), origin="agent" if role == "agent" else "user",
                                   inputs=body.get("inputs") or {}, idem_key=body.get("idempotency_key"))

        @R("POST", "/api/workflows/open-folder", "ui", True)
        def wf_folder(q, body, role):
            import os
            os.startfile(str(paths.workflows_dir()))  # noqa: S606 — fixed, JARVIS-owned folder
            return {"ok": True}

        @R("POST", "/api/workflows/reload", "ui")
        def wf_reload(q, body, role):
            rt._wf_cache = None
            rt.triggers.reload()
            return {"workflows": len(rt.workflow_list()), "errors": rt.workflow_errors()}

        @R("GET", "/api/settings", "ui", True)
        def settings_get(q, body, role):
            return {"settings": rt.settings.all(), "providers": rt.gateway.status(),
                    "agent_token_hint": rt.agent_token[:4] + "…", "home": str(paths.home())}

        @R("POST", "/api/settings", "ui", True)
        def settings_set(q, body, role):
            patch = body.get("patch")
            if not isinstance(patch, dict):
                raise HttpError(400, "patch required")
            old_startup = rt.settings.get("startup.launch_with_windows")
            rt.settings.update(patch)
            if "hotkeys" in patch:
                rt._apply_shell_state()
            if "voice" in patch:
                rt.voice.apply_wake_setting()
            if "learning" in patch:
                (rt.learning.start if rt.settings.get("learning.observe_activity") else rt.learning.stop)()
            if rt.settings.get("startup.launch_with_windows") != old_startup:
                from . import startup
                startup.set_launch_at_login(bool(rt.settings.get("startup.launch_with_windows")))
            return {"settings": rt.settings.all(), "hotkeys": {"registered": getattr(rt.shell, "registered", {}),
                                                               "failed": getattr(rt.shell, "failed", {})}}

        @R("POST", "/api/providers/key", "ui", True)
        def provider_key(q, body, role):
            pid, key = str(body.get("provider", "")), body.get("key")
            if pid not in rt.settings.get("ai.providers", {}):
                raise HttpError(400, "unknown provider")
            if key:
                # Pasted keys often carry invisible characters (byte-order marks, stray spaces).
                secrets.set_secret(key_name(pid), "".join(ch for ch in str(key) if 32 < ord(ch) < 127))
            else:
                secrets.delete_secret(key_name(pid))
            rt.gateway._cooldown.pop(pid, None)
            rt.gateway.ledger.forget(pid)
            return {"providers": rt.gateway.status()}

        @R("GET", "/api/providers/health", "ui", True)
        def provider_health(q, body, role):
            return rt.gateway.health()

        @R("POST", "/api/providers/test", "ui")
        def provider_test(q, body, role):
            return rt.gateway.test(str(body.get("provider", "")))

        @R("GET", "/api/providers/models", "ui")
        def provider_models(q, body, role):
            return {"models": rt.gateway.list_models(q.get("provider", ""))}

        @R("GET", "/api/bridge", "ui", True)
        def bridge(q, body, role):
            py = str(paths.REPO / ".venv" / "Scripts" / "python.exe")
            return {"port": self.port, "token": rt.agent_token, "url": f"http://127.0.0.1:{self.port}/mcp",
                    "stdio": {"command": py, "args": ["-m", "jarvis", "mcp"], "cwd": str(paths.REPO)},
                    "claude_code": f'claude mcp add --scope user jarvis -- "{py}" -m jarvis mcp'}

        @R("POST", "/api/bridge/rotate", "ui", True)
        def bridge_rotate(q, body, role):
            rt.rotate_agent_token()
            return {"rotated": True}

        @R("GET", "/api/system", "ui")
        def system(q, body, role):
            from .tools import system as sysmod
            if q.get("light"):
                return sysmod.vitals()
            data = sysmod.overview(0.3)
            if q.get("gpu"):
                data["gpu"] = sysmod.gpu()
            return data

        @R("GET", "/api/projects", "ui")
        def projects(q, body, role):
            from .tools import projects as pm
            out = []
            for p in pm.discover(rt, bool(q.get("refresh")))[:60]:
                saved, detected = pm.commands_for(rt, p)
                out.append({**p, "saved": saved, "detected": detected})
            return {"projects": out}

        # ---- voice
        @R("POST", "/api/voice/state", "ui", True)
        def voice_state(q, body, role):
            rt.voice.set_state(str(body.get("state", "idle")), str(body.get("detail", ""))[:300])
            return {"power": rt.power.state}

        @R("POST", "/api/voice/heard", "ui")
        def voice_heard(q, body, role):
            return rt.voice.heard(str(body.get("text", ""))[:2000], str(body.get("source", "push")))

        @R("POST", "/api/voice/listen", "ui")
        def voice_listen(q, body, role):
            return rt.voice.listen_once()

        @R("POST", "/api/voice/say", "ui")
        def voice_say(q, body, role):
            return {"speaking": rt.voice.say(str(body.get("text", ""))[:1500], force=True)}

        @R("POST", "/api/voice/stop", "ui", True)
        def voice_stop(q, body, role):
            rt.voice.stop_speaking()
            return {"ok": True}

        @R("POST", "/api/voice/restart", "ui")
        def voice_restart(q, body, role):
            rt.voice._wake_mode = "restart"          # force the listener to pick up changed settings
            rt.voice.apply_wake_setting()
            return rt.voice.status()

        @R("POST", "/api/voice/mictest", "ui")
        def voice_mictest(q, body, role):
            return rt.voice.mic_test()

        # ---- google
        @R("GET", "/api/google", "ui", True)
        def google_status(q, body, role):
            from . import google
            return google.status()

        @R("POST", "/api/google/connect", "ui")
        def google_connect(q, body, role):
            from . import google
            if body.get("client_id") and body.get("client_secret"):
                google.set_client(str(body["client_id"]), str(body["client_secret"]))
            return {**google.start_auth(), **google.status()}

        @R("POST", "/api/google/disconnect", "ui", True)
        def google_disconnect(q, body, role):
            from . import google
            google.disconnect()
            return google.status()

        # ---- memory and learning
        @R("GET", "/api/memory", "ui", True)
        def memory_list(q, body, role):
            rows = rt.db.all("SELECT id, ts, kind, text, source FROM memory ORDER BY ts DESC LIMIT 300")
            return {"memories": rows, "habits": rt.learning.habits(), "status": rt.learning.status(),
                    "skills": [w["name"] for w in rt.workflow_list()]}

        @R("POST", "/api/memory", "ui")
        def memory_add(q, body, role):
            mid = rt.learning.remember(str(body.get("text", "")), str(body.get("kind", "fact")), "you")
            return {"id": mid, "duplicate": mid is None}

        @R("POST", "/api/memory/delete", "ui", True)
        def memory_delete(q, body, role):
            if body.get("all") == "activity":
                rt.db.run("DELETE FROM activity")
            elif body.get("all") == "conversation":
                rt.db.run("DELETE FROM convo")
            elif body.get("all") == "learned":
                rt.db.run("DELETE FROM memory WHERE source='learned'")
            else:
                rt.db.run("DELETE FROM memory WHERE id=?", (int(body.get("id", 0)),))
            return {"ok": True}

        @R("GET", "/api/telegram", "ui", True)
        def telegram_status(q, body, role):
            return rt.telegram.status()

        @R("POST", "/api/telegram", "ui")
        def telegram_set(q, body, role):
            if body.get("token"):
                return rt.telegram.set_token(str(body["token"]))
            if body.get("action") == "unpair":
                return rt.telegram.unpair()
            return rt.telegram.new_code()

        @R("GET", "/api/audit", "ui", True)
        def audit(q, body, role):
            return {"audit": rt.db.all("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (min(int(q.get("limit", 100)), 500),))}

        @R("GET", "/api/history", "ui", True)
        def history(q, body, role):
            like = f"%{q.get('q', '')}%"
            return {"history": rt.db.all("SELECT id, ts, text FROM history WHERE text LIKE ? ORDER BY id DESC LIMIT 100", (like,))}

        @R("GET", "/api/usage", "ui", True)
        def usage(q, body, role):
            return rt.gateway.usage_summary()

    # ------------------------------------------------------------------ handler
    def _make_handler(self) -> type:
        srv = self
        rt = self.rt

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "JARVIS"
            sys_version = ""

            def log_message(self, fmt: str, *args: Any) -> None:  # silence the default stderr access log
                pass

            # -- helpers
            def _send(self, status: int, payload: Any, ctype: str = "application/json", extra: dict | None = None) -> None:
                data = payload if isinstance(payload, bytes) else json.dumps(payload, default=str).encode()
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def _role(self) -> str | None:
                auth = self.headers.get("Authorization", "")
                tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
                if not tok:
                    return None
                if hmac.compare_digest(tok, rt.ui_token):
                    return "ui"
                if hmac.compare_digest(tok, rt.agent_token):
                    return "agent"
                return None

            def _guard(self) -> None:
                if self.client_address[0] != "127.0.0.1":
                    raise HttpError(403, "loopback only")
                host = (self.headers.get("Host") or "").lower()
                if host not in (f"127.0.0.1:{srv.port}", f"localhost:{srv.port}"):
                    raise HttpError(403, "bad host")
                origin = self.headers.get("Origin")
                if origin and origin.lower() not in (f"http://127.0.0.1:{srv.port}", f"http://localhost:{srv.port}"):
                    raise HttpError(403, "cross-origin requests are not allowed")

            def _body(self) -> dict:
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    raise HttpError(400, "bad content-length")
                if n > MAX_BODY:
                    raise HttpError(413, "request too large")
                if n == 0:
                    return {}
                try:
                    data = json.loads(self.rfile.read(n).decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    raise HttpError(400, "body must be JSON")
                return data

            def _static(self, path: str) -> None:
                rel = "app.html" if path in ("/", "/ui", "/ui/") else path[4:]
                root = paths.UI_DIR.resolve()
                target = (root / rel).resolve()
                if root not in target.parents or not target.is_file():
                    raise HttpError(404, "not found")
                ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                extra = {}
                if ctype == "text/html":
                    extra["Content-Security-Policy"] = ("default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")
                self._send(200, target.read_bytes(), ctype + ("; charset=utf-8" if ctype.startswith("text/") or ctype.endswith("javascript") else ""), extra)

            def _events(self) -> None:
                q = rt.bus.subscribe()
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    while True:
                        try:
                            evt = q.get(timeout=25)
                            self.wfile.write(f"data: {json.dumps(evt, default=str)}\n\n".encode())
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")   # also detects a dead client
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionError, OSError):
                    pass
                finally:
                    rt.bus.unsubscribe(q)
                    rt.db.close_thread()
                    self.close_connection = True

            def _handle(self, method: str) -> None:
                try:
                    self._guard()
                    url = urllib.parse.urlsplit(self.path)
                    path = url.path
                    query = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query).items()}
                    if method == "GET" and (path == "/" or path.startswith("/ui")):
                        return self._static(path)
                    role = self._role()
                    if role is None:
                        raise HttpError(401, "missing or invalid token")
                    if role == "agent" and not srv.agent_limit.take():
                        raise HttpError(429, "rate limit exceeded")
                    off = not rt.power.active
                    if path == "/api/events" and method == "GET":
                        if role != "ui":
                            raise HttpError(403, "ui only")
                        return self._events()
                    if path == "/mcp":
                        if off:
                            raise HttpError(503, "JARVIS is switched off")
                        if method != "POST":
                            raise HttpError(405, "POST only")
                        reply = mcp.handle(rt, self._body_any())
                        if reply is None:
                            self.send_response(202)
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return None
                        return self._send(200, reply)
                    for m, rx, need, when_off, fn in srv._routes:
                        match = rx.match(path) if m == method else None
                        if not match:
                            continue
                        if need == "ui" and role != "ui":
                            raise HttpError(403, "this action is reserved for the user interface")
                        if off and (role == "agent" or not when_off):
                            raise HttpError(503, "JARVIS is switched off")
                        body = self._body() if method == "POST" else {}
                        if not isinstance(body, dict):
                            raise HttpError(400, "body must be a JSON object")
                        return self._send(200, fn(query, body, role, *match.groups()))
                    raise HttpError(404, "not found")
                except HttpError as e:
                    self._send(e.status, {"error": str(e)})
                except Suspended as e:
                    self._send(503, {"error": str(e)})
                except (ToolError, WorkflowError, GatewayError) as e:
                    self._send(400, {"error": str(e)})
                except (ValueError, KeyError, TypeError) as e:
                    self._send(400, {"error": f"bad request: {e}"})
                except (BrokenPipeError, ConnectionError):
                    self.close_connection = True
                except Exception as e:  # noqa: BLE001 — request boundary
                    log.exception("request failed: %s %s", method, self.path)
                    try:
                        self._send(500, {"error": f"internal error: {type(e).__name__}"})
                    except OSError:
                        pass
                finally:
                    rt.db.close_thread()
                    rt.index.db.close_thread()

            def _body_any(self) -> Any:
                n = int(self.headers.get("Content-Length") or 0)
                if n > MAX_BODY:
                    raise HttpError(413, "request too large")
                try:
                    return json.loads(self.rfile.read(n).decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    raise HttpError(400, "body must be JSON")

            def do_GET(self) -> None:  # noqa: N802
                self._handle("GET")

            def do_POST(self) -> None:  # noqa: N802
                self._handle("POST")

        return Handler
