"""Acoustic loopback: play test sounds through the speakers and check the microphone hears them.

Proves the real chain (speaker -> air -> microphone -> detector / transcription) without anyone
having to clap or speak. Makes sound for about ten seconds. Run: python tests/check_acoustic.py
"""
import os
import subprocess
import sys
import threading
import time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
import numpy as np  # noqa: E402
import sounddevice as sd  # noqa: E402

from jarvis import listener, paths, voice  # noqa: E402
from jarvis.listener import RATE, ClapDetector  # noqa: E402

OUT_RATE = 48000
rng = np.random.default_rng(3)


def burst(amp=0.9, decay_ms=14, length_ms=90):
    n = int(OUT_RATE * length_ms / 1000)
    t = np.arange(n) / OUT_RATE
    return (rng.normal(0, 0.45, n) * amp * np.exp(-t / (decay_ms / 1000))).clip(-1, 1)


def sequence(times, seconds):
    out = np.zeros(int(OUT_RATE * seconds), dtype=np.float32)
    for at in times:
        b = burst()
        i = int(at * OUT_RATE)
        out[i:i + len(b)] += b
    return out


def record_while(play, seconds):
    stream = listener.open_stream(sd)
    chunks = []
    t = threading.Thread(target=play, daemon=True)
    t.start()
    for _ in range(int(seconds * RATE / listener.BLOCK)):
        chunks.append(stream.read(listener.BLOCK)[0][:, 0].copy())
    stream.stop()
    stream.close()
    t.join(15)
    return np.concatenate(chunks)


def detect(audio, sensitivity):
    d = ClapDetector(sensitivity)
    n = sum(1 for i in range(0, len(audio), listener.BLOCK) if d.feed(audio[i:i + listener.BLOCK]))
    return n, d.last["claps_seen"]


if __name__ == "__main__":
    print("output device:", sd.query_devices(kind="output")["name"], "| input device:", sd.query_devices(kind="input")["name"])
    quiet = record_while(lambda: None, 1.0)
    print(f"room: level {np.sqrt(np.mean(quiet.astype(np.float32) ** 2)):.0f}, peak {np.abs(quiet).max()}")

    for label, times in (("two bursts", [0.6, 0.95]), ("one burst", [0.6])):
        heard = record_while(lambda: (sd.play(sequence(times, 2.0), OUT_RATE), sd.wait()), 2.6)
        peak = int(np.abs(heard).max())
        results = {s: detect(heard, s) for s in (3, 5, 8)}
        print(f"{label}: microphone peak {peak} | " + " | ".join(
            f"sensitivity {s}: {'TRIGGERED' if n else 'no trigger'} ({seen} clap(s) seen)" for s, (n, seen) in results.items()))

    mp3 = str(paths.sub("speech") / "acoustic.mp3")
    phrase = "Jarvis, remind me to check the oven in ten minutes."
    r = subprocess.run([sys.executable, "-m", "jarvis", "say", "--out", mp3], cwd=ROOT, input=phrase, text=True, capture_output=True)
    if r.returncode == 0:
        heard = record_while(lambda: voice.play(mp3), 5.5)
        print(f"speech: microphone peak {int(np.abs(heard).max())}")
        try:
            t0 = time.time()
            text = listener.transcribe(listener._wav(heard))
            print(f"played : {phrase!r}\nheard  : {text!r}  ({time.time() - t0:.1f}s)")
        except RuntimeError as e:
            print("transcription failed:", e)
    else:
        print("could not synthesise the test phrase:", r.stderr[:200])
