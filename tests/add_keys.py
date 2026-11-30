"""Save several provider keys (read as provider=key lines from stdin) and test each one."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from jarvis import client  # noqa: E402

for line in sys.stdin.read().splitlines():
    if "=" not in line:
        continue
    pid, key = line.split("=", 1)
    pid, key = pid.strip().lstrip("﻿"), "".join(ch for ch in key if 32 < ord(ch) < 127)
    s, _ = client.request("POST", "/api/providers/key", {"provider": pid, "key": key})
    r = client.request("POST", "/api/providers/test", {"provider": pid}, timeout=90)[1]
    print(pid, "saved" if s == 200 else "NOT SAVED", "|", r)
