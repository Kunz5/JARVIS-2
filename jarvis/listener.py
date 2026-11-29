"""Microphone process: push-to-talk (`--once`), two claps (`--claps`), wake word (`--wake`).

Runs outside the core so audio libraries and the open microphone only exist while this process
does. Speech is transcribed in the cloud (Groq Whisper). The hands-free triggers are detected
locally, so nothing is uploaded until you clap twice (or say the wake word). The process exits
as soon as the core goes away or JARVIS is switched off.
"""
from __future__ import annotations

import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
import wave

from . import client, config, secrets

RATE = 16000
BLOCK = 1280                      # 80 ms
WAKE_MODEL = "hey_jarvis"
WAKE_THRESHOLD = 0.5


class ClapDetector:
    """Detects two hand claps in quick succession from a 16 kHz mono stream.

    A clap is a very short, sharp, broadband burst: the level jumps well above the room's
    background within a hundredth of a second, carries a lot of high-frequency energy, and has
    died away again within about a fifth of a second. Speech, music, thumps and steady noise fail
    at least one of those tests. Two such bursts 0.12-0.8 s apart are the trigger.

    Film and TV audio is full of single sharp sounds (knocks, footsteps, on-screen claps) inside
    continuous dialogue or music, so a pair must also look deliberate:
      * the room is quiet for 0.3 s before the first clap,
      * nothing else happens between the two claps,
      * the two claps are of similar loudness (within 3x).
    """

    HOP = RATE // 100                 # analyse in 10 ms steps

    def __init__(self, sensitivity: int = 5):
        s = max(1, min(10, int(sensitivity)))
        self.min_level = 4500.0 * (0.72 ** (s - 1))     # 1 = only loud claps ... 10 = soft claps
        self.floor = 120.0
        self.prev = 0.0
        self.t = 0.0
        self.event: dict | None = None
        self.claps: list[dict] = []
        self.cooldown_until = 0.0
        self.last_busy = -10.0                            # last moment something other than a clap was audible
        self.tail_until = 0.0
        self._tail = None
        self.last = {"claps_seen": 0, "peak": 0.0, "rejected": 0}       # for diagnostics

    def feed(self, samples) -> bool:
        """Feed int16 samples. Returns True at the moment a double clap is confirmed."""
        import numpy as np
        x = samples.astype(np.float32)
        if self._tail is not None and len(self._tail):
            x = np.concatenate([self._tail, x])
        usable = len(x) - len(x) % self.HOP
        self._tail = x[usable:]
        fired = False
        for i in range(0, usable, self.HOP):
            if self._hop(x[i:i + self.HOP], np):
                fired = True
        return fired

    def _hop(self, h, np) -> bool:
        self.t += self.HOP / RATE
        level = float(np.sqrt(np.mean(h * h)))
        sharp = float(np.sqrt(np.mean(np.diff(h) ** 2))) / (level + 1e-6)   # ~1.4 for noise, ~0.1 for a low hum
        self.last["peak"] = max(self.last["peak"] * 0.999, level)
        fired = False
        if self.event is None:
            onset = (level > max(self.floor * 5.0, self.min_level)
                     and level > 2.5 * max(self.prev, self.floor) and sharp > 0.35)
            if onset and self.t >= self.cooldown_until:
                self.event = {"start": self.t, "peak": level, "hops": 1, "quiet_before": self.t - self.last_busy}
            else:
                if level > max(self.floor * 4.0, self.min_level * 0.25) and self.t >= self.tail_until:
                    self.last_busy = self.t                    # speech, music, anything that isn't room tone
                self.floor = 0.97 * self.floor + 0.03 * min(level, self.floor * 3.0)   # track the room slowly
        else:
            ev = self.event
            ev["peak"] = max(ev["peak"], level)
            ev["hops"] += 1
            decayed = level < ev["peak"] * 0.2
            if decayed or ev["hops"] >= 25:
                self.event = None
                if decayed and ev["hops"] <= 18:               # gone again within 180 ms: that was a clap
                    self.tail_until = self.t + 0.15            # its fading echo is not "something else"
                    fired = self._clap({**ev, "end": self.t})
                else:
                    self.last_busy = self.t                    # a long sound: not a clap, and the room isn't quiet
        self.prev = level
        return fired

    def _clap(self, clap: dict) -> bool:
        self.last["claps_seen"] += 1
        at = clap["start"]
        self.claps = [c for c in self.claps if at - c["start"] <= 0.8]
        for first in self.claps:
            gap = at - first["start"]
            if not 0.12 <= gap <= 0.8:
                continue
            similar = max(first["peak"], clap["peak"]) <= 3.0 * min(first["peak"], clap["peak"])
            deliberate = first["quiet_before"] >= 0.3 and self.last_busy < first["end"]
            if similar and deliberate:
                self.claps = []
                self.cooldown_until = at + 1.5
                return True
            self.last["rejected"] += 1
        self.claps.append(clap)
        return False


