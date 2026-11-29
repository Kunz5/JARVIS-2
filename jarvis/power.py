"""Master power state: ACTIVE / SUSPENDED (EXITED = process gone).

The state file is the single source of truth and is written before any side effects, so a crash
or restart can never be mistaken for permission to resume. Nothing here touches the network or AI.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Callable

from . import paths

ACTIVE = "active"
SUSPENDED = "suspended"


class Suspended(RuntimeError):
    """Raised when an operation is attempted while JARVIS is switched off."""


def read_state(path: Path | None = None) -> str:
    try:
        data = json.loads((path or paths.state_path()).read_text("utf-8"))
        return SUSPENDED if data.get("power") == SUSPENDED else ACTIVE
    except (OSError, json.JSONDecodeError):
        return ACTIVE


def write_state(state: str, path: Path | None = None) -> None:
    p = path or paths.state_path()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"power": state, "changed_at": time.time()}), "utf-8")
    os.replace(tmp, p)


class Power:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._state = read_state()
        self._on_change: list[Callable[[str], None]] = []

    @property
    def state(self) -> str:
        return self._state

    @property
    def active(self) -> bool:
        return self._state == ACTIVE

    def require_active(self) -> None:
        if self._state != ACTIVE:
            raise Suspended("JARVIS is switched off")

    def on_change(self, fn: Callable[[str], None]) -> None:
        self._on_change.append(fn)

    def set(self, state: str) -> bool:
        """Persist then apply. Returns True when the state actually changed."""
        if state not in (ACTIVE, SUSPENDED):
            raise ValueError(state)
        with self._lock:
            if state == self._state:
                return False
            write_state(state)
            self._state = state
            for fn in list(self._on_change):
                try:
                    fn(state)
                except Exception:
                    import logging
                    logging.getLogger("jarvis.power").exception("power listener failed")
            return True
