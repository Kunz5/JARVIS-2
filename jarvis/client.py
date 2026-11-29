"""Tiny loopback client used by the CLI, the UI host and the MCP stdio shim."""
from __future__ import annotations

import http.client
import json
from typing import Any

from . import paths


class NotRunning(Exception):
    pass


def port() -> int:
    try:
        return int((paths.home() / "port").read_text("utf-8").strip())
    except (OSError, ValueError):
        return 47800


def ui_token() -> str:
    try:
        return (paths.home() / "ui.token").read_text("utf-8").strip()
    except OSError:
        raise NotRunning("JARVIS is not running")


def request(method: str, path: str, body: Any = None, token: str | None = None, timeout: float = 6.0) -> tuple[int, Any]:
    conn = http.client.HTTPConnection("127.0.0.1", port(), timeout=timeout)
    try:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": f"Bearer {token or ui_token()}", "Host": f"127.0.0.1:{port()}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        r = conn.getresponse()
        raw = r.read()
        try:
            payload = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            payload = raw.decode("utf-8", "replace")
        return r.status, payload
    except (ConnectionError, OSError) as e:
        raise NotRunning(f"JARVIS is not responding: {e}") from None
    finally:
        conn.close()
