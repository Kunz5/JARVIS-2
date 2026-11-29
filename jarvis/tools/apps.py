"""Application and window tools."""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.parse
from typing import Any

from .. import fuzzy, proc, win32
from ..permissions import Tier
from . import Ctx, Result, ToolError, tool
from .files import _await_window

_APP_CACHE_HOURS = 24


def installed_apps(rt: Any, refresh: bool = False) -> list[dict]:
    """Start-menu apps (classic and Store) via Get-StartApps, cached for a day."""
    age = rt.db.kv_age("apps")
    cached = rt.db.kv_get("apps")
    if cached and not refresh and age is not None and age < _APP_CACHE_HOURS * 3600:
        return cached
    try:
        raw = proc.powershell("Get-StartApps | Select-Object Name, AppID | ConvertTo-Json -Compress", 40)
        data = json.loads(raw) if raw.strip() else []
        if isinstance(data, dict):
            data = [data]
        apps = [{"name": a["Name"], "id": a["AppID"]} for a in data if a.get("Name") and a.get("AppID")]
        junk = ("uninstall", "readme", "release notes", "documentation", "help", "license", "website", "manual")
        apps = [a for a in apps if not any(j in a["name"].lower() for j in junk)]
        if apps:
            rt.db.kv_set("apps", apps)
            return apps
    except (proc.ProcError, subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as e:
        if not cached:
            raise ToolError(f"could not list installed applications: {e}", "external", retryable=True)
    return cached or []


def find_app(rt: Any, name: str) -> list[tuple[float, dict]]:
    return fuzzy.best(name, installed_apps(rt), key=lambda a: a["name"], minimum=45.0)


@tool("app_list", "List installed applications, optionally filtered by name.", Tier.READ, group="apps",
      params={"query": {"type": "string", "default": ""}, "limit": {"type": "integer", "default": 40, "maximum": 400}})
def app_list(ctx: Ctx, query: str = "", limit: int = 40) -> Result:
    apps = installed_apps(ctx.rt)
    if query:
        apps = [a for _, a in fuzzy.best(query, apps, key=lambda a: a["name"], minimum=20.0)]
    return Result({"count": len(apps), "apps": [a["name"] for a in apps[:limit]]}, verified=True,
                  evidence="read from the Start menu catalogue")


@tool("app_launch", "Launch an installed application by name (fuzzy matched against the Start menu).",
      Tier.REVERSIBLE, group="apps", params={"name": {"type": "string"}}, required=["name"], timeout=30)
def app_launch(ctx: Ctx, name: str) -> Result:
    matches = find_app(ctx.rt, name)
    if not matches:
        matches = fuzzy.best(name, installed_apps(ctx.rt, refresh=True), key=lambda a: a["name"], minimum=45.0)
    if not matches:
        near = [a["name"] for _, a in fuzzy.best(name, installed_apps(ctx.rt), key=lambda a: a["name"], minimum=15.0)[:5]]
        raise ToolError(f"no installed application matches '{name}'" + (f". Similar: {', '.join(near)}" if near else ""),
                        "not_found")
    app = matches[0][1]
    before = {w["hwnd"] for w in win32.list_windows()}
    fg = win32.foreground_hwnd()
    try:
        os.startfile(f"shell:AppsFolder\\{app['id']}")  # noqa: S606 — activates a catalogued Start-menu entry
    except OSError as e:
        raise ToolError(f"Windows could not launch {app['name']}: {e.strerror or e}", "external")
    ok, why = _await_window(ctx, before, fg, 8.0)
    return Result({"launched": app["name"]}, verified=ok, evidence=why)


def _match_window(query: str) -> dict:
    wins = win32.list_windows()
    if query.isdigit():
        hit = [w for w in wins if w["hwnd"] == int(query)]
        if hit:
            return hit[0]
    scored = []
    for w in wins:
        s = max(fuzzy.score(query, w["title"]), fuzzy.score(query, os.path.splitext(w["process"])[0]))
        if s >= 40:
            scored.append((s, w))
    if not scored:
        raise ToolError(f"no open window matches '{query}'", "not_found")
    return max(scored, key=lambda x: x[0])[1]


@tool("window_list", "List open application windows (title, process, pid).", Tier.READ, group="apps")
def window_list(ctx: Ctx) -> Result:
    wins = [w for w in win32.list_windows() if w["pid"] != os.getpid()]
    return Result({"count": len(wins), "windows": wins}, verified=True, evidence="enumerated top-level windows")


@tool("window_focus", "Bring a window to the front by title or process name.", Tier.REVERSIBLE, group="apps",
      params={"query": {"type": "string"}}, required=["query"])
def window_focus(ctx: Ctx, query: str) -> Result:
    w = _match_window(query)
    ok = win32.focus_window(w["hwnd"])
    return Result({"window": w["title"], "process": w["process"]}, verified=ok,
                  evidence="window is now foreground" if ok else "Windows did not grant foreground")


@tool("window_action", "Minimize, maximize, restore or close a window. Close is a polite request "
      "(the app may prompt to save).", Tier.REVERSIBLE, group="apps",
      params={"query": {"type": "string"}, "action": {"type": "string", "enum": ["minimize", "maximize", "restore", "close"]}},
      required=["query", "action"])
def window_action(ctx: Ctx, query: str, action: str) -> Result:
    w = _match_window(query)
    if not win32.window_action(w["hwnd"], action):
        raise ToolError("window no longer exists", "not_found")
    verified: bool | None = None
    evidence = f"{action} requested"
    if action == "close":
        for _ in range(12):
            if ctx.cancel.wait(0.25) or not win32.window_exists(w["hwnd"]):
                break
        verified = not win32.window_exists(w["hwnd"])
        evidence = "window closed" if verified else "window is still open (it may be asking to save)"
    return Result({"window": w["title"], "action": action}, verified=verified, evidence=evidence)


@tool("process_kill", "Force-terminate a process by pid or exact image name. Unsaved work in it is lost. "
      "Always needs approval.", Tier.DESTRUCTIVE, group="apps",
      params={"target": {"type": "string"}}, required=["target"],
      explain=lambda rt, a: {"summary": f"Force-kill process {a['target']}",
                             "risk": "Unsaved work in that program is lost.", "reversible": False})
def process_kill(ctx: Ctx, target: str) -> Result:
    import psutil
    protected = {"system", "csrss.exe", "wininit.exe", "winlogon.exe", "lsass.exe", "services.exe",
                 "smss.exe", "explorer.exe", "dwm.exe", "svchost.exe"}
    procs = []
    for p in psutil.process_iter(["pid", "name"]):
        if (target.isdigit() and p.info["pid"] == int(target)) or (p.info["name"] or "").lower() == target.lower():
            procs.append(p)
    if not procs:
        raise ToolError(f"no process matches '{target}'", "not_found")
    killed = []
    for p in procs:
        if (p.info["name"] or "").lower() in protected or p.info["pid"] in (0, 4, os.getpid()):
            raise ToolError(f"{p.info['name']} is a protected system process", "permission")
        try:
            p.kill()
            killed.append(p.info["pid"])
        except (psutil.NoSuchProcess, psutil.AccessDenied) as e:
            raise ToolError(f"could not kill {p.info['name']}: {e}", "external")
    _, alive = psutil.wait_procs(procs, timeout=3)
    return Result({"killed": killed}, verified=not alive, evidence=f"{len(killed) - len(alive)}/{len(killed)} exited")


@tool("url_open", "Open an http(s) URL in the default browser.", Tier.REVERSIBLE, group="apps",
      params={"url": {"type": "string", "maxLength": 2000}}, required=["url"])
def url_open(ctx: Ctx, url: str) -> Result:
    u = url.strip()
    if "://" not in u:
        u = "https://" + u
    parts = urllib.parse.urlsplit(u)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ToolError("only http and https URLs can be opened", "invalid_input")
    try:
        os.startfile(u)  # noqa: S606 — scheme restricted to http/https above
    except OSError as e:
        raise ToolError(f"could not open the browser: {e.strerror or e}", "external")
    return Result({"opened": u}, verified=None, evidence="handed to the default browser")


@tool("web_search", "Open a web search for a query in the default browser.", Tier.REVERSIBLE, group="apps",
      params={"query": {"type": "string", "maxLength": 500}}, required=["query"])
def web_search(ctx: Ctx, query: str) -> Result:
    u = "https://www.google.com/search?q=" + urllib.parse.quote_plus(query)
    os.startfile(u)  # noqa: S606
    return Result({"opened": u}, verified=None, evidence="handed to the default browser")
