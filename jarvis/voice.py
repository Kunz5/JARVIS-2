"""Voice: speech output, and control of the separate listener process.

Nothing audio-related is loaded into the core. Speaking and listening each run in their own
short-lived process, so the microphone is only ever open while such a process exists, and
switching JARVIS off kills them all.

Speech output tries, in order: a British neural voice (Microsoft's online read-aloud service via
the `edge-tts` package — free, but unofficial, so it may stop working), then the Windows
built-in synthesiser. This is a stock voice in the spirit of a calm British assistant; it is
not a copy of any actor's voice.
"""
from __future__ import annotations

import ctypes
import logging
import os
import re
import subprocess
import sys
import threading
import time
from typing import Any

from . import paths, proc

log = logging.getLogger("jarvis.voice")
DEFAULT_VOICE = "en-GB-RyanNeural"


# ---------------------------------------------------------------- synthesis + playback (run in the `say` process)
def synthesize(text: str, voice: str, rate: str = "+6%", pitch: str = "-4Hz") -> str:
    """Cloud synthesis to an mp3 file. Raises on any failure so the caller can fall back."""
    import asyncio

    import edge_tts
    out = str(paths.sub("speech") / f"say-{os.getpid()}-{int(time.time() * 1000)}.mp3")

    async def run() -> None:
        await edge_tts.Communicate(text, voice or DEFAULT_VOICE, rate=rate, pitch=pitch).save(out)
    asyncio.run(asyncio.wait_for(run(), 30))
    if not os.path.isfile(out) or os.path.getsize(out) < 800:
        raise OSError("speech service returned no audio")
    return out


def play(path: str) -> None:
    """Play an audio file through Windows MCI and block until it finishes."""
    mci = ctypes.WinDLL("winmm").mciSendStringW
    mci.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p]
    alias = f"jv{os.getpid()}"
    if mci(f'open "{path}" type mpegvideo alias {alias}', None, 0, None) != 0:
        raise OSError("Windows could not open the audio")
    try:
        mci(f"play {alias} wait", None, 0, None)
    finally:
        mci(f"close {alias}", None, 0, None)


def sapi(text: str, voice: str = "") -> None:
    script = ("Add-Type -AssemblyName System.Speech; $s=New-Object System.Speech.Synthesis.SpeechSynthesizer; "
              + (f"try {{ $s.SelectVoice('{voice.replace(chr(39), '')}') }} catch {{}}; " if voice else "")
              + "$s.Speak([Console]::In.ReadToEnd())")
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], input=text, text=True,
                   capture_output=True, creationflags=proc.NO_WINDOW, timeout=180)


def say_main(args: list[str]) -> int:
    """`python -m jarvis say [--voice X] [--out file]` — text on stdin. Exit 0 = spoken."""
    text = (sys.stdin.read() if sys.stdin else "").strip()
    if not text:
        return 1
    voice = args[args.index("--voice") + 1] if "--voice" in args else DEFAULT_VOICE
    out_only = args[args.index("--out") + 1] if "--out" in args else None
    try:
        path = synthesize(text[:3000], voice)
        if out_only:
            os.replace(path, out_only)
            return 0
        try:
            play(path)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        return 0
    except Exception as e:  # noqa: BLE001 — any cloud/playback problem: fall back to the built-in voice
        if out_only:
            print(f"synthesis failed: {e}", file=sys.stderr)
            return 2
        try:
            sapi(text[:3000])
            return 0
        except (OSError, subprocess.SubprocessError):
            return 2


# ---------------------------------------------------------------- controller (lives in the core)
def _python(windowless: bool = True) -> str:
    exe = sys.executable
    pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return pyw if windowless and os.path.isfile(pyw) else exe


