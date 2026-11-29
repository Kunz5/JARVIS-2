"""Manual smoke test against an isolated JARVIS home. Run: python tests/smoke_backend.py"""
import json
import os
import sys
import tempfile
import time

base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".smoke-home")
os.makedirs(base, exist_ok=True)
os.environ["JARVIS_HOME"] = os.path.abspath(base)
os.environ["JARVIS_SECRET_NS"] = "JARVIS-smoke"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from jarvis.core import Runtime  # noqa: E402

rt = Runtime(headless=True)
rt.settings.set("api.port", 47890)
rt.start()
print("tools:", len(__import__("jarvis.tools", fromlist=["REGISTRY"]).REGISTRY))


def run(tool, **args):
    t = rt.engine.run_tool(tool, args, "user")
    t = rt.engine.wait(t["id"], 60)
    s = t["steps"][0]
    out = json.dumps(s["output"], default=str)[:260] if s["output"] else None
    print(f"{tool:22} {t['state']:18} verified={s['verified']} | {s['evidence'] or s['error']} | {out}")
    return t


run("system_overview")
run("system_gpu")
run("window_list")
run("app_list", query="chrome")
run("project_list")
run("file_search", query="jarvis", limit=5)
run("note_add", text="smoke test note")
run("note_search", query="smoke")
t = run("run_command", command=["python", "--version"])
print("  approvals pending:", len(rt.engine.approvals()))
a = rt.engine.approvals()[0]
print("  approval summary:", a["summary"], "| tier:", a["tier_name"])
rt.engine.decide(a["id"], True)
t = rt.engine.wait(t["id"], 30)
print("  after approve:", t["state"], (t["steps"][0]["output"] or {}).get("stdout", "").strip(), "|", t["steps"][0]["evidence"])
print("suggest 'chrome':", [(i["title"], i["kind"]) for i in rt.router.suggest("chrome")[:4]])
print("suggest '2+2*3':", rt.router.suggest("2+2*3")[0]["title"])
print("suggest 'find pdfs in downloads':", [(i["title"]) for i in rt.router.suggest("find pdfs in downloads")[:3]])
print("suggest 'why is my laptop hot':", rt.router.suggest("why is my laptop hot")[0]["title"])
print("status:", json.dumps(rt.status()["tasks"]), "mem MB:", rt.status()["core_memory_mb"])
rt.request_quit()
rt.shutdown()
print("done")
