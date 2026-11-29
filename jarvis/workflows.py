"""Workflow definitions: TOML/JSON files, validation, and ${...} templating.

    name = "Morning setup"
    description = "Open my study workspace"
    trusted = true                      # user-authored: consequential steps may run unattended
    [inputs]
    subject = "physics"
    [[triggers]]
    type = "schedule"                   # schedule: daily="08:00" [days=["mon",..]] | every="2h"
    daily = "08:00"                     # folder:   path="~/Downloads"
    [[steps]]
    id = "browser"
    tool = "app_launch"
    args = { name = "Chrome" }
    needs = []                          # step ids that must have completed
    when = '${inputs.subject} == "physics"'
    retry = { max = 2, delay = 3 }
    timeout = 60
    on_failure = "continue"             # or "stop" (default)
"""
from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path
from typing import Any

from . import paths

_VAR = re.compile(r"\$\{([^}]+)\}")


class WorkflowError(Exception):
    pass


def _lookup(expr: str, scope: dict) -> Any:
    node: Any = scope
    for part in expr.strip().split("."):
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            raise WorkflowError(f"unknown reference ${{{expr}}}")
    return node


def resolve(value: Any, scope: dict) -> Any:
    """Substitute ${a.b.c}. A string that is exactly one reference keeps the referenced type."""
    if isinstance(value, str):
        m = _VAR.fullmatch(value.strip())
        if m:
            return _lookup(m.group(1), scope)
        return _VAR.sub(lambda mm: str(_lookup(mm.group(1), scope)), value)
    if isinstance(value, list):
        return [resolve(v, scope) for v in value]
    if isinstance(value, dict):
        return {k: resolve(v, scope) for k, v in value.items()}
    return value


def _operand(text: str, scope: dict) -> Any:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    if text.lower() in ("true", "false"):
        return text.lower() == "true"
    try:
        return float(text) if "." in text else int(text)
    except ValueError:
        return resolve(text, scope)


def condition(expr: str, scope: dict) -> bool:
    """Tiny, safe condition language: `a == b`, `a != b`, `a > b`, `not a`, or bare truthiness."""
    expr = (expr or "").strip()
    if not expr:
        return True
    for op in ("==", "!=", ">=", "<=", ">", "<"):
        if f" {op} " in expr:
            left, right = expr.split(f" {op} ", 1)
            a, b = _operand(left, scope), _operand(right, scope)
            if op in ("==", "!="):
                same = a == b or str(a) == str(b)
                return same if op == "==" else not same
            try:
                a, b = float(a), float(b)
            except (TypeError, ValueError):
                raise WorkflowError(f"cannot compare non-numbers in: {expr}")
            return {">": a > b, "<": a < b, ">=": a >= b, "<=": a <= b}[op]
    if expr.startswith("not "):
        return not bool(_operand(expr[4:], scope))
    return bool(_operand(expr, scope))


