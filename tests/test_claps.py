"""Double-clap detector, exercised with synthetic audio (deterministic, no microphone)."""
import numpy as np
import pytest

from jarvis.listener import RATE, ClapDetector

rng = np.random.default_rng(7)


def room(seconds, level=90):
    return rng.normal(0, level, int(RATE * seconds))


def clap(amp=12000, decay_ms=14, length_ms=70):
    n = int(RATE * length_ms / 1000)
    t = np.arange(n) / RATE
    return rng.normal(0, 1, n) * amp * np.exp(-t / (decay_ms / 1000))


def tone_burst(freqs, seconds, amp, attack=0.03):
    t = np.arange(int(RATE * seconds)) / RATE
    env = np.minimum(1, t / attack) * np.minimum(1, (seconds - t) / attack)
    return sum(np.sin(2 * np.pi * f * t) for f in freqs) / len(freqs) * amp * env


def mix(*parts):
    """parts: (start_seconds, signal) laid over 3 s of room noise."""
    total = room(max(s + len(x) / RATE for s, x in parts) + 1.0)
    for start, x in parts:
        i = int(start * RATE)
        total[i:i + len(x)] += x
    return np.clip(total, -32768, 32767).astype(np.int16)


def fires(audio, sensitivity=5, chunk=1280):
    d = ClapDetector(sensitivity)
    n = sum(1 for i in range(0, len(audio), chunk) if d.feed(audio[i:i + chunk]))
    return n, d


def test_two_claps_trigger_once():
    for gap in (0.2, 0.35, 0.6):
        n, d = fires(mix((1.0, clap()), (1.0 + gap, clap())))
        assert n == 1, gap
        assert d.last["claps_seen"] == 2


def test_chunk_size_does_not_matter():
    audio = mix((1.0, clap()), (1.4, clap()))
    assert [fires(audio, chunk=c)[0] for c in (160, 512, 1280, 4000, 777)] == [1, 1, 1, 1, 1]


def test_one_clap_or_slow_claps_do_not_trigger():
    assert fires(mix((1.0, clap())))[0] == 0
    assert fires(mix((1.0, clap()), (2.3, clap())))[0] == 0                # too far apart
    assert fires(mix((1.0, clap()), (2.3, clap()), (4.2, clap())))[0] == 0


def test_three_quick_claps_trigger_only_once():
    assert fires(mix((1.0, clap()), (1.3, clap()), (1.6, clap())))[0] == 1


def test_speech_music_and_thumps_do_not_trigger():
    voiced = tone_burst([140, 280, 420, 700], 0.45, 14000)                 # vowel-like: low, sustained
    hiss = np.concatenate([np.linspace(0, 1, 800), np.ones(3200)]) * rng.normal(0, 9000, 4000)   # long "sss"
    thump = tone_burst([70, 110], 0.12, 20000, attack=0.002)               # door / desk thump: no highs
    for name, sig in (("speech", voiced), ("sibilant", hiss), ("thump", thump)):
        assert fires(mix((1.0, sig), (1.5, sig)))[0] == 0, name
    words = mix(*[(1.0 + i * 0.32, tone_burst([180, 360, 900], 0.22, 12000)) for i in range(6)])
    assert fires(words)[0] == 0
    assert fires(np.clip(rng.normal(0, 9000, RATE * 3), -32768, 32767).astype(np.int16))[0] == 0   # steady loud noise


def test_quiet_clicks_are_ignored_and_sensitivity_matters():
    soft = mix((1.0, clap(amp=1500)), (1.35, clap(amp=1500)))              # keyboard-level clicks
    assert fires(soft, sensitivity=5)[0] == 0
    assert fires(soft, sensitivity=10)[0] == 1
    loud = mix((1.0, clap(amp=20000)), (1.35, clap(amp=20000)))
    assert fires(loud, sensitivity=1)[0] == 1


def test_claps_over_background_noise_and_after_speech():
    noisy = mix((0.2, rng.normal(0, 700, RATE * 3)), (1.5, clap(amp=16000)), (1.85, clap(amp=16000)))
    assert fires(noisy)[0] == 1
    after = mix((0.5, tone_burst([150, 300, 600], 0.5, 12000)), (1.6, clap()), (1.95, clap()))
    assert fires(after)[0] == 1


