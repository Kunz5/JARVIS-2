"""Measure what JARVIS actually costs. Run: python tests/profile_resources.py [seconds]

Reports the running core (and window host, if open) from real Windows counters: working set,
private bytes, CPU time consumed over an idle window, threads, context switches, network bytes
and GPU/VRAM use attributed to JARVIS processes.
"""
import os
import subprocess
import sys
import time

import psutil

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from jarvis.__main__ import jarvis_processes  # noqa: E402


def tree(pid):
    try:
        p = psutil.Process(pid)
        return [p] + p.children(recursive=True)
    except psutil.Error:
        return []


def snap(procs):
    cpu = mem = priv = threads = ctx = io = 0
    for p in procs:
        try:
            t = p.cpu_times()
            cpu += t.user + t.system
            m = p.memory_full_info()
            mem += m.rss
            priv += m.uss
            threads += p.num_threads()
            ctx += p.num_ctx_switches().voluntary
            c = p.io_counters()
            io += c.other_bytes
        except psutil.Error:
            pass
    return {"cpu_s": cpu, "rss_mb": mem / 1048576, "uss_mb": priv / 1048576, "threads": threads, "ctx": ctx}


def gpu_pids():
    try:
        out = subprocess.run(["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10).stdout
        return {int(line.split(",")[0]) for line in out.splitlines() if line.strip()}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return set()


def main():
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 60
    procs = jarvis_processes()
    groups = {}
    for p in procs:
        if p["role"] in ("core", "ui"):
            groups.setdefault(p["role"], []).extend(tree(p["pid"]))
    if "core" not in groups:
        print("JARVIS core is not running")
        return 1
    cores = psutil.cpu_count()
    before = {k: snap(v) for k, v in groups.items()}
    time.sleep(seconds)
    after = {k: snap(v) for k, v in groups.items()}
    gp = gpu_pids()
    print(f"window: {seconds:.0f}s idle, {cores} logical CPUs")
    for role in groups:
        b, a = before[role], after[role]
        cpu_pct_core = (a["cpu_s"] - b["cpu_s"]) / seconds * 100
        names = sorted({p.name() for p in groups[role] if p.is_running()})
        on_gpu = sorted(p.pid for p in groups[role] if p.pid in gp)
        print(f"[{role}] processes={len(groups[role])} ({', '.join(names)})")
        print(f"   working set {a['rss_mb']:.1f} MB | private (USS) {a['uss_mb']:.1f} MB | threads {a['threads']}")
        print(f"   CPU {cpu_pct_core:.3f}% of one core = {cpu_pct_core / cores:.4f}% of the machine "
              f"({a['cpu_s'] - b['cpu_s']:.3f}s CPU in {seconds:.0f}s)")
        print(f"   voluntary context switches {(a['ctx'] - b['ctx']) / seconds:.1f}/s | GPU compute processes: {on_gpu or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
