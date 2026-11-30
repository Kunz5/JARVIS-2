"""Permission model: action tiers, per-origin policy, and filesystem path guard.

Decisions are made here, in deterministic code. Model output never reaches this module except
as the (tool, args) being judged, so an AI cannot talk its way past it.
"""
from __future__ import annotations

import fnmatch
import os
from enum import IntEnum
from pathlib import Path

from . import paths


class Tier(IntEnum):
    READ = 0           # observes only
    REVERSIBLE = 1     # changes that are trivially undone (open app, create new file, focus window)
    CONSEQUENTIAL = 2  # runs code, overwrites, bulk changes, sends something
    DESTRUCTIVE = 3    # deletes or kills


TIER_NAMES = ["read", "reversible", "consequential", "destructive"]
ORIGINS = ("user", "workflow", "schedule", "ai", "agent")

ALLOW, ASK, DENY = "allow", "ask", "deny"
_RANK = {ALLOW: 0, ASK: 1, DENY: 2}


class PermissionDenied(Exception):
    pass


def decide(settings, tool: str, tier: Tier, origin: str, trusted_workflow: bool = False,
           private: bool = False) -> str:
    """Return allow | ask | deny for one concrete invocation."""
    if private and origin == "agent" and not settings.get("permissions.agents_may_read_private", False):
        # Mail, calendar and documents: an outside agent must ask, even though it is "only" reading.
        override = settings.get("permissions.tool_overrides", {}).get(tool)
        return DENY if override == DENY else ASK
    policy = settings.get("permissions.policy", {})
    row = policy.get(origin) or policy.get("agent") or [ALLOW, ASK, ASK, ASK]
    decision = row[int(tier)] if int(tier) < len(row) else ASK
    # A workflow file the user marked trusted may run consequential steps unattended.
    # Destructive steps always need a human, whatever the file says.
    if origin in ("workflow", "schedule", "user") and trusted_workflow and tier == Tier.CONSEQUENTIAL:
        decision = ALLOW
    if tier == Tier.DESTRUCTIVE and decision == ALLOW:
        decision = ASK
    unattended = origin == "ai" and settings.get("permissions.ai_unattended", False)
    if origin in ("ai", "agent") and tier >= Tier.CONSEQUENTIAL and decision == ALLOW and not unattended:
        decision = ASK  # outside agents never run consequential actions unattended; JARVIS's own AI only if you chose so
    override = settings.get("permissions.tool_overrides", {}).get(tool)
    if override in _RANK and _RANK[override] > _RANK[decision]:
        decision = override  # overrides can only tighten
    return decision


# ---------------------------------------------------------------- path guard
_SENSITIVE_NAMES = [
    ".env", ".env.*", "*.pem", "*.key", "*.pfx", "*.p12", "id_rsa*", "id_ed25519*", "*.kdbx",
    "*token*.json", "*credential*", "*secret*", ".git-credentials", ".netrc", "ntuser*",
    "*.token", "login data*", "cookies", "cookies.*", "wallet.dat",
]


def _norm(p: str | os.PathLike) -> str:
    return os.path.normcase(os.path.abspath(os.path.expandvars(os.path.expanduser(str(p)))))


def _denied_roots() -> list[str]:
    env = os.environ
    home = str(Path.home())
    roots = [
        env.get("SystemRoot", r"C:\Windows"), env.get("ProgramFiles", r"C:\Program Files"),
        env.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), env.get("ProgramData", r"C:\ProgramData"),
        os.path.join(home, "AppData"), os.path.join(home, ".ssh"), os.path.join(home, ".gnupg"),
        os.path.join(home, ".aws"), os.path.join(home, ".azure"), os.path.join(home, ".claude"),
        os.path.join(home, ".codex"), os.path.join(home, ".config"), str(paths.home()),
    ]
    return [_norm(r) for r in roots]


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("\\") + "\\")


def is_sensitive(path: str | os.PathLike) -> bool:
    name = os.path.basename(str(path)).lower()
    return any(fnmatch.fnmatch(name, pat) for pat in _SENSITIVE_NAMES)


def check_path(settings, path: str | os.PathLike, write: bool, origin: str = "agent") -> str:
    """Validate a path for a tool. Returns the absolute path or raises PermissionDenied."""
    if not str(path).strip():
        raise PermissionDenied("empty path")
    raw = os.path.abspath(os.path.expandvars(os.path.expanduser(str(path))))
    if raw.startswith("\\\\"):
        raise PermissionDenied("network (UNC) paths are not permitted")
    real = _norm(os.path.realpath(raw))  # resolves symlinks/junctions so they cannot escape the guard
    for root in _denied_roots():
        if _inside(real, root):
            raise PermissionDenied(f"path is in a protected location: {raw}")
    if origin in ("ai", "agent") and is_sensitive(real):
        raise PermissionDenied(f"path looks like a credential or secret file: {raw}")
    if write:
        # JARVIS may not rewrite itself: its own program folder is read-only to every tool.
        repo = _norm(paths.REPO)
        if _inside(real, repo) and not _inside(real, os.path.join(repo, ".test-scratch")):
            raise PermissionDenied(f"path is inside JARVIS's own program folder: {raw}")
        roots = [_norm(r) for r in settings.get("permissions.write_roots", [])]
        if not any(_inside(real, r) for r in roots):
            raise PermissionDenied(f"path is outside the writable roots: {raw}")
    return raw
