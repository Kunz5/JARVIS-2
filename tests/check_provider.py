"""Live check of one provider through the running JARVIS: simple test, then a request that needs a
tool, with that provider tried first. Restores the provider order afterwards.
Usage: python tests/check_provider.py gemini"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from jarvis import client  # noqa: E402

R = client.request
provider = sys.argv[1]
print("test:", R("POST", "/api/providers/test", {"provider": provider}, timeout=60)[1])
order = R("GET", "/api/settings")[1]["settings"]["ai"]["order"]
R("POST", "/api/settings", {"patch": {"ai": {"order": [provider] + [p for p in order if p != provider]}}})
try:
    for text in ("How much free space is on my drives? One sentence.", "And which drive is fuller?"):
        t0 = time.time()
        tid = R("POST", "/api/execute", {"action": {"type": "ai", "text": text}, "text": text})[1]["task_id"]
        t = R("GET", f"/api/tasks/{tid}?wait=45&terminal=1", timeout=60)[1]
        res = t.get("result") or {}
        print(f"Q: {text}\n   {t['state']} in {time.time() - t0:.1f}s | {res.get('provider')} / {res.get('model')} | tools {res.get('tools_used')}")
        print("   A:", (res.get("answer") or t.get("error") or "")[:300].replace("\n", " "))
finally:
    R("POST", "/api/settings", {"patch": {"ai": {"order": order}}})
    print("provider order restored:", R("GET", "/api/settings")[1]["settings"]["ai"]["order"])