class Voice:
    def __init__(self, rt: Any):
        self.rt = rt
        self._lock = threading.RLock()
        self._say: subprocess.Popen | None = None
        self._once: subprocess.Popen | None = None
        self._wake: subprocess.Popen | None = None
        self._wake_mode = "off"
        self.last_trigger = 0.0
        self.state = "idle"            # idle | listening | transcribing
        self.last_heard = ""
        self.last_error = ""

    # -- speech out
    def say(self, text: str, force: bool = False) -> bool:
        if not text.strip() or not self.rt.power.active:
            return False
        if not force and not self.rt.settings.get("voice.tts_enabled", False):
            return False
        with self._lock:
            self.stop_speaking()
            try:
                self._say = subprocess.Popen(
                    [_python(), "-m", "jarvis", "say", "--voice", self.rt.settings.get("voice.voice") or DEFAULT_VOICE],
                    cwd=str(paths.REPO), stdin=subprocess.PIPE, creationflags=proc.NO_WINDOW)
                self._say.stdin.write(text.encode("utf-8"))
                self._say.stdin.close()
                return True
            except OSError as e:
                self.last_error = f"speech could not start: {e}"
                return False

    def speaking(self) -> bool:
        return bool(self._say and self._say.poll() is None)

    def stop_speaking(self) -> None:
        with self._lock:
            if self.speaking():
                proc.kill_tree(self._say.pid)
            self._say = None

    # -- speech in
    def _spawn_listener(self, mode: str) -> subprocess.Popen:
        return subprocess.Popen([_python(), "-m", "jarvis", "listen", mode], cwd=str(paths.REPO),
                                creationflags=proc.NO_WINDOW)

    def listen_once(self) -> dict:
        """Push-to-talk: open the microphone until you stop speaking, then act on what was said."""
        self.rt.power.require_active()
        with self._lock:
            if self._once and self._once.poll() is None:
                proc.kill_tree(self._once.pid)          # pressing again cancels
                self._once = None
                self.set_state("idle")
                return {"listening": False}
            self.stop_speaking()                         # don't record our own voice
            self._once = self._spawn_listener("--once")
            return {"listening": True}

    def wake_running(self) -> bool:
        return bool(self._wake and self._wake.poll() is None)

    def hands_free(self) -> str:
        """off | claps | wake_word — how JARVIS can be summoned without touching the keyboard."""
        mode = self.rt.settings.get("voice.hands_free", "off")
        if mode not in ("off", "claps", "wake_word"):
            mode = "off"
        if mode == "off" and self.rt.settings.get("voice.wake_word", False):
            mode = "wake_word"                         # older setting name
        return mode

    def apply_wake_setting(self) -> None:
        """Start, stop or switch the always-listening process to match Settings and the master switch."""
        mode = self.hands_free() if self.rt.power.active else "off"
        with self._lock:
            if self.wake_running() and mode != self._wake_mode:
                proc.kill_tree(self._wake.pid)
                self._wake = None
            if mode != "off" and not self.wake_running():
                self._wake = self._spawn_listener("--claps" if mode == "claps" else "--wake")
            self._wake_mode = mode if self.wake_running() else "off"

    def mic_test(self) -> dict:
        """Measure the microphone level for a couple of seconds (nothing is stored or sent)."""
        self.rt.power.require_active()
        exe = _python(windowless=False)
        try:
            r = subprocess.run([exe, "-m", "jarvis", "listen", "--level"], cwd=str(paths.REPO), capture_output=True,
                               text=True, timeout=20, creationflags=proc.NO_WINDOW)
            import json
            return json.loads(r.stdout.strip().splitlines()[-1])
        except (subprocess.SubprocessError, OSError, ValueError, IndexError) as e:
            return {"error": f"microphone test failed: {e}"}

    def stop_all(self) -> None:
        """Master switch OFF / quit: no speaking, no microphone, immediately."""
        with self._lock:
            for p in (self._say, self._once, self._wake):
                if p and p.poll() is None:
                    proc.kill_tree(p.pid)
            self._say = self._once = self._wake = None
            self._wake_mode = "off"
            self.set_state("idle")

    def set_state(self, state: str, detail: str = "") -> None:
        self.state = state
        if state == "listening":
            self.last_trigger = time.time()         # when the microphone last started recording a command
        if state == "error":
            self.last_error, self.state = detail, "idle"
        self.rt.bus.publish("voice", {"state": self.state, "detail": detail})

    def microphone(self) -> str:
        if self._once and self._once.poll() is None:
            return "recording (push-to-talk)"
        if self.wake_running():
            return "open — listening for two claps" if self._wake_mode == "claps" else "open — listening for “Hey Jarvis”"
        return "off"

    def status(self) -> dict:
        return {"state": self.state, "microphone": self.microphone(), "wake_word": self.wake_running(),
                "hands_free": self._wake_mode if self.wake_running() else "off",
                "last_trigger_s_ago": round(time.time() - self.last_trigger) if self.last_trigger else None,
                "speaking": self.speaking(), "tts_enabled": bool(self.rt.settings.get("voice.tts_enabled", False)),
                "last_heard": self.last_heard, "last_error": self.last_error}

    # -- acting on what was heard
    ADDRESSED = ("A voice assistant on a laptop was triggered by a double hand-clap and then recorded the speech "
                 "below. Claps can be set off by a film, TV or people talking nearby. Decide whether the speech is "
                 "a request, command or question addressed to the assistant (YES), or background conversation, "
                 "film or TV dialogue, or a meaningless fragment (NO). Reply with exactly YES or NO.")

    def meant_for_me(self, text: str) -> bool:
        """For clap-triggered speech: was it actually said to JARVIS? Fails open (True) if the
        model is unreachable - approvals still guard anything consequential."""
        try:
            r = self.rt.gateway.chat([{"role": "system", "content": self.ADDRESSED},
                                      {"role": "user", "content": text[:500]}],
                                     tier="fast", max_tokens=400, temperature=0)
        except Exception as e:  # noqa: BLE001 — a classifier failure must not swallow a real command
            log.info("addressed-check unavailable (%s); acting on: %s", e, text[:80])
            return True
        return not re.search(r"\bNO\b", r["content"].strip().upper()[:20])

    def heard(self, text: str, source: str = "push") -> dict:
        """Route a spoken command exactly like a typed one, then answer aloud.
        source: push (you pressed the key), wake (you said the wake word), claps (hands-free)."""
        self.rt.power.require_active()
        text = " ".join(text.split()).strip(" .")
        self.last_heard = text
        self.set_state("idle", text)
        if len(text) < 2:
            return {"ignored": True}
        low = text.lower()
        if low in ("stop", "cancel", "never mind", "nevermind", "be quiet", "quiet"):
            self.stop_speaking()
            return {"stopped": True}
        items = self.rt.router.suggest(text)
        top = items[0] if items else None
        strong = top and top["kind"] != "ai" and top["score"] >= 100 and top["action"]["type"] in ("tool", "workflow", "builtin")
        if source == "claps" and not strong:
            # A clap can come from a film. Only act on speech that was plausibly said to JARVIS.
            if len(re.findall(r"[A-Za-z']+", text)) < 3 or not self.meant_for_me(text):
                self.set_state("idle", f"Ignored — that didn't sound like it was meant for me: “{text[:80]}”")
                log.info("ignored clap-triggered speech: %s", text[:120])
                return {"ignored": True, "text": text, "reason": "not addressed to JARVIS"}
        action = top["action"] if strong else {"type": "ai", "text": text}
        result = self.rt.router.execute(action, text)
        if result.get("task_id"):
            threading.Thread(target=self._report, args=(result["task_id"],), name="voice-report", daemon=True).start()
        elif result.get("message"):
            self.say(result["message"], force=True)
        return {"text": text, "action": action.get("tool") or action.get("slug") or action["type"], **result}

    def _report(self, task_id: str) -> None:
        try:
            t = self.rt.engine.wait(task_id, 90)
            if not t:
                return
            if t["state"] == "awaiting_approval":
                line = "That needs your approval. I've put it on screen."
                self.rt.show_ui("main", f"activity:{task_id}")
            elif t["state"] == "completed":
                res = t.get("result") or {}
                line = (res.get("answer") or "Done.")[:600]
            elif t["state"] == "failed":
                line = "That didn't work. " + (t.get("error") or "")[:160]
            elif t["state"] == "cancelled":
                line = "Cancelled."
            else:
                line = "Still working on it."
            self.say(line, force=True)
        finally:
            self.rt.db.close_thread()
