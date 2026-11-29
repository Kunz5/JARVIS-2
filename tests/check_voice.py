"""Silent end-to-end check of the voice pipeline (no speaker output, no microphone capture).

  1. synthesise speech with the JARVIS voice to a file
  2. transcribe that file with the cloud speech-to-text model  -> proves STT works
  3. synthesise "hey jarvis" at 16 kHz and run the local wake-word model -> proves detection works
  4. open the microphone for half a second and read its level only -> proves capture works
Run: python tests/check_voice.py
"""
import os
import subprocess
import sys
import time
import wave

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
import numpy as np  # noqa: E402

from jarvis import listener, paths, proc  # noqa: E402

out = str(paths.sub("speech") / "check.mp3")
t = time.time()
r = subprocess.run([sys.executable, "-m", "jarvis", "say", "--out", out], cwd=ROOT, capture_output=True, text=True,
                   input="Good evening. All systems are online and I am at your service.")
print(f"1. synthesis: exit {r.returncode}, {os.path.getsize(out) if os.path.exists(out) else 0} bytes in {time.time() - t:.1f}s {r.stderr.strip()[:200]}")

if os.path.exists(out):
    t = time.time()
    try:
        text = listener.transcribe(open(out, "rb").read())
        print(f"2. transcription ({time.time() - t:.1f}s): {text!r}")
    except RuntimeError as e:
        print("2. transcription FAILED:", e)


def sapi_wav(text, path):
    script = ("Add-Type -AssemblyName System.Speech; $s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
              "$f=New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000,[System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,[System.Speech.AudioFormat.AudioChannel]::Mono);"
              f"$s.SetOutputToWaveFile('{path}',$f); $s.Speak('{text}'); $s.Dispose()")
    proc.powershell(script, 40)
    with wave.open(path, "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)


def peak(model, samples):
    key = next(iter(model.models))
    model.reset()
    best = 0.0
    padded = np.concatenate([np.zeros(16000, np.int16), samples, np.zeros(16000, np.int16)])
    for i in range(0, len(padded) - 1280, 1280):
        best = max(best, float(model.predict(padded[i:i + 1280])[key]))
    return best


t = time.time()
model = listener.wake_model()
print(f"3. wake-word model loaded in {time.time() - t:.1f}s")
tmp = str(paths.sub("speech"))
hit = peak(model, sapi_wav("Hey Jarvis", os.path.join(tmp, "wake.wav")))
miss = peak(model, sapi_wav("What time is the meeting tomorrow", os.path.join(tmp, "other.wav")))
print(f"   score for 'Hey Jarvis': {hit:.2f}   score for an unrelated sentence: {miss:.2f}   threshold {listener.WAKE_THRESHOLD}")

import sounddevice as sd  # noqa: E402

try:
    with sd.InputStream(samplerate=16000, channels=1, dtype="int16", blocksize=1280) as s:
        levels = [float(np.sqrt(np.mean(s.read(1280)[0].astype(np.float32) ** 2))) for _ in range(6)]
    print(f"4. microphone opened at 16 kHz; level {min(levels):.0f}-{max(levels):.0f} (audio discarded)")
except Exception as e:  # noqa: BLE001
    print("4. microphone FAILED:", e)
