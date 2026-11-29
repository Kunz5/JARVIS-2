"""List recent AI requests (what was asked, when, outcome) to spot unintended voice triggers.
Run: python tests/show_requests.py [days] [n]"""
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from jarvis import paths  # noqa: E402

days = float(sys.argv[1]) if len(sys.argv) > 1 else 9
n = int(sys.argv[2]) if len(sys.argv) > 2 else 30
c = sqlite3.connect(paths.db_path())
since = time.time() - days * 86400
rows = c.execute("SELECT created_at, title, state, error FROM tasks WHERE kind='ai' AND created_at > ? ORDER BY created_at",
                 (since,)).fetchall()
print(f"AI requests in the last {days:g} days: {len(rows)}")
for ts, title, state, err in rows[-n:]:
    print(time.strftime("%m-%d %H:%M:%S", time.localtime(ts)), f"{state:18}", repr(title[:80]), (err or "")[:60])