def test_sharp_sounds_inside_dialogue_or_music_do_not_trigger():
    """What a film sounds like: continuous speech with knocks or on-screen claps in it."""
    dialogue = np.concatenate([tone_burst([160, 320, 800], 0.25, 9000) for _ in range(12)])     # 3 s of talking
    film = mix((0.5, dialogue), (1.4, clap()), (1.75, clap()))
    assert fires(film)[0] == 0
    music = tone_burst([220, 330, 440, 660], 3.0, 7000, attack=0.2)
    assert fires(mix((0.5, music), (1.6, clap()), (1.95, clap())))[0] == 0


def test_a_sound_between_the_claps_or_unequal_claps_do_not_trigger():
    between = mix((1.0, clap()), (1.2, tone_burst([300, 900], 0.15, 6000)), (1.55, clap()))
    assert fires(between)[0] == 0
    knock_then_tap = mix((1.0, clap(amp=24000)), (1.35, clap(amp=3500)))                      # 7x apart in loudness
    assert fires(knock_then_tap, sensitivity=10)[0] == 0


def test_transcriber_hallucinations_are_not_commands():
    from jarvis.listener import plausible
    for junk in ("Thank you.", " thanks for watching! ", "you", "...", "", "Okay.", "Bye-bye."):
        assert not plausible(junk), junk
    for real in ("Open Chrome", "what's on my calendar", "stop", "thank you for the report, now email it"):
        assert plausible(real), real


def test_clap_triggered_speech_must_be_meant_for_jarvis(rt, monkeypatch):
    acted, asked = [], []
    monkeypatch.setattr(rt.router, "execute", lambda action, text="": acted.append(text) or {"done": True})
    rt.db.kv_set("apps", [{"name": "Google Chrome", "id": "c"}])

    def classifier(answer):
        def fake(messages, **kw):
            asked.append(messages[-1]["content"])
            return {"content": answer, "tool_calls": [], "provider": "x", "model": "y"}
        return fake

    monkeypatch.setattr(rt.gateway, "chat", classifier("NO"))
    assert rt.voice.heard("Yeah, wait Nia, I also want to see you on the show", "claps")["ignored"]
    assert rt.voice.heard("and", "claps")["ignored"] and asked == ["Yeah, wait Nia, I also want to see you on the show"]
    assert acted == []
    rt.voice.heard("open chrome", "claps")                      # a clear local command needs no check
    assert acted == ["open chrome"] and len(asked) == 1
    monkeypatch.setattr(rt.gateway, "chat", classifier("YES"))
    rt.voice.heard("what is on my calendar tomorrow", "claps")
    assert acted[-1] == "what is on my calendar tomorrow"
    monkeypatch.setattr(rt.gateway, "chat", classifier("NO"))
    rt.voice.heard("I'm going to go to the next one", "push")   # you pressed the key: always act
    assert acted[-1] == "I'm going to go to the next one"

    def down(*a, **k):
        raise RuntimeError("all providers failed")
    monkeypatch.setattr(rt.gateway, "chat", down)
    rt.voice.heard("remind me to call grandma at six", "claps")  # classifier unreachable: don't drop a real request
    assert acted[-1] == "remind me to call grandma at six"


def test_hands_free_mode_follows_settings(rt):
    v = rt.voice
    assert v.hands_free() == "off"
    rt.settings.update({"voice": {"wake_word": True}})
    assert v.hands_free() == "wake_word"                       # the older setting still works
    rt.settings.update({"voice": {"hands_free": "claps", "wake_word": False}})
    assert v.hands_free() == "claps"
    rt.settings.update({"voice": {"hands_free": "nonsense"}})
    assert v.hands_free() == "off"
    rt.set_power(False)
    v.apply_wake_setting()
    assert not v.wake_running() and v.status()["hands_free"] == "off"   # never listens while switched off
    rt.set_power(True)


@pytest.mark.parametrize("decay", [8, 14, 25])
def test_dry_and_reverberant_claps(decay):
    assert fires(mix((1.0, clap(decay_ms=decay, length_ms=120)), (1.4, clap(decay_ms=decay, length_ms=120))))[0] == 1
