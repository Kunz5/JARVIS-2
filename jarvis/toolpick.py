"""Choose which tools to describe to the model for one request, and describe them compactly.

Free cloud tiers allow only a few thousand tokens a minute, and 80+ tool definitions would use
most of that before the question is even read. So: pick the handful that fit the request, keep
`run_script` (which can do anything else), and give the model `more_tools` to ask for others.
"""
from __future__ import annotations

import re

from .tools import REGISTRY

HINTS = {
    "file_search": "find search file files where locate pdf document documents photo photos picture image report downloaded edited size",
    "file_open": "open show file pdf document report paper resume photo",
    "file_list": "list folder directory contents",
    "file_read": "read summarise summarize contents text inside",
    "file_grep": "contains mentions inside text",
    "file_write": "write create save text file html",
    "file_move": "move rename",
    "file_batch_move": "organise organize sort tidy",
    "folder_organize_plan": "organise organize sort tidy clean downloads",
    "file_delete": "delete remove trash",
    "folder_create": "create folder directory",
    "app_launch": "open launch start app application",
    "app_list": "installed applications apps",
    "url_open": "open website site link url youtube page browser",
    "web_search": "search google web internet online lookup look latest news timetable price",
    "web_fetch": "read page article website latest news timetable",
    "window_list": "windows tabs running",
    "window_focus": "switch focus bring window tab",
    "window_action": "close minimize minimise maximize window tab shut browser",
    "process_kill": "kill force quit end task",
    "system_overview": "cpu memory ram disk space storage battery uptime slow usage drive free",
    "system_diagnose": "slow lag hot heat overheating fan noise crash problem diagnose",
    "system_processes": "process processes using memory cpu",
    "system_gpu": "gpu graphics vram temperature",
    "system_network": "network wifi internet connection ip",
    "system_hardware": "hardware specs model laptop",
    "system_software": "installed software version programs",
    "system_startup": "startup boot autostart",
    "system_events": "crash crashes error event log bluescreen",
    "note_add": "remember note save memorise memorize preference",
    "note_search": "recall remember notes know told",
    "reminder_set": "remind reminder alarm timer later tonight tomorrow",
    "reminder_list": "reminders pending alarms",
    "pdf_merge": "combine merge join compile pdf pdfs single one certificates",
    "send_to_phone": "send phone me mobile return give",
    "schedule_action": "at later schedule send tomorrow timed delay",
    "camera_snapshot": "camera photo picture selfie snapshot webcam me",
    "notify": "notify notification popup alert",
    "speak": "say speak aloud voice",
    "clipboard_set": "copy clipboard",
    "keys_type": "type write into enter text",
    "keys_press": "press shortcut key keys",
    "lock_screen": "lock",
    "run_command": "command terminal run",
    "project_list": "project projects code repo",
    "project_info": "project dependencies",
    "project_open": "open project code",
    "project_run": "test tests run build project",
    "skill_save": "skill teach automate whenever system routine",
    "calendar_events": "calendar event events schedule meeting upcoming week",
    "calendar_today": "calendar today schedule",
    "calendar_create": "calendar event add block schedule meeting appointment",
    "calendar_update": "calendar move change reschedule event",
    "calendar_delete": "calendar cancel delete event",
    "calendar_free_slots": "free slot available time calendar",
    "gmail_list": "email emails mail gmail inbox unread latest from",
    "gmail_read": "email mail read open message",
    "gmail_send": "email mail send",
    "gmail_draft": "email mail draft write compose",
    "gmail_reply": "email reply respond",
    "gmail_modify": "email archive mark",
    "gmail_unread_count": "unread emails count",
    "drive_search": "drive google search document",
    "drive_list": "drive files list",
    "drive_read": "drive read document",
    "drive_upload": "drive upload backup",
    "drive_download": "drive download",
    "drive_storage": "drive storage quota",
    "drive_create_doc": "drive google doc create",
}
COMPANIONS = {
    "file_search": ["file_open"], "pdf_merge": ["file_search", "send_to_phone"], "gmail_list": ["gmail_read"], "gmail_send": ["gmail_draft"],
    "gmail_reply": ["gmail_list"], "calendar_create": ["calendar_events"], "calendar_update": ["calendar_events"],
    "calendar_delete": ["calendar_events"], "window_action": ["window_list"], "window_focus": ["window_list"],
    "drive_read": ["drive_search"], "file_batch_move": ["folder_organize_plan"],
}
BASIC = ["file_search", "file_open", "app_launch", "url_open", "web_search", "system_overview", "note_search", "reminder_set"]
_STOP = set("the a an and or of to in on for with my me i is are was be it this that what how please can you do does "
            "now just then again more some any all new its im".split())

MORE_TOOLS = {"type": "function", "function": {
    "name": "more_tools",
    "description": "Get additional tools when the ones offered cannot do the job. Say what you need.",
    "parameters": {"type": "object", "properties": {"need": {"type": "string"}}, "required": ["need"]}}}


def _words(text: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z]{2,}", text.lower()):
        if w not in _STOP:
            out.add(w)
            if len(w) > 3 and w.endswith("s"):
                out.add(w[:-1])
    return out


def rank(text: str, limit: int = 8) -> list[str]:
    from .tools import load_all
    load_all()                                   # registration happens on import
    words = _words(text)
    scored = []
    for name, t in REGISTRY.items():
        if not t.agent:
            continue
        hints = set(HINTS.get(name, "").split())
        parts = set(name.split("_"))
        score = 3 * len(words & hints) + 2 * len(words & parts) + (1 if words & _words(t.description) else 0)
        if score >= 3:
            scored.append((-score, name))
    chosen = [n for _, n in sorted(scored)][:limit]
    for name in list(chosen):
        for extra in COMPANIONS.get(name, []):
            if extra not in chosen and len(chosen) < limit + 3:
                chosen.append(extra)
    return chosen


def compact(name: str) -> dict:
    t = REGISTRY[name]
    props = {}
    for key, spec in t.params.items():
        p = {"type": spec.get("type", "string")}
        if "enum" in spec:
            p["enum"] = spec["enum"]
        if p["type"] == "array":
            p["items"] = {"type": (spec.get("items") or {}).get("type", "string")}
        props[key] = p
    return {"type": "function", "function": {"name": name, "description": t.description.split(". ")[0][:110],
                                             "parameters": {"type": "object", "properties": props, "required": t.required}}}


def select(text: str, earlier: str = "", limit: int = 8) -> list[str]:
    chosen = rank(text, limit)
    if earlier and (len(_words(text)) <= 4 or not chosen):
        chosen += [n for n in rank(earlier, limit) if n not in chosen][: max(0, limit - len(chosen)) or limit]
    if not chosen:
        chosen = [n for n in BASIC if n in REGISTRY]
    if "run_script" in REGISTRY and "run_script" not in chosen:
        chosen.append("run_script")
    return chosen