def _core(state: str, detail: str = "") -> bool:
    """Tell the core what the microphone is doing. False = core gone or switched off: stop."""
    try:
        status, payload = client.request("POST", "/api/voice/state", {"state": state, "detail": detail}, timeout=5)
        return status == 200 and (payload or {}).get("power") == "active"
    except client.NotRunning:
        return False


def _wav(samples) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(samples.tobytes())
    return buf.getvalue()


def transcribe(wav: bytes, settings: config.Settings | None = None) -> str:
    """Speech → text through the configured cloud model. Raises RuntimeError with a readable reason."""
    settings = settings or config.Settings()
    key = secrets.get_secret("ai/groq")
    if not key:
        raise RuntimeError("voice input needs a Groq API key (Settings → AI providers)")
    base = settings.get("ai.providers.groq.base_url", "https://api.groq.com/openai/v1").rstrip("/")
    model = settings.get("voice.stt_model", "whisper-large-v3-turbo")
    boundary = "jarvis" + os.urandom(10).hex()
    parts = []
    for name, value in (("model", model), ("response_format", "json"), ("language", settings.get("voice.language", "en")),
                        ("temperature", "0")):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="speech.wav"\r\n'
                 f"Content-Type: audio/wav\r\n\r\n".encode() + wav + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(base + "/audio/transcriptions", data=b"".join(parts), headers={
        "Authorization": f"Bearer {key}", "Content-Type": f"multipart/form-data; boundary={boundary}",
        "User-Agent": "jarvis-runtime/2.0"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:  # noqa: S310 — https endpoint from settings
            return (json.loads(r.read()).get("text") or "").strip()
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", {}).get("message", "")
        except (json.JSONDecodeError, OSError, AttributeError):
            msg = ""
        raise RuntimeError(f"transcription failed ({e.code}): {msg[:160]}") from None
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(f"could not reach the transcription service: {getattr(e, 'reason', e)}") from None


def open_stream(sd):
    """Open the default microphone and discard its first moments: Windows hands back pure
    silence for a fraction of a second after a device opens, which would poison the noise floor."""
    stream = sd.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=BLOCK)
    stream.start()
    stream.read(int(RATE * 0.3))
    return stream


def capture(stream, np, max_seconds: float = 14.0, start_timeout: float = 6.0, silence_seconds: float = 1.1):
    """Record one utterance: wait for speech, stop after a pause.
    Returns (int16 samples or None, loudest level heard) so a silent microphone can be told apart
    from a quiet speaker."""
    frames, voiced, quiet, started = [], 0, 0.0, False
    floor, loudest = None, 0.0
    began = time.time()
    while True:
        block, _ = stream.read(BLOCK)
        mono = block[:, 0].astype(np.int16)
        level = float(np.sqrt(np.mean(mono.astype(np.float32) ** 2)))
        loudest = max(loudest, level)
        if floor is None:
            floor = max(level, 40.0)
        threshold = max(floor * 2.5, 220.0)
        loud = level > threshold
        if not started:
            floor = 0.9 * floor + 0.1 * min(level, floor * 2)      # track the room's background level
            frames = (frames + [mono])[-6:]                        # keep ~0.5 s of lead-in
            if loud:
                voiced += 1
                started = voiced >= 2
            else:
                voiced = 0
            if time.time() - began > start_timeout:
                return None, loudest
            continue
        frames.append(mono)
        quiet = 0.0 if loud else quiet + BLOCK / RATE
        if quiet >= silence_seconds or len(frames) * BLOCK / RATE >= max_seconds:
            return np.concatenate(frames), loudest


# Speech-to-text models invent these when handed silence or noise. None of them is a command.
_PHANTOM = {"thank you", "thanks", "thank you very much", "thanks for watching", "thank you for watching",
            "please subscribe", "you", "bye", "bye bye", "okay", "ok", "so", "the", "i", "uh", "um", "hmm", "yeah", "oh"}


def plausible(text: str) -> bool:
    """False for empty output and for the stock phrases a transcriber hallucinates from noise."""
    import re
    clean = " ".join(re.sub(r"[^a-z]+", " ", text.lower()).split())
    return bool(clean) and clean not in _PHANTOM


def _handle_utterance(stream, np, settings, source: str = "push") -> bool:
    """Record → transcribe → hand to the core. Returns False when the core is gone."""
    if not _core("listening"):
        return False
    samples, loudest = capture(stream, np)
    if samples is None:
        if loudest < 3:
            return _core("error", "The microphone is giving no signal at all. Check that it is not muted "
                                  "(Fn mic key) and that Windows Settings → Sound → Input shows activity.")
        return _core("idle", f"I didn't hear anything (loudest level {loudest:.0f}).")
    if not _core("transcribing"):
        return False
    try:
        text = transcribe(_wav(samples), settings)
    except RuntimeError as e:
        return _core("error", str(e))
    if not plausible(text):
        return _core("idle", "I couldn't make that out.")
    try:
        client.request("POST", "/api/voice/heard", {"text": text, "source": source}, timeout=40)
    except client.NotRunning:
        return False
    return True


def _chime() -> None:
    try:
        import winsound
        winsound.Beep(880, 70)
        winsound.Beep(1320, 90)
    except (ImportError, RuntimeError):
        pass


def wake_model():
    """Load the local wake-word detector (downloads its small model files on first use)."""
    import openwakeword
    from openwakeword.model import Model
    try:
        return Model(wakeword_models=[WAKE_MODEL], inference_framework="onnx")
    except Exception:  # noqa: BLE001 — first run: model files are not on disk yet
        openwakeword.utils.download_models([WAKE_MODEL])
        return Model(wakeword_models=[WAKE_MODEL], inference_framework="onnx")


def measure_level(seconds: float = 2.5) -> dict:
    """Microphone test: how loud is the input right now? Nothing is stored or sent."""
    import numpy as np
    import sounddevice as sd
    stream = open_stream(sd)
    try:
        data = stream.read(int(RATE * seconds))[0][:, 0].astype(np.float32)
    finally:
        stream.stop()
        stream.close()
    hops = data[: len(data) - len(data) % 160].reshape(-1, 160)
    levels = np.sqrt(np.mean(hops * hops, axis=1))
    return {"device": sd.query_devices(kind="input")["name"], "average": round(float(np.mean(levels)), 1),
            "loudest": round(float(np.max(levels)), 1), "peak": int(np.max(np.abs(data))), "silent": bool(np.max(np.abs(data)) < 3)}


def main(mode: str = "--once") -> int:
    if mode == "--level":
        try:
            print(json.dumps(measure_level()))
            return 0
        except Exception as e:  # noqa: BLE001
            print(json.dumps({"error": str(e)[:200]}))
            return 2
    import numpy as np
    import sounddevice as sd
    settings = config.Settings()
    try:
        stream = open_stream(sd)
    except Exception as e:  # noqa: BLE001 — no microphone, or access denied in Windows privacy settings
        _core("error", f"could not open the microphone: {e}")
        return 2
    try:
        if mode == "--once":
            _chime()
            _handle_utterance(stream, np, settings, "push")
            _core("idle")
            return 0
        claps = ClapDetector(int(settings.get("voice.clap_sensitivity", 5))) if mode == "--claps" else None
        model = None if claps else wake_model()
        key = None if claps else next(iter(model.models))
        if not _core("idle"):
            return 0
        last_check, cooldown_until = time.time(), 0.0
        while True:
            block, _ = stream.read(BLOCK)
            mono = block[:, 0]
            triggered = claps.feed(mono) if claps else model.predict(mono)[key] >= WAKE_THRESHOLD
            now = time.time()
            if triggered and now >= cooldown_until:
                _chime()
                if not _handle_utterance(stream, np, settings, "claps" if claps else "wake"):
                    return 0
                if model is not None:
                    model.reset()
                cooldown_until = time.time() + 1.5
                last_check = time.time()
            elif now - last_check > 20:                      # heartbeat: stop if the core is gone or off
                last_check = now
                if not _core("idle"):
                    return 0
    finally:
        stream.stop()
        stream.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "--once"))
