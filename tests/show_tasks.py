"""Show recent tasks with their steps and any pending approval. Run: python tests/show_tasks.py [n]"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from jarvis import client  # noqa: E402

n = int(sys.argv[1]) if len(sys.argv) > 1 else 3
for row in client.request("GET", f"/api/tasks?limit={n}")[1]["tasks"]:
    t = client.request("GET", f"/api/tasks/{row['id']}")[1]
    print(f"{t['id']} {t['state']:18} {t['origin']:6} {t['kind']:8} {int(time.time() - t['created_at'])}s ago  {t['title'][:70]!r}")
    for s in t.get("steps") or []:
        print(f"    step {s['idx']} {s['tool']:16} {s['state']:18} {json.dumps(s['args'])[:160] if s['args'] else ''} {s['error'] or ''}")
    for a in t.get("approvals") or []:
        print(f"    APPROVAL {a['id']}: {a['summary']}")
        for line in (a["details"].get("affected") or [])[:15]:
            print("      |", line)
    if (t.get("result") or {}).get("answer"):
        print("    answer:", t["result"]["answer"][:300].replace("\n", " "))
