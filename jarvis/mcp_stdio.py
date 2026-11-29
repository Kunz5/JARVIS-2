"""MCP stdio transport: a thin shim that relays JSON-RPC lines to the running JARVIS core.

It holds no capabilities of its own and never starts JARVIS: if the core is not running, or is
switched off, the agent is told so. The agent token is read from Windows Credential Manager.
"""
from __future__ import annotations

import json
import sys

from . import client, secrets


def _error(mid, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": message}}


def main() -> int:
    stdin = sys.stdin.buffer
    out = sys.stdout.buffer
    for raw in stdin:
        line = raw.decode("utf-8", "replace").strip().lstrip("﻿")   # tolerate a byte-order mark
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            mid = msg.get("id") if isinstance(msg, dict) else None
            token = secrets.get_secret("bridge/agent-token")
            try:
                if not token:
                    raise client.NotRunning("JARVIS has not been started yet on this computer")
                status, payload = client.request("POST", "/mcp", msg, token=token, timeout=60)
                if status == 202 or payload is None:
                    continue
                if status == 503:
                    reply = _error(mid, "JARVIS is switched off by the user. Ask them to switch it on.")
                elif status != 200:
                    detail = payload.get("error") if isinstance(payload, dict) else payload
                    reply = _error(mid, f"JARVIS bridge error {status}: {detail}")
                else:
                    reply = payload
            except client.NotRunning:
                if mid is None:
                    continue
                reply = _error(mid, "JARVIS is not running. Ask the user to start it from the Start menu.")
        out.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
        out.flush()
    return 0
