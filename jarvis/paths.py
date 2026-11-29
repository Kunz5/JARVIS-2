"""Filesystem locations used by JARVIS. Everything mutable lives under home()."""
from __future__ import annotations

import os
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
UI_DIR = REPO / "ui"
BUILTIN_WORKFLOWS = REPO / "workflows"


def home() -> Path:
    """Data directory. Override with JARVIS_HOME (used by the test suite)."""
    # Deliberately NOT under AppData: packaged apps (such as the Claude desktop app) get their
    # AppData writes silently redirected to a private per-app copy, which would give JARVIS two
    # different data folders depending on who launched it. A folder next to the code is the same
    # for everyone.
    override = os.environ.get("JARVIS_HOME")
    base = Path(override) if override else REPO / "data"
    base.mkdir(parents=True, exist_ok=True)
    return base


def sub(name: str) -> Path:
    p = home() / name
    p.mkdir(parents=True, exist_ok=True)
    return p


def db_path() -> Path:
    return home() / "jarvis.db"


def index_path() -> Path:
    return home() / "index.db"


def settings_path() -> Path:
    return home() / "settings.json"


def state_path() -> Path:
    return home() / "state.json"


def pid_path() -> Path:
    return home() / "core.pid"


def log_path() -> Path:
    return sub("logs") / "jarvis.log"


def workflows_dir() -> Path:
    return sub("workflows")
