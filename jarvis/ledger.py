"""Per provider/model capacity tracking, so JARVIS picks a model with room instead of failing.

Limits are learned, not guessed: from rate-limit response headers (Groq and others send
x-ratelimit-*), from 429/413 error texts ("Limit 8000, Requested 9000 ... try again in 7.6s"),
and from JARVIS's own record of tokens used in the last minute.
"""
from __future__ import annotations

import collections
import re
import threading
import time
from typing import Any

_DUR = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")


def parse_duration(text: str | None) -> float | None:
    """'7.66s' | '2m59.5s' | '1h2m' | '850ms' | '30' -> seconds."""
    if not text:
        return None
    text = str(text).strip()
    try:
        return float(text)
    except ValueError:
        pass
    total, found = 0.0, False
    for num, unit in _DUR.findall(text):
        found = True
        total += float(num) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]
    return total if found else None


class Ledger:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._s: dict[tuple[str, str], dict[str, Any]] = collections.defaultdict(dict)
        self._window: dict[tuple[str, str], collections.deque] = collections.defaultdict(collections.deque)

    # ------------------------------------------------------------------ learning
    def used(self, pid: str, model: str, tokens: int) -> None:
        with self._lock:
            self._window[(pid, model)].append((time.time(), max(0, int(tokens))))

    def headers(self, pid: str, model: str, h: Any) -> None:
        if not h:
            return
        get = (lambda k: h.get(k)) if hasattr(h, "get") else (lambda k: None)
        now = time.time()
        with self._lock:
            s = self._s[(pid, model)]
            for key, name in (("tpm", "x-ratelimit-limit-tokens"), ("rpd", "x-ratelimit-limit-requests")):
                try:
                    if get(name):
                        s[key] = int(float(get(name)))
                except ValueError:
                    pass
            try:
                if get("x-ratelimit-remaining-tokens") is not None:
                    s["tok_left"] = int(float(get("x-ratelimit-remaining-tokens")))
                    s["tok_reset"] = now + (parse_duration(get("x-ratelimit-reset-tokens")) or 60)
                if get("x-ratelimit-remaining-requests") is not None:
                    s["req_left"] = int(float(get("x-ratelimit-remaining-requests")))
                    s["req_reset"] = now + (parse_duration(get("x-ratelimit-reset-requests")) or 3600)
            except ValueError:
                pass

    def error(self, pid: str, model: str, status: int | None, message: str, retry_after: float | None = None) -> None:
        now = time.time()
        with self._lock:
            s = self._s[(pid, model)]
            m = re.search(r"Limit (\d+)", message)
            per_day = re.search(r"per day|\(RPD\)|\(TPD\)", message, re.I)
            if m and status in (413, 429) and not per_day:
                s["tpm"] = int(m.group(1))
            wait = retry_after
            m = re.search(r"try again in ((?:\d+(?:\.\d+)?(?:ms|h|m|s))+)", message)
            if m:
                wait = parse_duration(m.group(1))
            if status == 429:
                s["blocked"] = now + min(max(wait or 30.0, 2.0), 6 * 3600)
            elif status in (503, 529) or re.search(r"high demand|overloaded", message, re.I):
                s["blocked"] = now + 120

    def block(self, pid: str, model: str, seconds: float) -> None:
        with self._lock:
            self._s[(pid, model)]["blocked"] = time.time() + seconds

    def forget(self, pid: str) -> None:
        with self._lock:
            for k in [k for k in self._s if k[0] == pid]:
                del self._s[k]

    # ------------------------------------------------------------------ deciding
    def _last_minute(self, key: tuple[str, str], now: float) -> int:
        w = self._window[key]
        while w and now - w[0][0] > 60:
            w.popleft()
        return sum(t for _, t in w)

    def fit(self, pid: str, model: str, prompt_tokens: int, want: int) -> int | None:
        """Largest reply budget (<= want) that keeps the request under the model's per-minute
        limit, or None if even a short reply would not fit."""
        tpm = self._s.get((pid, model), {}).get("tpm")
        if not tpm:
            return want
        room = tpm - prompt_tokens - 100
        if room < 300:
            return None
        return min(want, room)

    def wait(self, pid: str, model: str, need: int) -> float:
        """Seconds until a request of `need` tokens can be sent (0 = now)."""
        now = time.time()
        with self._lock:
            s = self._s.get((pid, model), {})
            waits = [max(0.0, s.get("blocked", 0) - now)]
            if s.get("req_left") == 0 and s.get("req_reset", 0) > now:
                waits.append(s["req_reset"] - now)
            if s.get("tok_reset", 0) > now and s.get("tok_left") is not None and s["tok_left"] < need:
                waits.append(s["tok_reset"] - now)
            tpm = s.get("tpm")
            if tpm and self._last_minute((pid, model), now) + need > tpm:
                w = self._window[(pid, model)]
                waits.append(max(1.0, 60 - (now - w[0][0])) if w else 1.0)
            return max(waits)

    def view(self, pid: str, model: str) -> dict:
        now = time.time()
        s = self._s.get((pid, model), {})
        return {"model": model, "wait_s": round(self.wait(pid, model, 1)), "tpm_limit": s.get("tpm"),
                "tokens_last_minute": self._last_minute((pid, model), now),
                "requests_left": s.get("req_left"), "requests_limit": s.get("rpd")}
