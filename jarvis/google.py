"""Google account access: OAuth (desktop loopback flow with PKCE) and a small REST client.

Ported from the original JARVIS's google-api-python-client code to plain HTTPS so the runtime
stays dependency-free. Client credentials and tokens live in Windows Credential Manager.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets as pysecrets
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from . import secrets
from .tools import ToolError

log = logging.getLogger("jarvis.google")

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = [
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/userinfo.email",
]
_lock = threading.Lock()
_flow: dict[str, Any] = {"state": "idle", "error": None}


# ---------------------------------------------------------------- stored credentials
def _load(name: str) -> dict | None:
    raw = secrets.get_secret(name)
    try:
        return json.loads(raw) if raw else None
    except json.JSONDecodeError:
        return None


def client() -> dict | None:
    return _load("google/client")


def set_client(client_id: str, client_secret: str) -> None:
    secrets.set_secret("google/client", json.dumps({"client_id": client_id.strip(), "client_secret": client_secret.strip()}))


def import_client_file(path: str) -> bool:
    """Read a Google Cloud 'OAuth client (Desktop app)' JSON file."""
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    c = data.get("installed") or data.get("web") or data
    if not c.get("client_id") or not c.get("client_secret"):
        return False
    set_client(c["client_id"], c["client_secret"])
    return True


EXPIRED_HINT = ("Google ended the sign-in. If this keeps happening about a week after connecting, your OAuth app "
                "is in Testing mode, where Google expires sign-ins after 7 days: in Google Cloud Console → "
                "OAuth consent screen (Audience), choose Publish app, then reconnect here.")


def status() -> dict:
    tok = _load("google/token") or {}
    expired = bool(tok.get("expired"))
    return {"client_configured": client() is not None, "connected": bool(tok.get("refresh_token")) and not expired,
            "expired": expired, "account": tok.get("account"), "flow": _flow["state"],
            "error": _flow["error"] or (f"{EXPIRED_HINT} (Google said: {tok.get('expired_reason', 'expired')})" if expired else None)}


def disconnect() -> None:
    tok = _load("google/token") or {}
    if tok.get("refresh_token"):
        try:  # best effort: tell Google to revoke it too
            urllib.request.urlopen(urllib.request.Request(  # noqa: S310
                "https://oauth2.googleapis.com/revoke", data=urllib.parse.urlencode({"token": tok["refresh_token"]}).encode()), timeout=10)
        except (urllib.error.URLError, OSError):
            pass
    secrets.delete_secret("google/token")
    _flow.update(state="idle", error=None)


# ---------------------------------------------------------------- OAuth flow
def _post_form(url: str, fields: dict) -> dict:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:  # noqa: S310 — fixed Google endpoint
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read())
        except (json.JSONDecodeError, OSError):
            detail = {}
        raise ToolError(f"Google sign-in failed: {detail.get('error_description') or detail.get('error') or e.code}",
                        "permission") from None
    except (urllib.error.URLError, socket.timeout, OSError) as e:
        raise ToolError(f"could not reach Google: {getattr(e, 'reason', e)}", "external", retryable=True) from None


def start_auth(open_browser: bool = True) -> dict:
    """Begin sign-in: returns the consent URL and listens on a loopback port for the answer."""
    c = client()
    if not c:
        raise ToolError("No Google OAuth client is configured. Add your client ID and secret in Settings.", "unavailable")
    with _lock:
        if _flow["state"] == "waiting" and time.time() - _flow.get("started", 0) < 300:
            return {"url": _flow["url"], "state": "waiting"}
        verifier = pysecrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = pysecrets.token_urlsafe(24)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                ok, msg = False, "Sign-in was cancelled."
                if q.get("state", [""])[0] != state:
                    msg = "This sign-in link is not the one JARVIS started. Nothing was changed."
                elif "code" in q:
                    try:
                        _exchange(c, q["code"][0], verifier, redirect)
                        ok, msg = True, "JARVIS is connected to your Google account. You can close this tab."
                    except ToolError as e:
                        msg = str(e)
                elif "error" in q:
                    msg = f"Google reported: {q['error'][0]}"
                _flow.update(state="connected" if ok else "failed", error=None if ok else msg)
                body = (f"<!doctype html><meta charset=utf-8><title>JARVIS</title><body style='background:#0b0e14;color:#dfe9f5;"
                        f"font:16px Segoe UI,sans-serif;display:grid;place-items:center;height:100vh;margin:0'>"
                        f"<div style='text-align:center'><div style='letter-spacing:.3em;color:#5ac8fa;margin-bottom:14px'>J.A.R.V.I.S.</div>{msg}</div>").encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = HTTPServer(("127.0.0.1", 0), Handler)
        server.timeout = 300
        redirect = f"http://localhost:{server.server_address[1]}"
        url = AUTH_URL + "?" + urllib.parse.urlencode({
            "client_id": c["client_id"], "redirect_uri": redirect, "response_type": "code", "scope": " ".join(SCOPES),
            "access_type": "offline", "prompt": "consent", "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256"})
        _flow.update(state="waiting", error=None, url=url, started=time.time())

        def serve() -> None:
            try:
                server.handle_request()            # exactly one request, then the port closes
            finally:
                server.server_close()
                if _flow["state"] == "waiting":
                    _flow.update(state="failed", error="Sign-in timed out. Try again.")

        threading.Thread(target=serve, name="google-oauth", daemon=True).start()
    if open_browser:
        os.startfile(url)  # noqa: S606 — https URL built above
    return {"url": url, "state": "waiting"}


def _exchange(c: dict, code: str, verifier: str, redirect: str) -> None:
    tok = _post_form(TOKEN_URL, {"grant_type": "authorization_code", "code": code, "client_id": c["client_id"],
                                 "client_secret": c["client_secret"], "redirect_uri": redirect, "code_verifier": verifier})
    if not tok.get("refresh_token"):
        raise ToolError("Google did not return a refresh token. Remove JARVIS under myaccount.google.com → Security → "
                        "Third-party access and connect again.", "permission")
    stored = {"refresh_token": tok["refresh_token"], "access_token": tok["access_token"],
              "expiry": time.time() + int(tok.get("expires_in", 3600)) - 60, "scope": tok.get("scope", "")}
    try:
        info = _request("GET", "https://www.googleapis.com/oauth2/v2/userinfo", token=stored["access_token"])
        stored["account"] = info.get("email")
    except ToolError:
        stored["account"] = None
    secrets.set_secret("google/token", json.dumps(stored))


def access_token() -> str:
    with _lock:
        tok, c = _load("google/token"), client()
        if not tok or not tok.get("refresh_token") or not c:
            raise ToolError("Google is not connected. Open Settings → Google and choose Connect.", "unavailable")
        if tok.get("expired"):
            raise ToolError("Your Google sign-in has expired. Reconnect in Settings → Google.", "permission")
        if tok.get("access_token") and tok.get("expiry", 0) > time.time():
            return tok["access_token"]
        try:
            new = _post_form(TOKEN_URL, {"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                         "client_id": c["client_id"], "client_secret": c["client_secret"]})
        except ToolError as e:
            if e.kind == "permission":
                # Remember it, so Settings shows "expired" instead of a stale "connected".
                tok.update(expired=True, expired_reason=str(e).replace("Google sign-in failed: ", "")[:200])
                secrets.set_secret("google/token", json.dumps(tok))
                raise ToolError("Your Google sign-in has expired or was revoked. Reconnect in Settings → Google.",
                                "permission") from None
            raise
        tok.update(access_token=new["access_token"], expiry=time.time() + int(new.get("expires_in", 3600)) - 60)
        secrets.set_secret("google/token", json.dumps(tok))
        return tok["access_token"]


# ---------------------------------------------------------------- REST
def _request(method: str, url: str, params: dict | None = None, body: Any = None, token: str | None = None,
             raw: bool = False, headers: dict | None = None, data: bytes | None = None) -> Any:
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")}, doseq=True)
    h = {"Authorization": f"Bearer {token or access_token()}", "Accept": "application/json", **(headers or {})}
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=40) as r:  # noqa: S310 — googleapis.com URLs only
            payload = r.read(25_000_000)
            if raw:
                return payload
            return json.loads(payload) if payload else {}
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read()).get("error", {})
            msg = err.get("message") if isinstance(err, dict) else str(err)
        except (json.JSONDecodeError, OSError):
            msg = ""
        if e.code == 401:
            raise ToolError("Google rejected the sign-in. Reconnect in Settings → Google.", "permission") from None
        if e.code == 403:
            raise ToolError(f"Google refused: {msg or 'permission denied'}", "permission") from None
        if e.code == 404:
            raise ToolError(f"Not found on Google: {msg or url.split('?')[0].rsplit('/', 1)[-1]}", "not_found") from None
        raise ToolError(f"Google error {e.code}: {msg}", "external", retryable=e.code in (429, 500, 502, 503)) from None
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
        raise ToolError(f"could not reach Google: {getattr(e, 'reason', e)}", "external", retryable=True) from None


def api(rt: Any, method: str, url: str, **kw: Any) -> Any:
    """Authenticated Google API call. Never runs while JARVIS is switched off."""
    rt.power.require_active()
    return _request(method, url, **kw)
