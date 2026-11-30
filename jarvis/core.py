"""Runtime: owns every subsystem and the three operating states.

ACTIVE     everything permitted is running
SUSPENDED  tray + toggle hotkey + UI remain; no tasks, automations, bridge, or network
EXITED     process gone (Quit)
"""
from __future__ import annotations

import gc
import logging
import logging.handlers
import os
import secrets as pysecrets
import subprocess
import sys
import threading
import time
from typing import Any

from . import __version__, agent, config, paths, power, secrets, tools, workflows
from .db import DB
from .engine import Engine
from .events import EventBus
from .gateway import Gateway
from .index import FileIndex
from .router import Router
from .triggers import Triggers
from .learning import Learning
from .voice import Voice

log = logging.getLogger("jarvis.core")


def setup_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    if root.handlers:
        return
    h = logging.handlers.RotatingFileHandler(paths.log_path(), maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(h)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))


class Runtime:
    def __init__(self, headless: bool = False):
        self.headless = headless
        self.started_at = time.time()
        self.settings = config.Settings()
        setup_logging(self.settings.get("logging.level", "INFO"))
        self.db = DB(paths.db_path())
        self.bus = EventBus()
        self.power = power.Power()
        tools.load_all()
        self.index = FileIndex(self.settings)
        self.engine = Engine(self)
        self.gateway = Gateway(self)
        self.router = Router(self)
        self.triggers = Triggers(self)
        self.voice = Voice(self)
        self.learning = Learning(self)
        from .telegram import Telegram
        self.telegram = Telegram(self)
        self.shell: Any = None
        self.server: Any = None
        self._quit = threading.Event()
        self._ui_proc: subprocess.Popen | None = None
        self._ui_lock = threading.Lock()
        self._wf_cache: tuple[float, list[dict], list[dict]] | None = None
        self._warmed = False
        self.ui_token = pysecrets.token_urlsafe(32)
        self.agent_token = self._agent_token()
        self.power.on_change(self._apply_power)

    # ------------------------------------------------------------------ tokens
    @staticmethod
    def _agent_token(rotate: bool = False) -> str:
        tok = None if rotate else secrets.get_secret("bridge/agent-token")
        if not tok:
            tok = pysecrets.token_urlsafe(32)
            secrets.set_secret("bridge/agent-token", tok)
        return tok

    def rotate_agent_token(self) -> str:
        self.agent_token = self._agent_token(rotate=True)
        return self.agent_token

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        from .server import ApiServer
        workflows.install_builtin()
        interrupted = self.engine.recover()
        (paths.home() / "ui.token").write_text(self.ui_token, "utf-8")
        paths.pid_path().write_text(str(os.getpid()), "utf-8")
        self.server = ApiServer(self)
        self.server.start()
        if not self.headless:
            self._start_shell()
        if self.power.active:
            self.triggers.start()
            self.learning.start()
            self.voice.apply_wake_setting()
            self.telegram.start()
        log.info("JARVIS %s started (pid %s, %s, port %s)", __version__, os.getpid(), self.power.state, self.server.port)
        if interrupted:
            self.notify("JARVIS restarted", f"{interrupted} task(s) were interrupted and are paused. Nothing resumes on its own.")

    def _start_shell(self) -> None:
        from . import win32
        icons = paths.sub("icons")
        on, off = str(icons / "on.ico"), str(icons / "off.ico")
        win32.write_icon(on, (124, 156, 255))
        win32.write_icon(off, (140, 140, 148), hollow=True)
        self.shell = win32.ShellHost(on, off, self._on_hotkey, self._on_menu, self._menu)
        self.shell.start()
        self._apply_shell_state()

    def _hotkeys(self) -> dict[str, str]:
        hk = self.settings.get("hotkeys", {})
        # Switched off: only the power toggle stays registered, so JARVIS can be switched back on.
        return {"toggle_power": hk.get("toggle_power", "")} if not self.power.active else \
            {"palette": hk.get("palette", ""), "palette_alt": hk.get("palette_alt", ""),
             "toggle_power": hk.get("toggle_power", ""), "voice": hk.get("voice", "")}

    def _apply_shell_state(self) -> None:
        if not self.shell:
            return
        self.shell.set_hotkeys({k: v for k, v in self._hotkeys().items() if v})
        self.shell.failed.pop("palette_alt", None)                # the extra shortcut is a bonus, not an error
        if self.power.active and "palette" in self.shell.failed:
            # The preferred shortcut belongs to another program: walk the fallbacks and say which one won.
            first_error = self.shell.failed["palette"]
            fallbacks = self.settings.get("hotkeys.palette_fallback") or []
            for fb in ([fallbacks] if isinstance(fallbacks, str) else fallbacks):
                self.shell.set_hotkeys({**{k: v for k, v in self._hotkeys().items() if v}, "palette": fb})
                self.shell.failed.pop("palette_alt", None)
                if "palette" in self.shell.registered:
                    self.shell.failed["palette_preferred"] = f"{first_error}; using {fb} instead"
                    break
        self.shell.set_active(self.power.active, "JARVIS — on" if self.power.active else "JARVIS — off")

    def run_forever(self) -> None:
        self._quit.wait()
        self.shutdown()

    def request_quit(self) -> None:
        self._quit.set()

    def shutdown(self) -> None:
        log.info("shutting down")
        self.voice.stop_all()
        self.telegram.stop()
        self.learning.stop()
        self.triggers.stop()
        self.engine.shutdown()
        self.bus.publish("ui.exit", {})
        if self._ui_proc and self._ui_proc.poll() is None:
            try:
                self._ui_proc.wait(2)
            except subprocess.TimeoutExpired:
                self._ui_proc.kill()
        if self.server:
            self.server.stop()
        if self.shell:
            self.shell.stop()
        for p in (paths.pid_path(), paths.home() / "ui.token"):
            try:
                p.unlink()
            except OSError:
                pass

    # ------------------------------------------------------------------ power
    def set_power(self, on: bool) -> bool:
        return self.power.set(power.ACTIVE if on else power.SUSPENDED)

    def _apply_power(self, state: str) -> None:
        """Runs synchronously inside Power.set, after the new state is already on disk."""
        if state == power.SUSPENDED:
            self.voice.stop_all()          # microphone closed, speech stopped
            self.telegram.stop()           # phone bridge closed
            self.learning.stop()           # no more activity observation
            self.triggers.stop()
            self.engine.suspend_all()
            self._apply_shell_state()
            self.bus.publish("power", {"state": state})
            gc.collect()
            log.info("SUSPENDED: tasks stopped, automations off, bridge closed")
            if self.shell:
                self.shell.notify("JARVIS is off", "Nothing will run until you switch it back on.", quiet=True)
        else:
            self._apply_shell_state()
            self.triggers.start()
            self.learning.start()
            self.voice.apply_wake_setting()
            self.telegram.start()
            self.bus.publish("power", {"state": state})
            log.info("ACTIVE")
            paused = self.db.one("SELECT COUNT(*) n FROM tasks WHERE state='paused'")["n"]
            if self.shell:
                self.shell.notify("JARVIS is on", f"{paused} paused task(s) are waiting for you to resume them."
                                  if paused else "Ready.", quiet=True)

    # ------------------------------------------------------------------ shell callbacks
    def _on_hotkey(self, name: str) -> None:
        if name in ("palette", "palette_alt") and self.power.active:
            self.show_ui("palette")
        elif name == "toggle_power":
            self.set_power(not self.power.active)
        elif name == "voice" and self.power.active:
            self.voice.listen_once()

    def _menu(self) -> list[tuple[str, str]]:
        on = self.power.active
        items = [("Open JARVIS", "open")]
        if on:
            items.append(("Command palette", "palette"))
        items += [("-", ""), ("Disable JARVIS" if on else "Enable JARVIS", "toggle"), ("-", ""), ("Quit JARVIS", "quit")]
        return items

    def _on_menu(self, action: str) -> None:
        if action == "open":
            self.show_ui("main")
        elif action == "palette":
            self.show_ui("palette")
        elif action == "toggle":
            self.set_power(not self.power.active)
        elif action == "quit":
            self.request_quit()

    # ------------------------------------------------------------------ UI host
    def ui_running(self) -> bool:
        return bool(self._ui_proc and self._ui_proc.poll() is None)

    def show_ui(self, window: str, page: str | None = None) -> None:
        from . import win32
        with self._ui_lock:
            if self.ui_running() and self.bus.subscriber_count() > 0:
                win32.allow_foreground(self._ui_proc.pid)
                self.bus.publish("ui.show", {"window": window, "page": page})
            elif self.ui_running():
                return  # still starting up; its --show argument will be honoured
            else:
                exe = sys.executable
                pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
                cmd = [pyw if os.path.isfile(pyw) else exe, "-m", "jarvis", "ui", "--show", window]
                if page:
                    cmd += ["--page", page]
                self._ui_proc = subprocess.Popen(cmd, cwd=str(paths.REPO), creationflags=0x08000000)  # noqa: S603
                win32.allow_foreground(self._ui_proc.pid)
        if window == "palette" and not self._warmed:
            self._warmed = True
            threading.Thread(target=self._warm, name="warm", daemon=True).start()

    def _warm(self) -> None:
        """First palette use: load catalogues, and refresh the file index if it is stale and the
        machine is not busy. Triggered by the user opening the palette, never by a timer."""
        self.router.warm()
        if self.power.active and self.index.is_stale() and not self.busy():
            self.index.refresh(busy=self.busy)
        self.db.close_thread()
        self.index.db.close_thread()

    # ------------------------------------------------------------------ services used by subsystems
    def notify(self, title: str, message: str, quiet: bool = False, force: bool = False) -> None:
        self.bus.publish("notification", {"title": title, "message": message})
        if not self.power.active and not force:
            return
        if self.shell and (force or self.settings.get("notifications.enabled", True)):
            self.shell.notify(title, message, quiet)

    def busy(self) -> bool:
        """True when the laptop is under load and optional work should step aside."""
        try:
            import psutil
            cpu = psutil.cpu_percent(interval=None)
            mem = psutil.virtual_memory().percent
        except Exception:  # noqa: BLE001
            return False
        return cpu >= float(self.settings.get("resources.busy_cpu_percent", 70)) or \
            mem >= float(self.settings.get("resources.busy_mem_percent", 90))

    def workflow_list(self) -> list[dict]:
        d = paths.workflows_dir()
        stamp = max([d.stat().st_mtime] + [p.stat().st_mtime for p in d.glob("*") if p.suffix in (".toml", ".json")])
        if not self._wf_cache or self._wf_cache[0] != stamp:
            wfs, errors = workflows.load_all(set(tools.REGISTRY))
            self._wf_cache = (stamp, wfs, errors)
        return self._wf_cache[1]

    def workflow_errors(self) -> list[dict]:
        self.workflow_list()
        return self._wf_cache[2] if self._wf_cache else []

    def run_workflow(self, slug: str, origin: str = "user", inputs: dict | None = None,
                     trigger: dict | None = None, idem_key: str | None = None) -> dict:
        wf = next((w for w in self.workflow_list() if w["slug"] == slug or w["name"].lower() == slug.lower()), None)
        if wf is None:
            raise tools.ToolError(f"no workflow named '{slug}'", "not_found")
        merged = {**wf.get("inputs", {}), **(inputs or {})}
        # An agent may start a workflow, but it then runs under the agent's (stricter) policy.
        run_origin = origin if origin in ("agent", "ai", "schedule") else "workflow"
        trusted = wf["trusted"] and run_origin in ("workflow", "schedule")
        return self.engine.submit(wf["name"], wf["steps"], run_origin, kind="workflow", workflow=wf["slug"],
                                  trusted=trusted, inputs=merged, trigger=trigger, idem_key=idem_key)

    def ask_ai(self, text: str, context_tool: dict | None = None, title: str | None = None) -> dict:
        def job(task_id: str, cancel: threading.Event) -> dict:
            context = None
            if context_tool:
                r = self.engine.inline_step(task_id, context_tool["tool"], context_tool.get("args", {}), "user", cancel)
                context = r.get("output") if r.get("ok") else {"collection_error": r.get("error")}
            result = agent.run(self, task_id, cancel, text, context)
            self.learning.after_exchange(text, result.get("answer", ""))
            return result
        return self.engine.run_callable(title or text, "user", job, kind="ai")

    def status(self) -> dict:
        try:
            import psutil
            rss = round(psutil.Process().memory_info().rss / 1048576, 1)
        except Exception:  # noqa: BLE001
            rss = None
        on = self.power.active
        return {
            "version": __version__, "power": self.power.state, "pid": os.getpid(),
            "uptime_s": int(time.time() - self.started_at), "core_memory_mb": rss,
            "tasks": self.engine.counts(),
            "automations": self.triggers.describe(),
            "hotkeys": {"registered": getattr(self.shell, "registered", {}), "failed": getattr(self.shell, "failed", {})},
            "bridge": {"open": on, "port": self.server.port if self.server else None},
            "ai": {"configured": self.gateway.configured(), "enabled": self.settings.get("ai.enabled", True)},
            "access": {
                "microphone": self.voice.microphone(),
                "activity_observation": "on — app and window titles only" if self.learning.observing() else "off",
                "network": "only cloud AI requests you start" if on else "none while off",
                "background_tasks": self.engine.counts().get("running_now", 0),
            },
            "voice": self.voice.status(),
            "learning": self.learning.status(),
            "ui_host_running": self.ui_running(),
            "index": self.index.stats(),
        }
