"""Command execution. There is no unrestricted shell: arbitrary commands always need the user's
approval, are shown exactly as they will run, and are executed as argv (no shell parsing)."""
from __future__ import annotations

import os

from .. import proc
from ..permissions import PermissionDenied, Tier, check_path
from . import Ctx, Result, ToolError, tool


def run_argv(ctx: Ctx, argv: list, cwd: str | None, timeout_s: float) -> Result:
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        raise ToolError("command must be a list of strings, e.g. [\"python\", \"-m\", \"pytest\"]", "invalid_input")
    if cwd:
        try:
            cwd = check_path(ctx.rt.settings, cwd, False, ctx.origin)
        except PermissionDenied as e:
            raise ToolError(str(e), "permission")
        if not os.path.isdir(cwd):
            raise ToolError(f"working folder does not exist: {cwd}", "not_found")
    try:
        r = proc.run(argv, cwd=cwd, timeout=timeout_s, cancel=ctx.cancel, progress=ctx.progress)
    except proc.ProcError as e:
        raise ToolError(str(e), "external")
    if r["cancelled"]:
        raise ToolError("cancelled", "cancelled")
    if r["timed_out"]:
        raise ToolError(f"command timed out after {int(timeout_s)}s and was terminated. Output so far:\n"
                        f"{r['stdout'][-1500:]}\n{r['stderr'][-1500:]}", "timeout")
    r["passed"] = r["exit_code"] == 0
    # The action is "run this and report": a non-zero exit is a real result, not a tool failure.
    return Result(r, verified=True, evidence=f"process exited with code {r['exit_code']} after {r['duration_s']}s")


@tool("run_command", "Run a program with arguments (argv list, no shell) and return exit code, stdout and "
      "stderr. Always requires the user's approval. Prefer project_run for a project's configured commands.",
      Tier.CONSEQUENTIAL, group="execution", timeout=1900,
      params={"command": {"type": "array", "items": {"type": "string"}, "maxItems": 64},
              "cwd": {"type": "string"},
              "timeout_s": {"type": "number", "default": 120, "minimum": 1, "maximum": 1800}},
      required=["command"],
      explain=lambda rt, a: {"summary": "Run: " + " ".join(str(x) for x in a["command"])[:200],
                             "affected": [f"working folder: {a.get('cwd') or '(JARVIS default)'}"],
                             "risk": "Runs a program on this computer with your user permissions.",
                             "reversible": False})
def run_command(ctx: Ctx, command: list, cwd: str | None = None, timeout_s: float = 120) -> Result:
    return run_argv(ctx, command, cwd, timeout_s)
