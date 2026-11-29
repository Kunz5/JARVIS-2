"""Live read-only check of the Google tools against the connected account. Prints counts only,
never message or event contents. Run: python tests/check_google.py"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from jarvis import client  # noqa: E402

CHECKS = [
    ("calendar_today", {}, lambda o: f"{o.get('count')} event(s) today"),
    ("calendar_events", {"days_ahead": 7}, lambda o: f"{o.get('count')} event(s) in the next 7 days"),
    ("calendar_free_slots", {"date": __import__("time").strftime("%Y-%m-%d")}, lambda o: f"{len(o.get('free', []))} free slot(s) today"),
    ("gmail_unread_count", {}, lambda o: f"{o.get('unread')} unread of {o.get('total')}"),
    ("gmail_list", {"limit": 3}, lambda o: f"{o.get('count')} message summaries returned"),
    ("drive_storage", {}, lambda o: f"{o.get('used_gb')} GB used of {o.get('limit_gb')} GB"),
    ("drive_list", {"limit": 5}, lambda o: f"{o.get('count')} item(s) listed"),
]

if __name__ == "__main__":
    print("account:", client.request("GET", "/api/google")[1])
    for tool, args, show in CHECKS:
        _, t = client.request("POST", "/api/tools/call", {"tool": tool, "args": args, "wait": 40}, timeout=60)
        step = t["steps"][0]
        ok = t["state"] == "completed"
        print(f"{tool:20} {t['state']:10} verified={step['verified']} | {show(step['output'] or {}) if ok else step['error']}")
