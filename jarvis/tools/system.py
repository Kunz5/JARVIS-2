"""System diagnostics. All read-only, all on-demand (nothing here runs in the background)."""
from __future__ import annotations

import json
import os
import subprocess
import time
import winreg
from typing import Any

from .. import proc
from ..permissions import Tier
from . import Ctx, Result, ToolError, tool


def _gb(n: float) -> float:
    return round(n / 1024 ** 3, 2)


_prev_cpu: dict[int, float] = {}
_prev_at = 0.0


def _process_table() -> list[dict]:
    """One pass over the process list. Per-process CPU is the delta against the previous call,
    so repeated polling never needs a second pass or a sleep."""
    import psutil
    global _prev_cpu, _prev_at
    cores = psutil.cpu_count(logical=True) or 1

    def scan() -> tuple[dict[int, float], list[tuple[int, str, float, int]]]:
        times, rows = {}, []
        for p in psutil.process_iter(["pid", "name", "cpu_times", "memory_info"]):
            i = p.info
            if i["cpu_times"] is None or i["memory_info"] is None:
                continue
            total = i["cpu_times"].user + i["cpu_times"].system
            times[i["pid"]] = total
            rows.append((i["pid"], i["name"] or "", total, i["memory_info"].rss))
        return times, rows

    now = time.time()
    if not _prev_cpu or now - _prev_at > 30:        # no recent baseline: take a short one
        _prev_cpu, _ = scan()
        _prev_at = time.time()
        time.sleep(0.4)
        now = time.time()
    times, rows = scan()
    span = max(now - _prev_at, 0.05)
    table = [{"pid": pid, "name": name, "mem_mb": round(rss / 1048576),
              "cpu": round(max(0.0, total - _prev_cpu.get(pid, total)) / span * 100 / cores, 1)}
             for pid, name, total, rss in rows]
    _prev_cpu, _prev_at = times, now
    me = os.getpid()
    for row in table:
        if row["pid"] == me:
            row["cpu"] = 0.0     # the scan itself is this process's only load; don't report the probe as a culprit
    return table


def vitals() -> dict:
    """Cheap numbers for frequent refresh: no process scan, no subprocess."""
    import psutil
    vm = psutil.virtual_memory()
    bat = psutil.sensors_battery()
    return {"cpu_percent": psutil.cpu_percent(interval=None),
            "memory": {"total_gb": _gb(vm.total), "used_gb": _gb(vm.used), "available_gb": _gb(vm.available), "percent": vm.percent},
            "battery": {"percent": bat.percent, "plugged_in": bat.power_plugged} if bat else None}


def overview(sample_s: float = 0.5) -> dict:
    import psutil
    cores = psutil.cpu_count(logical=True) or 1
    top = _process_table()
    cpu = psutil.cpu_percent(interval=None)
    if cpu == 0.0:
        cpu = psutil.cpu_percent(interval=min(sample_s, 0.3))
    procs = top
    vm = psutil.virtual_memory()
    disks = []
    for part in psutil.disk_partitions(all=False):
        try:
            u = psutil.disk_usage(part.mountpoint)
            disks.append({"drive": part.device, "total_gb": _gb(u.total), "free_gb": _gb(u.free), "used_percent": u.percent})
        except OSError:
            pass
    bat = psutil.sensors_battery()
    freq = psutil.cpu_freq()
    return {
        "cpu_percent": cpu, "cpu_cores": cores, "cpu_mhz": round(freq.current) if freq else None,
        "memory": {"total_gb": _gb(vm.total), "used_gb": _gb(vm.used), "available_gb": _gb(vm.available), "percent": vm.percent},
        "disks": disks,
        "battery": {"percent": bat.percent, "plugged_in": bat.power_plugged} if bat else None,
        "uptime_hours": round((time.time() - psutil.boot_time()) / 3600, 1),
        "process_count": len(procs),
        "top_cpu": sorted([t for t in top if t["name"] != "System Idle Process"], key=lambda t: -t["cpu"])[:6],
        "top_memory": sorted(top, key=lambda t: -t["mem_mb"])[:6],
    }


