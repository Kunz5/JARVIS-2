"""Probe every input device and report its signal level (audio is measured, never stored or sent).
Run: python tests/check_mic.py"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import numpy as np  # noqa: E402
import sounddevice as sd  # noqa: E402


def level(device, rate, seconds=0.8):
    with sd.InputStream(device=device, samplerate=rate, channels=1, dtype="int16", blocksize=int(rate * 0.1)) as s:
        s.read(int(rate * 0.2))                              # let the device settle
        data = s.read(int(rate * seconds))[0].astype(np.float32)
    return float(np.sqrt(np.mean(data ** 2))), int(np.max(np.abs(data)))


if __name__ == "__main__":
    apis = sd.query_hostapis()
    default_in = sd.default.device[0]
    print(f"default input device index: {default_in}")
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] < 1:
            continue
        api = apis[d["hostapi"]]["name"]
        results = []
        for rate in (16000, int(d["default_samplerate"])):
            try:
                rms, peak = level(i, rate)
                results.append(f"{rate}Hz rms={rms:.0f} peak={peak}")
            except Exception as e:  # noqa: BLE001
                results.append(f"{rate}Hz FAILED ({str(e)[:50]})")
        mark = " <- default" if i == default_in else ""
        print(f"[{i:2}] {api:14} {d['name'][:42]:42} {' | '.join(results)}{mark}")
