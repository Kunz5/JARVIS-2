"""Save a provider key into the running JARVIS and test it. The key is read from stdin so it never
appears in a command line. Usage: echo KEY | python tests/add_key.py gemini"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from jarvis import client  # noqa: E402

provider = sys.argv[1]
key = "".join(ch for ch in sys.stdin.read() if 32 < ord(ch) < 127)      # drop byte-order marks, spaces, newlines
status, r = client.request("POST", "/api/providers/key", {"provider": provider, "key": key})
print("saved:", status == 200, [(p["id"], p["has_key"]) for p in r["providers"]] if status == 200 else r)
print("test:", client.request("POST", "/api/providers/test", {"provider": provider}, timeout=60)[1])
status, m = client.request("GET", f"/api/providers/models?provider={provider}", timeout=40)
models = m.get("models", []) if isinstance(m, dict) else []
print("models available:", len(models), [x for x in models if "flash" in x or "pro" in x][:14] if models else m)
