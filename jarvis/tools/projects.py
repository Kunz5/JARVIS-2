"""Project workspaces: discovery, inspection, opening, and running configured commands."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from typing import Any

from .. import fuzzy, proc
from ..permissions import Tier
from . import Ctx, Result, ToolError, tool
from .shell import run_argv

_MARKERS = {
    ".git": "git", "pyproject.toml": "python", "requirements.txt": "python", "setup.py": "python",
    "package.json": "node", "Cargo.toml": "rust", "platformio.ini": "embedded", "pom.xml": "java",
    "build.gradle": "java", "CMakeLists.txt": "c/c++", "go.mod": "go",
}
_SKIP = {"node_modules", "appdata", ".git", "venv", ".venv", "__pycache__", "windows", "program files",
         "program files (x86)", "programdata", "$recycle.bin", "system volume information", "original-backup",
         "games", "epic games", "windowsapps", "wpsystem", "tizen-studio", "tizen-studio-data"}


def _detect(path: str) -> dict | None:
    try:
        names = set(os.listdir(path))
    except OSError:
        return None
    kinds = sorted({v for k, v in _MARKERS.items() if k in names} |
                   ({"arduino"} if os.path.basename(path) + ".ino" in names else set()) |  # sketch convention
                   ({"dotnet"} if any(n.endswith((".sln", ".csproj")) for n in names) else set()))
    if not kinds:
        # A folder of scripts with a main.py is still a project (this is how the original JARVIS looks).
        if "main.py" in names:
            kinds = ["python"]
        else:
            return None
    try:
        mtime = max(os.path.getmtime(os.path.join(path, n)) for n in list(names)[:60])
    except (OSError, ValueError):
        mtime = 0
    return {"name": os.path.basename(path), "path": path, "kinds": kinds, "modified": mtime}


def discover(rt: Any, refresh: bool = False) -> list[dict]:
    cached, age = rt.db.kv_get("projects"), rt.db.kv_age("projects")
    if cached is not None and not refresh and age is not None and age < 24 * 3600:
        return cached
    found: dict[str, dict] = {}
    for root in rt.settings.get("projects.roots", []):
        if not os.path.isdir(root):
            continue
        level = [root]
        for _depth in range(3):
            nxt = []
            for d in level:
                try:
                    with os.scandir(d) as it:
                        subs = [e.path for e in it if e.is_dir(follow_symlinks=False)
                                and e.name.lower() not in _SKIP and not e.name.startswith((".", "$"))]
                except OSError:
                    continue
                for s in subs:
                    p = _detect(s)
                    if p:
                        found.setdefault(os.path.normcase(s), p)   # a project root: do not descend into it
                    else:
                        nxt.append(s)
            level = nxt[:1500]
    projects = sorted(found.values(), key=lambda p: -p["modified"])
    rt.db.kv_set("projects", projects)
    return projects


def find_project(rt: Any, name: str) -> dict:
    projects = discover(rt)
    if os.path.isdir(name):
        hit = [p for p in projects if os.path.normcase(p["path"]) == os.path.normcase(os.path.abspath(name))]
        if hit:
            return hit[0]
    matches = fuzzy.best(name, projects, key=lambda p: p["name"], minimum=40.0)
    if not matches:
        projects = discover(rt, refresh=True)
        matches = fuzzy.best(name, projects, key=lambda p: p["name"], minimum=40.0)
    if not matches:
        raise ToolError(f"no project matches '{name}'", "not_found")
    return matches[0][1]


def _venv_python(path: str) -> str | None:
    for v in (".venv", "venv", "env"):
        exe = os.path.join(path, v, "Scripts", "python.exe")
        if os.path.isfile(exe):
            return exe
    return None


def detected_commands(project: dict) -> dict[str, list[str]]:
    """Commands JARVIS can infer. These are suggestions: running one needs approval until the
    user saves it under Settings → projects.commands."""
    path, out = project["path"], {}
    py = _venv_python(path) or "python"
    names = set(os.listdir(path))
    if "python" in project["kinds"]:
        if "tests" in names or "test" in names or any(n.startswith("test_") for n in names):
            out["test"] = [py, "-m", "pytest", "-q"]
        if "main.py" in names:
            out["run"] = [py, "main.py"]
    if "package.json" in names:
        try:
            with open(os.path.join(path, "package.json"), encoding="utf-8") as f:
                scripts = (json.load(f).get("scripts") or {})
            for s in ("test", "start", "build", "dev"):
                if s in scripts:
                    out[s] = ["npm", "run", s]
        except (OSError, json.JSONDecodeError):
            pass
    return out


def commands_for(rt: Any, project: dict) -> tuple[dict, dict]:
    saved = rt.settings.get("projects.commands", {}).get(project["name"], {})
    return saved, {k: v for k, v in detected_commands(project).items() if k not in saved}


@tool("project_list", "List discovered project workspaces (most recently changed first).", Tier.READ, group="projects",
      params={"query": {"type": "string", "default": ""}, "refresh": {"type": "boolean", "default": False},
              "limit": {"type": "integer", "default": 30, "maximum": 300}})
def project_list(ctx: Ctx, query: str = "", refresh: bool = False, limit: int = 30) -> Result:
    projects = discover(ctx.rt, refresh)
    if query:
        projects = [p for _, p in fuzzy.best(query, projects, key=lambda p: p["name"], minimum=20.0)]
    rows = [{"name": p["name"], "path": p["path"], "kinds": p["kinds"],
             "modified": time.strftime("%Y-%m-%d", time.localtime(p["modified"]))} for p in projects[:limit]]
    return Result({"count": len(projects), "projects": rows}, verified=True, evidence="scanned project roots")


@tool("project_info", "Inspect a project: type, dependency files, virtualenv, git branch, and the commands "
      "that can be run with project_run.", Tier.READ, group="projects",
      params={"name": {"type": "string"}}, required=["name"])
def project_info(ctx: Ctx, name: str) -> Result:
    p = find_project(ctx.rt, name)
    path = p["path"]
    names = sorted(os.listdir(path))
    info: dict[str, Any] = {"name": p["name"], "path": path, "kinds": p["kinds"],
                            "top_level": names[:80], "virtualenv": _venv_python(path)}
    head = os.path.join(path, ".git", "HEAD")
    if os.path.isfile(head):
        with open(head, encoding="utf-8", errors="replace") as f:
            info["git_branch"] = f.read().strip().replace("ref: refs/heads/", "")
    deps = {}
    req = os.path.join(path, "requirements.txt")
    if os.path.isfile(req):
        with open(req, encoding="utf-8", errors="replace") as f:
            deps["requirements.txt"] = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")][:80]
    if deps:
        info["dependencies"] = deps
    if "python" in p["kinds"] and deps and not info["virtualenv"]:
        info["note"] = "No virtualenv found in the project; dependencies may not be installed in isolation."
    saved, detected = commands_for(ctx.rt, p)
    info["commands"] = {"saved (run without approval)": saved, "detected (need approval)": detected}
    return Result(info, verified=True, evidence="read from the project folder")


@tool("project_open", "Open a project in VS Code (or File Explorer if VS Code is not installed).",
      Tier.REVERSIBLE, group="projects", params={"name": {"type": "string"}}, required=["name"])
def project_open(ctx: Ctx, name: str) -> Result:
    p = find_project(ctx.rt, name)
    code = shutil.which("code")
    if code:
        try:
            subprocess.Popen(proc.resolve_argv(["code", p["path"]]), creationflags=proc.NO_WINDOW)  # noqa: S603
            return Result({"opened": p["path"], "with": "VS Code"}, verified=None, evidence="VS Code asked to open the folder")
        except (proc.ProcError, OSError):
            pass
    os.startfile(p["path"])  # noqa: S606 — a folder
    return Result({"opened": p["path"], "with": "File Explorer"}, verified=None, evidence="Explorer asked to open the folder")


def _run_tier(rt: Any, args: dict) -> Tier:
    try:
        p = find_project(rt, str(args.get("name", "")))
    except ToolError:
        return Tier.CONSEQUENTIAL
    saved, _ = commands_for(rt, p)
    return Tier.REVERSIBLE if args.get("command") in saved else Tier.CONSEQUENTIAL


def _run_explain(rt: Any, args: dict) -> dict:
    p = find_project(rt, str(args.get("name", "")))
    saved, detected = commands_for(rt, p)
    argv = saved.get(args["command"]) or detected.get(args["command"]) or []
    return {"summary": f"Run '{args['command']}' in {p['name']}: {' '.join(argv)}"[:240],
            "affected": [f"working folder: {p['path']}"],
            "risk": "Runs this project's code with your user permissions. Save the command in Settings to skip this prompt.",
            "reversible": False}


@tool("project_run", "Run one of a project's named commands (e.g. test, run, build) in the project folder "
      "and return exit code and output. Commands the user saved run immediately; detected ones need approval.",
      Tier.CONSEQUENTIAL, group="projects", tier_fn=_run_tier, explain=_run_explain, timeout=1900,
      params={"name": {"type": "string"}, "command": {"type": "string"},
              "timeout_s": {"type": "number", "default": 300, "minimum": 1, "maximum": 1800}},
      required=["name", "command"])
def project_run(ctx: Ctx, name: str, command: str, timeout_s: float = 300) -> Result:
    p = find_project(ctx.rt, name)
    saved, detected = commands_for(ctx.rt, p)
    argv = saved.get(command) or detected.get(command)
    if not argv:
        known = sorted(set(saved) | set(detected))
        raise ToolError(f"project '{p['name']}' has no command '{command}'. Available: {', '.join(known) or 'none'}",
                        "not_found")
    res = run_argv(ctx, list(argv), p["path"], timeout_s)
    res.output["project"] = p["name"]
    return res


@tool("workspace_create", "Create a new project folder with a README under the projects folder.",
      Tier.REVERSIBLE, group="projects",
      params={"name": {"type": "string", "maxLength": 80}, "description": {"type": "string", "default": ""}},
      required=["name"])
def workspace_create(ctx: Ctx, name: str, description: str = "") -> Result:
    safe = "".join(c for c in name if c.isalnum() or c in " -_").strip()
    if not safe:
        raise ToolError("project name needs letters or digits", "invalid_input")
    root = ctx.rt.settings.get("projects.new_root") or os.path.join(os.path.expanduser("~"), "Documents", "Projects")
    path = os.path.join(root, safe)
    if os.path.exists(path):
        raise ToolError(f"already exists: {path}", "invalid_input")
    os.makedirs(os.path.join(path, "notes"))
    with open(os.path.join(path, "README.md"), "w", encoding="utf-8") as f:
        f.write(f"# {name}\n\n{description}\n\nCreated {time.strftime('%Y-%m-%d')}.\n")
    ctx.rt.db.run("DELETE FROM kv WHERE key='projects'")
    return Result({"path": path}, verified=os.path.isfile(os.path.join(path, "README.md")),
                  evidence="folder and README exist")
