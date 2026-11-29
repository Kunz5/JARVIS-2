"""Show the most recent cloud-model calls and the Google connection state. Run: python tests/show_usage.py [n]"""
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from jarvis import client, paths  # noqa: E402

n = int(sys.argv[1]) if len(sys.argv) > 1 else 8
c = sqlite3.connect(paths.db_path())
for ts, provider, model, ok, ms, error in c.execute(
        "SELECT ts, provider, model, ok, ms, error FROM usage ORDER BY id DESC LIMIT ?", (n,)):
    print(f"{time.strftime('%m-%d %H:%M:%S', time.localtime(ts))} {provider:10} {model:28} ok={ok} {ms:>5}ms {(error or '')[:300]}")
print("google:", client.request("GET", "/api/google")[1])