def gpu() -> dict:
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,"
                            "fan.speed,power.draw", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=10, creationflags=proc.NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"available": False, "reason": str(e)}
    if r.returncode != 0 or not r.stdout.strip():
        return {"available": False, "reason": (r.stderr or r.stdout).strip()[:200]}
    v = [x.strip() for x in r.stdout.strip().splitlines()[0].split(",")]

    def num(x: str) -> float | None:
        try:
            return float(x)
        except ValueError:
            return None
    out = {"available": True, "name": v[0], "utilization_percent": num(v[1]), "vram_used_mb": num(v[2]),
           "vram_total_mb": num(v[3]), "temperature_c": num(v[4]), "fan_percent": num(v[5]), "power_w": num(v[6])}
    try:
        apps = subprocess.run(["nvidia-smi", "--query-compute-apps=pid,name,used_memory", "--format=csv,noheader,nounits"],
                              capture_output=True, text=True, timeout=10, creationflags=proc.NO_WINDOW)
        out["processes_using_gpu"] = [line.strip() for line in apps.stdout.splitlines() if line.strip()][:15]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return out


def startup_items() -> list[dict]:
    items = []
    keys = [(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", "user"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\Microsoft\Windows\CurrentVersion\Run", "machine"),
            (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run", "machine (32-bit)")]
    for hive, path, scope in keys:
        try:
            with winreg.OpenKey(hive, path) as k:
                for i in range(winreg.QueryInfoKey(k)[1]):
                    name, value, _ = winreg.EnumValue(k, i)
                    items.append({"name": name, "command": str(value)[:300], "scope": scope})
        except OSError:
            pass
    folder = os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup")
    if os.path.isdir(folder):
        for f in os.listdir(folder):
            if f.lower() != "desktop.ini":
                items.append({"name": f, "command": os.path.join(folder, f), "scope": "startup folder"})
    return items


def software(query: str = "") -> list[dict]:
    seen, out = set(), []
    roots = [(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
             (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
             (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall")]
    for hive, path in roots:
        try:
            with winreg.OpenKey(hive, path) as k:
                for i in range(winreg.QueryInfoKey(k)[0]):
                    try:
                        with winreg.OpenKey(k, winreg.EnumKey(k, i)) as sk:
                            name = winreg.QueryValueEx(sk, "DisplayName")[0]
                            try:
                                version = winreg.QueryValueEx(sk, "DisplayVersion")[0]
                            except OSError:
                                version = ""
                    except OSError:
                        continue
                    if name and name not in seen and query.lower() in name.lower():
                        seen.add(name)
                        out.append({"name": name, "version": str(version)})
        except OSError:
            pass
    return sorted(out, key=lambda s: s["name"].lower())


def hardware(rt: Any) -> dict:
    cached = rt.db.kv_get("hardware")
    age = rt.db.kv_age("hardware")
    if cached and age is not None and age < 7 * 86400:
        return cached
    script = ("$o=[ordered]@{};"
              "$o.model=(Get-CimInstance Win32_ComputerSystem | % {\"$($_.Manufacturer) $($_.Model)\"});"
              "$o.cpu=(Get-CimInstance Win32_Processor | % Name);"
              "$o.gpus=@(Get-CimInstance Win32_VideoController | % Name);"
              "$o.ram_gb=[math]::Round((Get-CimInstance Win32_PhysicalMemory | Measure-Object Capacity -Sum).Sum/1GB,1);"
              "$o.disks=@(Get-CimInstance Win32_DiskDrive | % {\"$($_.Model) $([math]::Round($_.Size/1GB))GB\"});"
              "$o.os=(Get-CimInstance Win32_OperatingSystem | % {\"$($_.Caption) $($_.Version)\"});"
              "$o.bios=(Get-CimInstance Win32_BIOS | % SMBIOSBIOSVersion);"
              "$o | ConvertTo-Json -Compress")
    try:
        data = json.loads(proc.powershell(script, 40))
    except (proc.ProcError, subprocess.TimeoutExpired, json.JSONDecodeError) as e:
        raise ToolError(f"could not query hardware: {e}", "external", retryable=True)
    rt.db.kv_set("hardware", data)
    return data


def recent_events(days: int = 7) -> list[dict]:
    script = (f"$s=(Get-Date).AddDays(-{int(days)});"
              "$a=Get-WinEvent -FilterHashtable @{LogName='Application';ProviderName='Application Error','Application Hang','Windows Error Reporting';StartTime=$s} -MaxEvents 25 -ErrorAction SilentlyContinue;"
              "$b=Get-WinEvent -FilterHashtable @{LogName='System';Level=1,2;StartTime=$s} -MaxEvents 25 -ErrorAction SilentlyContinue;"
              "@($a)+@($b) | ? {$_} | Sort-Object TimeCreated -Descending | Select-Object -First 40 | % {"
              "[pscustomobject]@{time=$_.TimeCreated.ToString('yyyy-MM-dd HH:mm');source=$_.ProviderName;id=$_.Id;"
              "message=(($_.Message -split \"`n\")[0..1] -join ' ').Trim()}} | ConvertTo-Json -Compress")
    try:
        raw = proc.powershell(script, 45).strip()
    except (proc.ProcError, subprocess.TimeoutExpired) as e:
        raise ToolError(f"could not read the event log: {e}", "external", retryable=True)
    if not raw:
        return []
    data = json.loads(raw)
    data = [data] if isinstance(data, dict) else data
    for d in data:
        d["message"] = str(d.get("message", ""))[:300]
    return data


# ---------------------------------------------------------------- tools
@tool("system_overview", "CPU, memory, disks, battery, uptime, and the top processes by CPU and memory.",
      Tier.READ, group="system")
def system_overview(ctx: Ctx) -> Result:
    return Result(overview(), verified=True, evidence="sampled live")


@tool("system_processes", "List running processes sorted by cpu or memory.", Tier.READ, group="system",
      params={"sort_by": {"type": "string", "enum": ["cpu", "memory"], "default": "memory"},
              "limit": {"type": "integer", "default": 20, "maximum": 100}, "name": {"type": "string", "default": ""}})
def system_processes(ctx: Ctx, sort_by: str = "memory", limit: int = 20, name: str = "") -> Result:
    rows = [r for r in _process_table() if name.lower() in r["name"].lower()]
    rows.sort(key=lambda r: -(r["cpu"] if sort_by == "cpu" else r["mem_mb"]))
    return Result({"count": len(rows), "processes": rows[:limit]}, verified=True, evidence="sampled live")


@tool("system_gpu", "NVIDIA GPU utilisation, VRAM, temperature and the processes using it (via nvidia-smi).",
      Tier.READ, group="system")
def system_gpu(ctx: Ctx) -> Result:
    g = gpu()
    return Result(g, verified=g.get("available", False), evidence="nvidia-smi" if g.get("available") else "nvidia-smi unavailable")


@tool("system_network", "Network adapters that are up, traffic counters since boot, and connection count.",
      Tier.READ, group="system")
def system_network(ctx: Ctx) -> Result:
    import psutil
    stats, addrs, io = psutil.net_if_stats(), psutil.net_if_addrs(), psutil.net_io_counters(pernic=True)
    nics = []
    for name, st in stats.items():
        if not st.isup or name.lower().startswith("loopback"):
            continue
        ips = [a.address for a in addrs.get(name, []) if a.family.name == "AF_INET"]
        c = io.get(name)
        nics.append({"name": name, "speed_mbps": st.speed, "ipv4": ips,
                     "sent_mb": round(c.bytes_sent / 1048576) if c else None,
                     "received_mb": round(c.bytes_recv / 1048576) if c else None})
    try:
        conns = len(psutil.net_connections(kind="inet"))
    except psutil.Error:
        conns = None
    return Result({"adapters": nics, "open_connections": conns}, verified=True, evidence="read from the OS")


@tool("system_startup", "Programs configured to start with Windows (registry Run keys and Startup folder).",
      Tier.READ, group="system")
def system_startup(ctx: Ctx) -> Result:
    items = startup_items()
    return Result({"count": len(items), "items": items}, verified=True, evidence="read from registry and Startup folder")


@tool("system_hardware", "Hardware inventory: model, CPU, GPUs, RAM, disks, OS, BIOS.", Tier.READ, group="system", timeout=60)
def system_hardware(ctx: Ctx) -> Result:
    return Result(hardware(ctx.rt), verified=True, evidence="queried via CIM")


@tool("system_software", "Installed programs and versions (from the uninstall registry).", Tier.READ, group="system",
      params={"query": {"type": "string", "default": ""}, "limit": {"type": "integer", "default": 60, "maximum": 1000}})
def system_software(ctx: Ctx, query: str = "", limit: int = 60) -> Result:
    items = software(query)
    return Result({"count": len(items), "programs": items[:limit]}, verified=True, evidence="read from registry")


@tool("system_events", "Recent application crashes/hangs and critical system errors from the Windows event log.",
      Tier.READ, group="system", timeout=60,
      params={"days": {"type": "integer", "default": 7, "minimum": 1, "maximum": 60}})
def system_events(ctx: Ctx, days: int = 7) -> Result:
    ev = recent_events(days)
    return Result({"count": len(ev), "events": ev}, verified=True, evidence="read from the event log")


@tool("system_diagnose", "Gather a diagnostic bundle for a concern: heat, performance, storage, crashes, "
      "or general. Software can only see sensors and load — it cannot inspect fans, dust or thermal paste.",
      Tier.READ, group="system", timeout=120,
      params={"concern": {"type": "string", "enum": ["heat", "performance", "storage", "crashes", "general"], "default": "general"}})
def system_diagnose(ctx: Ctx, concern: str = "general") -> Result:
    ctx.progress("sampling CPU, memory and processes")
    bundle: dict[str, Any] = {"concern": concern, "overview": overview(1.0)}
    findings: list[str] = []
    ov = bundle["overview"]
    if concern in ("heat", "performance", "general"):
        ctx.progress("querying the GPU")
        bundle["gpu"] = g = gpu()
        if ov["cpu_percent"] > 60:
            hot = ", ".join(f"{t['name']} ({t['cpu']}%)" for t in ov["top_cpu"][:3])
            findings.append(f"CPU is busy at {ov['cpu_percent']}% — top: {hot}")
        if g.get("available"):
            if (g.get("temperature_c") or 0) >= 80:
                findings.append(f"GPU is hot: {g['temperature_c']}°C")
            if (g.get("utilization_percent") or 0) >= 50:
                findings.append(f"GPU is under load: {g['utilization_percent']}%")
        if ov["memory"]["percent"] > 85:
            findings.append(f"Memory is nearly full: {ov['memory']['percent']}% used")
        bundle["startup_item_count"] = len(startup_items())
    if concern in ("storage", "general"):
        for d in ov["disks"]:
            if d["used_percent"] > 90:
                findings.append(f"Drive {d['drive']} is {d['used_percent']}% full ({d['free_gb']} GB free)")
    if concern in ("crashes", "general"):
        ctx.progress("reading the event log")
        try:
            bundle["recent_events"] = ev = recent_events(7)
            if ev:
                findings.append(f"{len(ev)} crash/critical event(s) in the last 7 days; most recent: {ev[0]['source']}")
        except ToolError as e:
            bundle["recent_events_error"] = str(e)
    if concern == "heat":
        bundle["limits"] = ("CPU temperature is not exposed to user-mode software on this machine without a "
                            "vendor tool (Armoury Crate/HWiNFO). Fan speed, dust and thermal paste cannot be "
                            "checked from software.")
    bundle["findings"] = findings or ["Nothing abnormal in the sampled data."]
    return Result(bundle, verified=True, evidence="live measurements collected")