def normalize_steps(steps: Any, known_tools: set[str]) -> list[dict]:
    """Validate step specs and return them in a dependency-respecting order."""
    if not isinstance(steps, list) or not steps:
        raise WorkflowError("a workflow needs at least one step")
    if len(steps) > 200:
        raise WorkflowError("too many steps")
    out, ids = [], set()
    for i, raw in enumerate(steps):
        if not isinstance(raw, dict):
            raise WorkflowError(f"step {i + 1} is not a table")
        sid = str(raw.get("id") or f"s{i + 1}")
        if not re.fullmatch(r"[A-Za-z0-9_\-]+", sid):
            raise WorkflowError(f"invalid step id '{sid}'")
        if sid in ids:
            raise WorkflowError(f"duplicate step id '{sid}'")
        ids.add(sid)
        tool = raw.get("tool")
        if tool not in known_tools:
            raise WorkflowError(f"step '{sid}' uses unknown tool '{tool}'")
        retry = raw.get("retry") or {}
        on_failure = raw.get("on_failure", "stop")
        if on_failure not in ("stop", "continue"):
            raise WorkflowError(f"step '{sid}': on_failure must be stop or continue")
        needs = raw.get("needs") or []
        if isinstance(needs, str):
            needs = [needs]
        out.append({
            "id": sid, "tool": tool, "args": raw.get("args") or {}, "needs": [str(n) for n in needs],
            "when": str(raw.get("when") or ""),
            "retry": {"max": max(0, min(int(retry.get("max", 0)), 5)),
                      "delay": max(0.0, min(float(retry.get("delay", 2)), 300.0))},
            "timeout": float(raw["timeout"]) if raw.get("timeout") else None,
            "on_failure": on_failure, "title": str(raw.get("title") or ""),
        })
    for s in out:
        for n in s["needs"]:
            if n not in ids:
                raise WorkflowError(f"step '{s['id']}' needs unknown step '{n}'")
    # Kahn topological sort, stable with respect to file order.
    ordered, done, pending = [], set(), list(out)
    while pending:
        ready = [s for s in pending if all(n in done for n in s["needs"])]
        if not ready:
            raise WorkflowError("steps have a circular dependency")
        s = ready[0]
        ordered.append(s)
        done.add(s["id"])
        pending.remove(s)
    return ordered


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "workflow"


def load_file(path: Path) -> dict:
    text = path.read_text("utf-8")
    data = tomllib.loads(text) if path.suffix == ".toml" else json.loads(text)
    if not isinstance(data, dict) or not data.get("name"):
        raise WorkflowError("workflow needs a name")
    data["slug"] = path.stem
    data["path"] = str(path)
    data.setdefault("description", "")
    data.setdefault("inputs", {})
    data.setdefault("triggers", [])
    data["trusted"] = bool(data.get("trusted", False))
    return data


def load_all(known_tools: set[str]) -> tuple[list[dict], list[dict]]:
    """Returns (workflows, errors). A broken file is reported, never fatal."""
    wfs, errors = [], []
    for path in sorted(paths.workflows_dir().glob("*")):
        if path.suffix not in (".toml", ".json"):
            continue
        try:
            wf = load_file(path)
            wf["steps"] = normalize_steps(wf.get("steps"), known_tools)
            wfs.append(wf)
        except (WorkflowError, tomllib.TOMLDecodeError, json.JSONDecodeError, OSError, ValueError) as e:
            errors.append({"path": str(path), "error": str(e)})
    return wfs, errors


def save_json(name: str, description: str, steps: list[dict], triggers: list[dict] | None,
              inputs: dict | None, known_tools: set[str]) -> Path:
    """Persist a workflow created through the API. Always untrusted: only the user can edit
    the file to set trusted = true."""
    normalize_steps(steps, known_tools)
    path = paths.workflows_dir() / f"{_slug(name)}.json"
    path.write_text(json.dumps({"name": name, "description": description, "trusted": False,
                                "inputs": inputs or {}, "triggers": triggers or [], "steps": steps},
                               indent=2), "utf-8")
    return path


def install_builtin() -> None:
    """Copy example workflows into the user's folder once (never overwrite edits)."""
    target = paths.workflows_dir()
    marker = target / ".installed"
    if marker.exists() or not paths.BUILTIN_WORKFLOWS.is_dir():
        return
    for src in paths.BUILTIN_WORKFLOWS.glob("*.toml"):
        dst = target / src.name
        if not dst.exists():
            dst.write_bytes(src.read_bytes())
    marker.write_text("1")


def base_scope(inputs: dict, trigger: dict | None) -> dict:
    from . import win32
    env = {"home": os.path.expanduser("~")}
    for name in ("downloads", "desktop", "documents", "pictures", "videos", "music"):
        env[name] = win32.known_folder(name)
    # Inputs may themselves reference ${env.*} (e.g. folder = "${env.downloads}").
    return {"inputs": resolve(inputs, {"env": env}), "trigger": trigger or {}, "steps": {}, "env": env}
