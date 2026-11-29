"""Live check of memory, conversation context and open-ended scripting against the running app.
Uses the real cloud model. Run: python tests/check_brain.py"""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from jarvis import client  # noqa: E402

R = client.request


def ask(text, approve=None, wait=90):
    t0 = time.time()
    _, r = R("POST", "/api/execute", {"action": {"type": "ai", "text": text}, "text": text})
    tid = r["task_id"]
    while time.time() - t0 < wait:
        _, t = R("GET", f"/api/tasks/{tid}?wait=20", timeout=30)
        if t["state"] == "awaiting_approval":
            a = t["approvals"][0]
            print(f"   [approval requested] {a['summary']}")
            for line in (a["details"].get("affected") or [])[:12]:
                print("      |", line)
            R("POST", f"/api/approvals/{a['id']}", {"decision": approve or "deny"})
            print(f"   [{approve or 'deny'}]")
            continue
        if t["state"] in ("completed", "failed", "cancelled"):
            break
    res = t.get("result") or {}
    print(f"Q: {text}\n   -> {t['state']} in {time.time() - t0:.1f}s | tools {res.get('tools_used')} | {res.get('model')}")
    print("   A:", (res.get("answer") or t.get("error") or "")[:500].replace("\n", " "))
    return t


if __name__ == "__main__":
    print("memory add:", R("POST", "/api/memory", {"text": "Wants to be addressed as sir", "kind": "preference"})[1])
    ask("What's the capital of Australia? One line.")
    ask("And roughly how many people live there?")                  # only answerable with conversation context
    time.sleep(6)
    _, m = R("GET", "/api/memory")
    print("memories now:", [(x["kind"], x["source"], x["text"]) for x in m["memories"]])
    print("learning status:", m["status"])
