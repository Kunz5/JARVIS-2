"""Settings: JSON on disk, deep-merged over defaults, atomic writes."""
from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any

from . import paths


def _existing(*candidates: str) -> list[str]:
    """Existing folders, de-duplicated. '@name' means a Windows known folder (follows redirection)."""
    from . import win32
    out, seen = [], set()
    for c in candidates:
        p = win32.known_folder(c[1:]) if c.startswith("@") else os.path.expandvars(os.path.expanduser(c))
        p = os.path.normpath(p)
        if os.path.isdir(p) and os.path.normcase(p) not in seen:
            seen.add(os.path.normcase(p))
            out.append(p)
    return out


def defaults() -> dict[str, Any]:
    return {
        "api": {"port": 47800},
        "hotkeys": {
            "palette": "ctrl+shift+space",           # always this, so it never changes between starts
            "palette_alt": "alt+space",              # an extra, registered only when no other program holds it
            "palette_fallback": ["alt+j", "ctrl+alt+j"],
            "toggle_power": "ctrl+alt+shift+j",
            "voice": "ctrl+shift+j",
        },
        "ui": {"keep_warm_minutes": 5, "reduced_motion": False},
        "startup": {"launch_with_windows": False},
        "notifications": {"enabled": True},
        "index": {
            "roots": _existing("@desktop", "@documents", "@downloads", "@pictures", "@videos",
                               "~/Desktop", "~/Documents", "~/Downloads"),
            "exclude_dirs": ["node_modules", ".git", ".venv", "venv", "__pycache__", "AppData",
                             "$RECYCLE.BIN", "System Volume Information", ".cache", "dist", "build",
                             "site-packages", ".gradle", ".idea", "original-backup"],
            "max_files": 400000,
            "stale_hours": 12,
        },
        "projects": {
            "roots": _existing("~", "@documents", "@desktop", "@downloads", "~/Documents", "~/Desktop", "D:/"),
            "commands": {},  # {"project name": {"test": ["python","-m","pytest"]}} — user-approved
        },
        "ai": {
            "enabled": True,
            "order": ["groq", "gemini", "openrouter", "mistral", "nvidia", "sambanova"],   # free tiers only; Cerebras left out (no free tier for this user)
            "request_timeout_s": 45,
            "max_tool_rounds": 14,
            "providers": {
                "groq": {"base_url": "https://api.groq.com/openai/v1",
                         "fast": "openai/gpt-oss-20b", "strong": "openai/gpt-oss-120b"},
                "cerebras": {"base_url": "https://api.cerebras.ai/v1",
                             "fast": "llama3.1-8b", "strong": "llama-3.3-70b"},
                "gemini": {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                           "fast": "gemini-3.5-flash-lite", "strong": "gemini-3.8-flash"},
                # Added untested: each is verified with a tool-calling test once you save its key.
                "mistral": {"base_url": "https://api.mistral.ai/v1",
                            "fast": "mistral-small-latest", "strong": "mistral-medium-latest"},
                "nvidia": {"base_url": "https://integrate.api.nvidia.com/v1",
                           "fast": "meta/llama-3.1-8b-instruct", "strong": "meta/llama-3.3-70b-instruct"},
                "sambanova": {"base_url": "https://api.sambanova.ai/v1",
                              "fast": "Meta-Llama-3.1-8B-Instruct", "strong": "Meta-Llama-3.3-70B-Instruct"},
                "openrouter": {"base_url": "https://openrouter.ai/api/v1",
                               "fast": "meta-llama/llama-3.3-70b-instruct:free",
                               "strong": "meta-llama/llama-3.3-70b-instruct:free"},
            },
        },
        "permissions": {
            # allow | ask | deny, per origin and tier (read, reversible, consequential, destructive)
            "policy": {
                "user":     ["allow", "allow", "ask", "ask"],
                "workflow": ["allow", "allow", "ask", "ask"],
                "schedule": ["allow", "allow", "ask", "ask"],
                "ai":       ["allow", "allow", "ask", "ask"],
                "agent":    ["allow", "allow", "ask", "ask"],
            },
            "tool_overrides": {},  # {"tool_name": "deny" | "ask"} — can only tighten
            "agents_may_read_private": False,  # mail/calendar/Drive reads by outside agents ask first
            "write_roots": _existing("~", "D:/"),
            "approval_timeout_minutes": 30,
        },
        "resources": {"busy_cpu_percent": 70, "busy_mem_percent": 90, "max_parallel_tasks": 3},
        "voice": {"tts_enabled": True, "voice": "en-GB-RyanNeural", "wake_word": False,
                  "hands_free": "off", "clap_sensitivity": 5,   # hands_free: off | claps | wake_word
                  "stt_model": "whisper-large-v3-turbo", "language": "en"},
        "learning": {"remember": True, "observe_activity": True},
        "logging": {"level": "INFO"},
    }


def _merge(base: dict, over: dict) -> dict:
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def _diff(value: dict, base: dict) -> dict:
    """The parts of `value` that differ from `base` (recursively)."""
    out: dict = {}
    for k, v in value.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            sub = _diff(v, base[k])
            if sub:
                out[k] = sub
        elif k not in base or base[k] != v:
            out[k] = v
    return out


class Settings:
    def __init__(self, path: Path | None = None):
        self._path = path or paths.settings_path()
        self._lock = threading.RLock()
        self._data = defaults()
        self.load()

    def load(self) -> None:
        with self._lock:
            self._data = defaults()
            self._overrides: dict = {}
            try:
                # Only what differs from the defaults is the user's choice; everything else follows
                # the defaults, so improved defaults reach existing installs.
                self._overrides = _diff(json.loads(self._path.read_text("utf-8")), self._data)
                self._data = _merge(self._data, copy.deepcopy(self._overrides))
            except FileNotFoundError:
                pass
            except (json.JSONDecodeError, OSError):
                # Corrupt settings must never take the runtime down; keep defaults, keep the file.
                bad = self._path.with_suffix(".corrupt.json")
                try:
                    os.replace(self._path, bad)
                except OSError:
                    pass

    def get(self, dotted: str, default: Any = None) -> Any:
        with self._lock:
            node: Any = self._data
            for part in dotted.split("."):
                if not isinstance(node, dict) or part not in node:
                    return default
                node = node[part]
            return copy.deepcopy(node)

    def all(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._data)

    def update(self, patch: dict) -> dict:
        with self._lock:
            _merge(self._data, copy.deepcopy(patch))
            self._overrides = _diff(self._data, defaults())
            self._save()
            return copy.deepcopy(self._data)

    def set(self, dotted: str, value: Any) -> None:
        patch: dict = {}
        node = patch
        parts = dotted.split(".")
        for p in parts[:-1]:
            node[p] = {}
            node = node[p]
        node[parts[-1]] = value
        self.update(patch)

    def _save(self) -> None:
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._overrides, indent=2), "utf-8")
        os.replace(tmp, self._path)
