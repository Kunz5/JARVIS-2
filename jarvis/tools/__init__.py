"""Tool registry: explicit registration, typed parameters, input validation.

A tool is the only way anything (palette, workflow, AI, MCP agent) can act on the machine.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable

from ..permissions import Tier


class ToolError(Exception):
    """Expected, classified failure. kind: invalid_input | not_found | permission | timeout |
    cancelled | external | unavailable | internal."""

    def __init__(self, message: str, kind: str = "internal", retryable: bool = False):
        super().__init__(message)
        self.kind = kind
        self.retryable = retryable


@dataclass
class Result:
    output: dict[str, Any]
    verified: bool | None = None   # None = no meaningful check exists for this action
    evidence: str = ""


@dataclass
class Ctx:
    rt: Any
    task_id: str
    origin: str
    cancel: threading.Event
    progress: Callable[[str], None] = lambda msg: None
    trusted: bool = False

    def check_cancel(self) -> None:
        if self.cancel.is_set():
            raise ToolError("cancelled", "cancelled")


@dataclass
class Tool:
    name: str
    description: str
    fn: Callable[..., Result | dict]
    tier: Tier
    params: dict[str, dict] = field(default_factory=dict)
    required: list[str] = field(default_factory=list)
    tier_fn: Callable[[Any, dict], Tier] | None = None       # (rt, args) -> Tier, for arg-dependent risk
    explain: Callable[[Any, dict], dict] | None = None       # (rt, args) -> approval details
    agent: bool = True                                       # exposed over MCP / to the AI
    private: bool = False                                    # reads personal data (mail, calendar, documents)
    timeout: float = 60.0
    group: str = "general"

    def schema(self) -> dict:
        return {"type": "object", "properties": self.params, "required": self.required,
                "additionalProperties": False}

    def effective_tier(self, rt: Any, args: dict) -> Tier:
        return self.tier_fn(rt, args) if self.tier_fn else self.tier


REGISTRY: dict[str, Tool] = {}


def tool(name: str, description: str, tier: Tier, params: dict | None = None,
         required: list[str] | None = None, **kw: Any) -> Callable:
    def deco(fn: Callable) -> Callable:
        if name in REGISTRY:
            raise RuntimeError(f"duplicate tool {name}")
        REGISTRY[name] = Tool(name=name, description=description, fn=fn, tier=tier,
                              params=params or {}, required=required or [], **kw)
        return fn
    return deco


_TYPES = {"string": str, "boolean": bool, "array": list, "object": dict}


def validate(t: Tool, args: Any) -> dict:
    """Validate and normalise arguments against the tool's declared parameters."""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ToolError("arguments must be an object", "invalid_input")
    unknown = [k for k in args if k not in t.params]
    if unknown:
        raise ToolError(f"unknown argument(s) for {t.name}: {', '.join(unknown)}", "invalid_input")
    out: dict[str, Any] = {}
    for key, spec in t.params.items():
        if key not in args or args[key] is None:
            if key in t.required:
                raise ToolError(f"missing required argument '{key}' for {t.name}", "invalid_input")
            if "default" in spec:
                out[key] = spec["default"]
            continue
        v, typ = args[key], spec.get("type", "string")
        if typ in ("integer", "number"):
            if isinstance(v, str):
                try:
                    v = float(v)
                except ValueError:
                    raise ToolError(f"'{key}' must be a number", "invalid_input")
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ToolError(f"'{key}' must be a number", "invalid_input")
            if typ == "integer":
                if float(v) != int(v):
                    raise ToolError(f"'{key}' must be an integer", "invalid_input")
                v = int(v)
            if "minimum" in spec and v < spec["minimum"]:
                raise ToolError(f"'{key}' must be >= {spec['minimum']}", "invalid_input")
            if "maximum" in spec and v > spec["maximum"]:
                raise ToolError(f"'{key}' must be <= {spec['maximum']}", "invalid_input")
        elif typ == "boolean" and isinstance(v, str) and v.lower() in ("true", "false"):
            v = v.lower() == "true"
        elif not isinstance(v, _TYPES.get(typ, object)):
            raise ToolError(f"'{key}' must be of type {typ}", "invalid_input")
        if typ == "string":
            if len(v) > spec.get("maxLength", 200_000):
                raise ToolError(f"'{key}' is too long", "invalid_input")
            if "\x00" in v:
                raise ToolError(f"'{key}' contains a NUL byte", "invalid_input")
        if "enum" in spec and v not in spec["enum"]:
            raise ToolError(f"'{key}' must be one of {spec['enum']}", "invalid_input")
        if typ == "array" and len(v) > spec.get("maxItems", 5000):
            raise ToolError(f"'{key}' has too many items", "invalid_input")
        out[key] = v
    return out


def load_all() -> dict[str, Tool]:
    """Import every tool module (registration is a side effect of import)."""
    from . import apps, files, google, misc, projects, scripting, shell, system, voice  # noqa: F401
    return REGISTRY
