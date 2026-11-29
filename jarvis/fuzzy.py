"""Deterministic fuzzy scoring for names (apps, projects, workflows). 0 = no match, 100 = exact."""
from __future__ import annotations

import re

_WORDS = re.compile(r"[A-Za-z0-9]+")


def score(query: str, candidate: str) -> float:
    q, c = query.strip().lower(), candidate.strip().lower()
    if not q or not c:
        return 0.0
    if q == c:
        return 100.0
    words = _WORDS.findall(c)
    if c.startswith(q):
        return 90.0 - min(20.0, (len(c) - len(q)) * 0.5)
    if any(w.startswith(q) for w in words):
        return 72.0 - min(15.0, len(c) * 0.2)
    qwords = _WORDS.findall(q)
    if len(qwords) > 1 and all(any(w.startswith(qw) for w in words) for qw in qwords):
        return 70.0 - min(15.0, len(c) * 0.2)
    acronym = "".join(w[0] for w in words)
    if len(q) >= 2 and acronym.startswith(q):
        return 60.0
    if q in c:
        return 50.0 - min(15.0, len(c) * 0.2)
    # subsequence: every query char appears in order (e.g. "vsc" -> "visual studio code")
    if len(q) >= 3:
        i = 0
        for ch in c:
            if ch == q[i]:
                i += 1
                if i == len(q):
                    return 22.0
    return 0.0


def best(query: str, items: list, key=lambda x: x, minimum: float = 40.0) -> list[tuple[float, object]]:
    scored = [(score(query, key(i)), i) for i in items]
    return sorted([s for s in scored if s[0] >= minimum], key=lambda s: -s[0])
