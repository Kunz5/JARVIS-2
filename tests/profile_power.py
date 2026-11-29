"""Measure ACTIVE vs SUSPENDED on an isolated headless instance (does not touch the running app).
Run: python tests/profile_power.py"""
import http.client
import os
import sys
import time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
os.environ["JARVIS_HOME"] = os.path.join(ROOT, ".test-scratch", "profile-home")
os.environ["JARVIS_SECRET_NS"] = "JARVIS-test"
os.makedirs(os.environ["JARVIS_HOME"], exist_ok=True)
sys.path.insert(0, ROOT)

import psutil  # noqa: E402

from jarvis import config  # noqa: E402

config.Settings().update({"api": {"port": 47990}})
from jarvis.core import Runtime  # noqa: E402

rt = Runtime(headless=True)
rt.start()
task = rt.engine.run_tool("wait", {"seconds": 120}, "user")
time.sleep(1)
me = psutil.Process()


def measure(label, secs):
    a = me.cpu_times()
    time.sleep(secs)
    b = me.cpu_times()
    cpu = (b.user + b.system - a.user - a.system) / secs * 100
    print(f"{label}: working set {me.memory_info().rss / 1048576:.1f} MB, threads {me.num_threads()}, "
          f"CPU {cpu:.3f}% of one core, running tasks {rt.engine.counts()['running_now']}, "
          f"scheduler running {rt.triggers.running()}")


def bridge():
    c = http.client.HTTPConnection("127.0.0.1", rt.server.port)
    c.request("POST", "/mcp", body=b"{}", headers={"Authorization": "Bearer " + rt.agent_token,
                                                    "Content-Type": "application/json"})
    return c.getresponse().status


measure("ACTIVE with one running task", 10)
t0 = time.time()
rt.set_power(False)
print(f"switch-off took {time.time() - t0:.2f}s; the task is now '{rt.engine.get(task['id'])['state']}'")
measure("SUSPENDED", 20)
print("agent bridge while off -> HTTP", bridge())
rt.set_power(True)
time.sleep(1)
print(f"after switching on again the task is still '{rt.engine.get(task['id'])['state']}' (no auto-resume)")
rt.shutdown()
from jarvis import power  # noqa: E402

power.write_state("active")
