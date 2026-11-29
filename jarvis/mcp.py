"""Model Context Protocol server (JSON-RPC 2.0), transport-agnostic.

Exposes the registered tools plus task-control tools to external agents such as Claude.
Every call is submitted to the engine as origin "agent": same validation, permission policy,
approvals, verification and audit as any other caller. There is no shell passthrough.
"""
from __future__ import annotations

import json
from typing import Any

from . import __version__
from .power import Suspended
from .tools import REGISTRY, ToolError
from .workflows import WorkflowError

PROTOCOL = "2025-06-18"
SUPPORTED = ("2025-06-18", "2025-03-26", "2024-11-05")
INSTRUCTIONS = (
    "JARVIS executes real operations on the user's Windows laptop: file search and organisation, "
    "apps and windows, project commands and tests, system diagnostics, saved workflows. "
    "Results carry `verified` and `evidence`; trust those, not assumptions. Consequential actions "
    "pause for the user's approval in JARVIS: you get status `awaiting_approval` and a task_id — "
    "call task_wait. If the user declines, do not retry or work around it. Long operations return "
    "a task_id; poll with task_wait.")

META = [
    {"name": "task_wait", "description": "Wait (up to timeout_s, max 50) for a task to finish or need approval, then return its status and result.",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}, "timeout_s": {"type": "number", "default": 30}}, "required": ["task_id"]}},
    {"name": "task_status", "description": "Get a task's current state, steps and result without waiting.",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]}},
    {"name": "task_cancel", "description": "Cancel a running or waiting task.",
     "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]}},
    {"name": "task_list", "description": "List recent tasks (newest first).",
     "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "default": 15}}}},
    {"name": "workflow_list", "description": "List the user's saved workflows and their inputs.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "workflow_run", "description": "Run a saved workflow by name. Returns a task_id; steps that are consequential will wait for the user's approval.",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}, "inputs": {"type": "object"}}, "required": ["name"]}},
    {"name": "jarvis_status", "description": "JARVIS runtime status: power state, running tasks, pending approvals.",
     "inputSchema": {"type": "object", "properties": {}}},
]


def tool_list() -> list[dict]:
    out = [{"name": t.name, "description": t.description, "inputSchema": t.schema()} for t in REGISTRY.values() if t.agent]
    return out + META


def _text(payload: Any, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(payload, default=str, ensure_ascii=False)}], "isError": error}


def task_view(t: dict | None) -> tuple[dict, bool]:
    """Compact, honest summary of a task for an agent."""
    if not t:
        return {"status": "unknown", "error": "no such task"}, True
    state = t["state"]
    view: dict[str, Any] = {"task_id": t["id"], "status": state, "title": t["title"]}
    if state == "completed":
        res = t.get("result") or {}
        view.update(verified=res.get("verified"), output=res.get("output", res.get("answer")),
                    steps=[{"tool": s["tool"], "state": s["state"], "verified": s["verified"], "evidence": s["evidence"]}
                           for s in res.get("steps", [])] or None, warnings=res.get("warnings") or None)
        return {k: v for k, v in view.items() if v is not None}, False
    if state == "failed":
        view["error"] = t.get("error")
        return view, True
    if state == "cancelled":
        view["error"] = t.get("note") or "cancelled"
        view["message"] = "The user declined or cancelled this. Do not retry it."
        return view, True
    if state == "awaiting_approval":
        pend = (t.get("approvals") or [{}])[0]
        view["message"] = ("Waiting for the user to approve this in JARVIS: "
                           f"{pend.get('summary', '')}. Call task_wait with this task_id.")
        return view, False
    if state == "paused":
        view["message"] = f"Paused ({t.get('note') or 'by user'}). Only the user can resume it."
        return view, False
    view["message"] = "Still running. Call task_wait with this task_id."
    return view, False


def call_tool(rt: Any, name: str, args: dict) -> dict:
    eng = rt.engine
    try:
        if name == "task_wait":
            # Waits through an approval prompt: returns when the task ends, or at the timeout.
            return _text(*task_view(eng.wait(str(args["task_id"]), min(float(args.get("timeout_s", 30)), 50.0), terminal=True)))
        if name == "task_status":
            return _text(*task_view(eng.get(str(args["task_id"]))))
        if name == "task_cancel":
            return _text(*task_view(eng.cancel(str(args["task_id"]))))
        if name == "task_list":
            return _text({"tasks": [{"task_id": t["id"], "title": t["title"], "status": t["state"], "origin": t["origin"]}
                                    for t in eng.list(min(int(args.get("limit", 15)), 50))]})
        if name == "workflow_list":
            return _text({"workflows": [{"name": w["name"], "description": w["description"], "inputs": w["inputs"],
                                         "steps": [s["tool"] for s in w["steps"]]} for w in rt.workflow_list()]})
        if name == "workflow_run":
            t = rt.run_workflow(str(args["name"]), origin="agent", inputs=args.get("inputs") or {})
            return _text(*task_view(eng.wait(t["id"], 20)))
        if name == "jarvis_status":
            s = rt.status()
            return _text({"power": s["power"], "tasks": s["tasks"], "version": s["version"]})
        tool = REGISTRY.get(name)
        if tool is None or not tool.agent:
            return _text({"error": f"unknown tool '{name}'"}, True)
        t = eng.run_tool(name, args, "agent")
        return _text(*task_view(eng.wait(t["id"], 25)))
    except Suspended:
        return _text({"error": "JARVIS is switched off by the user. Do not retry until they switch it on."}, True)
    except (ToolError, WorkflowError, KeyError, ValueError, TypeError) as e:
        return _text({"error": str(e) if not isinstance(e, KeyError) else f"missing argument {e}"}, True)


def handle(rt: Any, msg: Any) -> dict | list | None:
    """Process one JSON-RPC message (or batch). Returns the response, or None for notifications."""
    if isinstance(msg, list):
        out = [r for r in (handle(rt, m) for m in msg[:50]) if r is not None]
        return out or None
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None,
                "error": {"code": -32600, "message": "invalid request"}}
    mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
    if mid is None:
        return None  # notification (e.g. notifications/initialized): nothing to send
    try:
        if method == "initialize":
            want = params.get("protocolVersion")
            result: Any = {"protocolVersion": want if want in SUPPORTED else PROTOCOL,
                           "capabilities": {"tools": {"listChanged": False}},
                           "serverInfo": {"name": "jarvis", "title": "JARVIS", "version": __version__},
                           "instructions": INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": tool_list()}
        elif method == "tools/call":
            args = params.get("arguments") or {}
            if not isinstance(args, dict) or not isinstance(params.get("name"), str):
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "invalid params"}}
            result = call_tool(rt, params["name"], args)
        elif method in ("resources/list", "prompts/list"):
            result = {method.split("/")[0]: []}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    except Exception as e:  # noqa: BLE001 — protocol boundary
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": f"internal error: {e}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}
