"""Google Calendar, Gmail and Drive tools (ported from the original JARVIS).

Reading mail and documents is marked private: an outside agent has to ask before seeing them.
Sending mail, uploading and changing or deleting events always need approval.
"""
from __future__ import annotations

import base64
import datetime as dt
import os
import re
from email.message import EmailMessage
from typing import Any

from .. import google as g
from ..permissions import PermissionDenied, Tier, check_path
from . import Ctx, Result, ToolError, tool

CAL = "https://www.googleapis.com/calendar/v3"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
DRIVE = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
_EXPORT = {"application/vnd.google-apps.document": "text/plain", "application/vnd.google-apps.spreadsheet": "text/csv",
           "application/vnd.google-apps.presentation": "text/plain"}
_TYPES = {"doc": "application/vnd.google-apps.document", "sheet": "application/vnd.google-apps.spreadsheet",
          "slides": "application/vnd.google-apps.presentation", "folder": "application/vnd.google-apps.folder",
          "pdf": "application/pdf"}


# ---------------------------------------------------------------- time helpers
def parse_time(text: str) -> dt.datetime:
    """'2026-11-12 17:30', ISO 8601, or a bare date. Naive values are local time."""
    s = text.strip().replace("T", " ").replace("Z", "+00:00")
    for fmt in ("%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            d = dt.datetime.strptime(s, fmt)
            return d if d.tzinfo else d.astimezone()
        except ValueError:
            continue
    raise ToolError(f"could not read the time '{text}'. Use YYYY-MM-DD HH:MM.", "invalid_input")


def _fmt(when: dict) -> str:
    if "dateTime" in when:
        return dt.datetime.fromisoformat(when["dateTime"].replace("Z", "+00:00")).astimezone().strftime("%a %d %b %H:%M")
    return when.get("date", "") + " (all day)"


def _event(e: dict) -> dict:
    return {"id": e.get("id"), "title": e.get("summary", "(no title)"), "start": _fmt(e.get("start", {})),
            "end": _fmt(e.get("end", {})), "location": e.get("location"), "link": e.get("htmlLink")}


def _events(rt: Any, start: dt.datetime, end: dt.datetime, query: str = "", limit: int = 25) -> list[dict]:
    r = g.api(rt, "GET", f"{CAL}/calendars/primary/events", params={
        "timeMin": start.isoformat(), "timeMax": end.isoformat(), "singleEvents": "true", "orderBy": "startTime",
        "maxResults": limit, "q": query})
    return r.get("items", [])


# ---------------------------------------------------------------- calendar
@tool("calendar_events", "List upcoming Google Calendar events (default: the next 7 days). Optional text filter.",
      Tier.READ, group="google", private=True,
      params={"days_ahead": {"type": "integer", "default": 7, "minimum": 1, "maximum": 90},
              "query": {"type": "string", "default": ""}, "limit": {"type": "integer", "default": 20, "maximum": 100}})
def calendar_events(ctx: Ctx, days_ahead: int = 7, query: str = "", limit: int = 20) -> Result:
    now = dt.datetime.now().astimezone()
    items = _events(ctx.rt, now, now + dt.timedelta(days=days_ahead), query, limit)
    return Result({"count": len(items), "events": [_event(e) for e in items]}, verified=True, evidence="read from Google Calendar")


@tool("calendar_today", "Today's Google Calendar events.", Tier.READ, group="google", private=True)
def calendar_today(ctx: Ctx) -> Result:
    start = dt.datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    items = _events(ctx.rt, start, start + dt.timedelta(days=1))
    return Result({"date": start.strftime("%A %d %B"), "count": len(items), "events": [_event(e) for e in items]},
                  verified=True, evidence="read from Google Calendar")


@tool("calendar_free_slots", "Find free slots of a given length on a date, within working hours.", Tier.READ,
      group="google", private=True,
      params={"date": {"type": "string"}, "duration_minutes": {"type": "integer", "default": 60, "minimum": 5, "maximum": 720},
              "day_start_hour": {"type": "integer", "default": 9, "minimum": 0, "maximum": 23},
              "day_end_hour": {"type": "integer", "default": 21, "minimum": 1, "maximum": 24}}, required=["date"])
def calendar_free_slots(ctx: Ctx, date: str, duration_minutes: int = 60, day_start_hour: int = 9, day_end_hour: int = 21) -> Result:
    day = parse_time(date).replace(hour=0, minute=0, second=0, microsecond=0)
    lo, hi = day + dt.timedelta(hours=day_start_hour), day + dt.timedelta(hours=day_end_hour)
    busy = []
    for e in _events(ctx.rt, lo, hi, limit=100):
        if "dateTime" in e.get("start", {}):
            busy.append((dt.datetime.fromisoformat(e["start"]["dateTime"].replace("Z", "+00:00")),
                         dt.datetime.fromisoformat(e["end"]["dateTime"].replace("Z", "+00:00"))))
    slots, cursor, need = [], lo, dt.timedelta(minutes=duration_minutes)
    for s, e in sorted(busy):
        if s - cursor >= need:
            slots.append({"start": cursor.strftime("%H:%M"), "end": s.astimezone().strftime("%H:%M")})
        cursor = max(cursor, e)
    if hi - cursor >= need:
        slots.append({"start": cursor.astimezone().strftime("%H:%M"), "end": hi.strftime("%H:%M")})
    return Result({"date": day.strftime("%A %d %B"), "free": slots}, verified=True, evidence=f"{len(busy)} busy block(s) considered")


@tool("calendar_create", "Create an event on your own Google Calendar. Times are local 'YYYY-MM-DD HH:MM'. "
      "Give `end` or `duration_minutes`.", Tier.REVERSIBLE, group="google",
      params={"title": {"type": "string", "maxLength": 300}, "start": {"type": "string"}, "end": {"type": "string"},
              "duration_minutes": {"type": "integer", "default": 60, "minimum": 5, "maximum": 1440},
              "description": {"type": "string", "default": "", "maxLength": 4000},
              "location": {"type": "string", "default": ""},
              "reminder_minutes": {"type": "integer", "default": 15, "minimum": 0, "maximum": 10080}},
      required=["title", "start"])
def calendar_create(ctx: Ctx, title: str, start: str, end: str | None = None, duration_minutes: int = 60,
                    description: str = "", location: str = "", reminder_minutes: int = 15) -> Result:
    s = parse_time(start)
    e = parse_time(end) if end else s + dt.timedelta(minutes=duration_minutes)
    if e <= s:
        raise ToolError("the event must end after it starts", "invalid_input")
    made = g.api(ctx.rt, "POST", f"{CAL}/calendars/primary/events", body={
        "summary": title, "description": description, "location": location,
        "start": {"dateTime": s.isoformat()}, "end": {"dateTime": e.isoformat()},
        "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": reminder_minutes}]}})
    back = g.api(ctx.rt, "GET", f"{CAL}/calendars/primary/events/{made['id']}")     # confirm it is really there
    ok = back.get("summary") == title and back.get("status") != "cancelled"
    return Result(_event(back), verified=ok, evidence="event fetched back from the calendar" if ok else "event not found after creating")


def _event_line(rt: Any, event_id: str) -> str:
    try:
        e = _event(g.api(rt, "GET", f"{CAL}/calendars/primary/events/{event_id}"))
        return f"{e['title']} — {e['start']}"
    except ToolError as err:
        return f"(could not load the event: {err})"


@tool("calendar_update", "Change an existing event's title, time, description or location. Needs approval.",
      Tier.CONSEQUENTIAL, group="google",
      params={"event_id": {"type": "string"}, "title": {"type": "string"}, "start": {"type": "string"},
              "end": {"type": "string"}, "description": {"type": "string"}, "location": {"type": "string"}},
      required=["event_id"],
      explain=lambda rt, a: {"summary": f"Change calendar event: {_event_line(rt, a['event_id'])}",
                             "affected": [f"{k} → {v}" for k, v in a.items() if k != "event_id" and v],
                             "risk": "The event is modified on Google Calendar.", "reversible": True})
def calendar_update(ctx: Ctx, event_id: str, title: str | None = None, start: str | None = None, end: str | None = None,
                    description: str | None = None, location: str | None = None) -> Result:
    cur = g.api(ctx.rt, "GET", f"{CAL}/calendars/primary/events/{event_id}")
    patch: dict[str, Any] = {}
    if title:
        patch["summary"] = title
    if description is not None:
        patch["description"] = description
    if location is not None:
        patch["location"] = location
    if start:
        s = parse_time(start)
        patch["start"] = {"dateTime": s.isoformat()}
        if not end and "dateTime" in cur.get("start", {}):            # keep the original length
            old_s = dt.datetime.fromisoformat(cur["start"]["dateTime"].replace("Z", "+00:00"))
            old_e = dt.datetime.fromisoformat(cur["end"]["dateTime"].replace("Z", "+00:00"))
            patch["end"] = {"dateTime": (s + (old_e - old_s)).isoformat()}
    if end:
        patch["end"] = {"dateTime": parse_time(end).isoformat()}
    if not patch:
        raise ToolError("nothing to change", "invalid_input")
    back = g.api(ctx.rt, "PATCH", f"{CAL}/calendars/primary/events/{event_id}", body=patch)
    return Result(_event(back), verified=True, evidence="Google returned the updated event")


@tool("calendar_delete", "Delete a calendar event. Always needs approval.", Tier.DESTRUCTIVE, group="google",
      params={"event_id": {"type": "string"}}, required=["event_id"],
      explain=lambda rt, a: {"summary": f"Delete calendar event: {_event_line(rt, a['event_id'])}",
                             "risk": "The event is removed from Google Calendar.", "reversible": False})
def calendar_delete(ctx: Ctx, event_id: str) -> Result:
    g.api(ctx.rt, "DELETE", f"{CAL}/calendars/primary/events/{event_id}")
    try:
        gone = g.api(ctx.rt, "GET", f"{CAL}/calendars/primary/events/{event_id}").get("status") == "cancelled"
    except ToolError as e:
        gone = e.kind == "not_found"
    return Result({"deleted": event_id}, verified=gone, evidence="event is gone" if gone else "event still present")


# ---------------------------------------------------------------- gmail
def _header(msg: dict, name: str) -> str:
    for h in msg.get("payload", {}).get("headers", []):
        if h["name"].lower() == name.lower():
            return h["value"]
    return ""


def _summary(rt: Any, mid: str) -> dict:
    m = g.api(rt, "GET", f"{GMAIL}/messages/{mid}", params={"format": "metadata", "metadataHeaders": ["From", "Subject", "Date"]})
    return {"id": m["id"], "thread_id": m.get("threadId"), "from": _header(m, "From"), "subject": _header(m, "Subject"),
            "date": _header(m, "Date"), "unread": "UNREAD" in m.get("labelIds", []), "snippet": m.get("snippet", "")[:200]}


def _body_text(payload: dict) -> str:
    def decode(part: dict) -> str:
        data = part.get("body", {}).get("data")
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace") if data else ""
    plain, htmlish = [], []

    def walk(p: dict) -> None:
        mime = p.get("mimeType", "")
        if mime == "text/plain":
            plain.append(decode(p))
        elif mime == "text/html":
            htmlish.append(decode(p))
        for sub in p.get("parts", []) or []:
            walk(sub)
    walk(payload)
    if plain:
        return "\n".join(plain)
    text = re.sub(r"<(style|script)\b.*?</\1>", " ", "\n".join(htmlish), flags=re.S | re.I)
    return re.sub(r"\s+\n", "\n", re.sub(r"[ \t]+", " ", re.sub(r"<[^>]+>", " ", text))).strip()


@tool("gmail_list", "List emails. `query` uses Gmail search syntax (from:, subject:, newer_than:2d, is:unread ...). "
      "Default: the inbox.", Tier.READ, group="google", private=True,
      params={"query": {"type": "string", "default": "in:inbox"}, "unread_only": {"type": "boolean", "default": False},
              "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 30}})
def gmail_list(ctx: Ctx, query: str = "in:inbox", unread_only: bool = False, limit: int = 10) -> Result:
    q = (query + " is:unread") if unread_only else query
    r = g.api(ctx.rt, "GET", f"{GMAIL}/messages", params={"q": q, "maxResults": limit})
    mails = []
    for m in r.get("messages", []):
        ctx.check_cancel()
        mails.append(_summary(ctx.rt, m["id"]))
    return Result({"count": len(mails), "query": q, "emails": mails}, verified=True, evidence="read from Gmail")


@tool("gmail_read", "Read one email in full by id.", Tier.READ, group="google", private=True,
      params={"message_id": {"type": "string"}, "max_chars": {"type": "integer", "default": 8000, "maximum": 40000}},
      required=["message_id"])
def gmail_read(ctx: Ctx, message_id: str, max_chars: int = 8000) -> Result:
    m = g.api(ctx.rt, "GET", f"{GMAIL}/messages/{message_id}", params={"format": "full"})
    body = _body_text(m.get("payload", {}))
    return Result({"id": m["id"], "thread_id": m.get("threadId"), "from": _header(m, "From"), "to": _header(m, "To"),
                   "subject": _header(m, "Subject"), "date": _header(m, "Date"), "body": body[:max_chars],
                   "truncated": len(body) > max_chars}, verified=True, evidence="read from Gmail")


@tool("gmail_unread_count", "How many unread emails are in the inbox.", Tier.READ, group="google", private=True)
def gmail_unread_count(ctx: Ctx) -> Result:
    r = g.api(ctx.rt, "GET", f"{GMAIL}/labels/INBOX")
    return Result({"unread": r.get("messagesUnread", 0), "total": r.get("messagesTotal", 0)}, verified=True, evidence="read from Gmail")


def _raw(to: str, subject: str, body: str, extra: dict | None = None) -> str:
    if not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+(\s*,\s*[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+)*", to.strip()):
        raise ToolError(f"'{to}' is not a valid email address list", "invalid_input")
    msg = EmailMessage()
    msg["To"], msg["Subject"] = to.strip(), subject
    for k, v in (extra or {}).items():
        if v:
            msg[k] = v
    msg.set_content(body)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode()


@tool("gmail_draft", "Save an email as a draft (nothing is sent).", Tier.REVERSIBLE, group="google",
      params={"to": {"type": "string"}, "subject": {"type": "string", "maxLength": 400}, "body": {"type": "string", "maxLength": 50000}},
      required=["to", "subject", "body"])
def gmail_draft(ctx: Ctx, to: str, subject: str, body: str) -> Result:
    d = g.api(ctx.rt, "POST", f"{GMAIL}/drafts", body={"message": {"raw": _raw(to, subject, body)}})
    back = g.api(ctx.rt, "GET", f"{GMAIL}/drafts/{d['id']}", params={"format": "minimal"})
    return Result({"draft_id": d["id"], "to": to, "subject": subject}, verified=back.get("id") == d["id"],
                  evidence="draft present in Gmail")


def _send_explain(rt: Any, a: dict) -> dict:
    if a.get("draft_id"):
        return {"summary": f"Send the saved draft {a['draft_id']}", "risk": "The email is sent from your account and cannot be recalled.", "reversible": False}
    return {"summary": f"Send email to {a.get('to')}: {a.get('subject')}", "affected": (a.get("body") or "").splitlines()[:80],
            "risk": "The email is sent from your account and cannot be recalled.", "reversible": False}


@tool("gmail_send", "Send an email from your account (or send an existing draft by draft_id). Always needs approval; "
      "the approval shows the recipient and the full text.", Tier.CONSEQUENTIAL, group="google", explain=_send_explain,
      params={"to": {"type": "string"}, "subject": {"type": "string", "maxLength": 400},
              "body": {"type": "string", "maxLength": 50000}, "draft_id": {"type": "string"}})
def gmail_send(ctx: Ctx, to: str | None = None, subject: str | None = None, body: str | None = None,
               draft_id: str | None = None) -> Result:
    if draft_id:
        sent = g.api(ctx.rt, "POST", f"{GMAIL}/drafts/send", body={"id": draft_id})
    else:
        if not (to and subject is not None and body):
            raise ToolError("give `to`, `subject` and `body`, or a `draft_id`", "invalid_input")
        sent = g.api(ctx.rt, "POST", f"{GMAIL}/messages/send", body={"raw": _raw(to, subject, body)})
    back = g.api(ctx.rt, "GET", f"{GMAIL}/messages/{sent['id']}", params={"format": "minimal"})
    ok = "SENT" in back.get("labelIds", [])
    return Result({"message_id": sent["id"], "to": to}, verified=ok, evidence="message is in Sent" if ok else "not found in Sent")


def _reply_tier(rt: Any, args: dict) -> Tier:
    return Tier.CONSEQUENTIAL if args.get("send") else Tier.REVERSIBLE


@tool("gmail_reply", "Reply to an email. By default the reply is saved as a draft; with send=true it is sent "
      "(needs approval).", Tier.REVERSIBLE, group="google", tier_fn=_reply_tier,
      params={"message_id": {"type": "string"}, "body": {"type": "string", "maxLength": 50000},
              "send": {"type": "boolean", "default": False}}, required=["message_id", "body"],
      explain=lambda rt, a: {"summary": f"Send a reply to message {a['message_id']}", "affected": a["body"].splitlines()[:80],
                             "risk": "The reply is sent from your account and cannot be recalled.", "reversible": False})
def gmail_reply(ctx: Ctx, message_id: str, body: str, send: bool = False) -> Result:
    m = g.api(ctx.rt, "GET", f"{GMAIL}/messages/{message_id}",
              params={"format": "metadata", "metadataHeaders": ["From", "Subject", "Message-ID", "Reply-To"]})
    to = _header(m, "Reply-To") or _header(m, "From")
    addr = re.search(r"<([^>]+)>", to)
    subject = _header(m, "Subject")
    raw = _raw(addr.group(1) if addr else to, subject if subject.lower().startswith("re:") else "Re: " + subject, body,
               {"In-Reply-To": _header(m, "Message-ID"), "References": _header(m, "Message-ID")})
    message = {"raw": raw, "threadId": m.get("threadId")}
    if send:
        sent = g.api(ctx.rt, "POST", f"{GMAIL}/messages/send", body=message)
        back = g.api(ctx.rt, "GET", f"{GMAIL}/messages/{sent['id']}", params={"format": "minimal"})
        return Result({"sent_message_id": sent["id"], "to": to}, verified="SENT" in back.get("labelIds", []), evidence="reply is in Sent")
    d = g.api(ctx.rt, "POST", f"{GMAIL}/drafts", body={"message": message})
    return Result({"draft_id": d["id"], "to": to}, verified=True, evidence="reply saved as a draft")


@tool("gmail_modify", "Archive an email, or mark it read/unread.", Tier.REVERSIBLE, group="google",
      params={"message_id": {"type": "string"}, "action": {"type": "string", "enum": ["archive", "mark_read", "mark_unread"]}},
      required=["message_id", "action"])
def gmail_modify(ctx: Ctx, message_id: str, action: str) -> Result:
    change = {"archive": {"removeLabelIds": ["INBOX"]}, "mark_read": {"removeLabelIds": ["UNREAD"]},
              "mark_unread": {"addLabelIds": ["UNREAD"]}}[action]
    r = g.api(ctx.rt, "POST", f"{GMAIL}/messages/{message_id}/modify", body=change)
    labels = r.get("labelIds", [])
    ok = {"archive": "INBOX" not in labels, "mark_read": "UNREAD" not in labels, "mark_unread": "UNREAD" in labels}[action]
    return Result({"message_id": message_id, "action": action}, verified=ok, evidence="labels confirmed by Gmail")


# ---------------------------------------------------------------- drive
def _file(f: dict) -> dict:
    return {"id": f["id"], "name": f.get("name"), "type": f.get("mimeType", "").rsplit(".", 1)[-1].rsplit("/", 1)[-1],
            "modified": (f.get("modifiedTime") or "")[:16].replace("T", " "), "size": int(f["size"]) if f.get("size") else None,
            "link": f.get("webViewLink")}


_FIELDS = "files(id,name,mimeType,modifiedTime,size,webViewLink)"


@tool("drive_search", "Search Google Drive by name or content. Optional type: doc, sheet, slides, folder, pdf.",
      Tier.READ, group="google", private=True,
      params={"query": {"type": "string"}, "type": {"type": "string", "enum": list(_TYPES)},
              "limit": {"type": "integer", "default": 15, "maximum": 50}}, required=["query"])
def drive_search(ctx: Ctx, query: str, type: str | None = None, limit: int = 15) -> Result:  # noqa: A002
    safe = query.replace("\\", "\\\\").replace("'", "\\'")
    q = f"(name contains '{safe}' or fullText contains '{safe}') and trashed = false"
    if type:
        q += f" and mimeType = '{_TYPES[type]}'"
    r = g.api(ctx.rt, "GET", f"{DRIVE}/files", params={"q": q, "pageSize": limit, "fields": _FIELDS, "orderBy": "modifiedTime desc"})
    files = [_file(f) for f in r.get("files", [])]
    return Result({"count": len(files), "files": files}, verified=True, evidence="read from Google Drive")


@tool("drive_list", "List files in a Drive folder (default: the top level), newest first.", Tier.READ, group="google",
      private=True, params={"folder_id": {"type": "string", "default": "root"}, "limit": {"type": "integer", "default": 25, "maximum": 100}})
def drive_list(ctx: Ctx, folder_id: str = "root", limit: int = 25) -> Result:
    if not re.fullmatch(r"[\w-]+", folder_id):
        raise ToolError("invalid folder id", "invalid_input")
    r = g.api(ctx.rt, "GET", f"{DRIVE}/files", params={"q": f"'{folder_id}' in parents and trashed = false", "pageSize": limit,
                                                       "fields": _FIELDS, "orderBy": "folder,modifiedTime desc"})
    files = [_file(f) for f in r.get("files", [])]
    return Result({"count": len(files), "files": files}, verified=True, evidence="read from Google Drive")


@tool("drive_read", "Read the text of a Drive file (Google Docs/Sheets/Slides are exported as text; plain text files "
      "are read directly).", Tier.READ, group="google", private=True,
      params={"file_id": {"type": "string"}, "max_chars": {"type": "integer", "default": 12000, "maximum": 60000}},
      required=["file_id"])
def drive_read(ctx: Ctx, file_id: str, max_chars: int = 12000) -> Result:
    meta = g.api(ctx.rt, "GET", f"{DRIVE}/files/{file_id}", params={"fields": "id,name,mimeType,size"})
    mime = meta.get("mimeType", "")
    if mime in _EXPORT:
        data = g.api(ctx.rt, "GET", f"{DRIVE}/files/{file_id}/export", params={"mimeType": _EXPORT[mime]}, raw=True)
    elif mime.startswith("text/") or mime in ("application/json", "application/xml"):
        data = g.api(ctx.rt, "GET", f"{DRIVE}/files/{file_id}", params={"alt": "media"}, raw=True)
    else:
        raise ToolError(f"'{meta.get('name')}' is a {mime} file; only documents and text can be read as text. "
                        "Use drive_download to save it locally.", "invalid_input")
    text = data.decode("utf-8", "replace")
    return Result({"name": meta.get("name"), "chars": len(text), "truncated": len(text) > max_chars, "content": text[:max_chars]},
                  verified=True, evidence="read from Google Drive")


@tool("drive_storage", "Google Drive storage used and available.", Tier.READ, group="google")
def drive_storage(ctx: Ctx) -> Result:
    q = g.api(ctx.rt, "GET", f"{DRIVE}/about", params={"fields": "storageQuota,user(emailAddress)"})
    s = q.get("storageQuota", {})
    gb = lambda v: round(int(v) / 1024 ** 3, 2) if v else None  # noqa: E731
    return Result({"account": q.get("user", {}).get("emailAddress"), "used_gb": gb(s.get("usage")), "limit_gb": gb(s.get("limit"))},
                  verified=True, evidence="read from Google Drive")


@tool("drive_create_doc", "Create a Google Doc with the given text.", Tier.REVERSIBLE, group="google",
      params={"title": {"type": "string", "maxLength": 300}, "content": {"type": "string", "default": "", "maxLength": 500000},
              "folder_id": {"type": "string"}}, required=["title"])
def drive_create_doc(ctx: Ctx, title: str, content: str = "", folder_id: str | None = None) -> Result:
    meta = {"name": title, "mimeType": "application/vnd.google-apps.document", **({"parents": [folder_id]} if folder_id else {})}
    f = _multipart(ctx.rt, meta, content.encode("utf-8"), "text/plain")
    return Result(_file(f), verified=bool(f.get("id")), evidence="Google returned the new document")


@tool("drive_create_folder", "Create a folder in Google Drive.", Tier.REVERSIBLE, group="google",
      params={"name": {"type": "string", "maxLength": 300}, "parent_id": {"type": "string"}}, required=["name"])
def drive_create_folder(ctx: Ctx, name: str, parent_id: str | None = None) -> Result:
    f = g.api(ctx.rt, "POST", f"{DRIVE}/files", params={"fields": "id,name,mimeType,webViewLink"},
              body={"name": name, "mimeType": _TYPES["folder"], **({"parents": [parent_id]} if parent_id else {})})
    return Result(_file(f), verified=bool(f.get("id")), evidence="Google returned the new folder")


def _multipart(rt: Any, meta: dict, data: bytes, mime: str) -> dict:
    import json
    boundary = "jarvis" + os.urandom(12).hex()
    body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{json.dumps(meta)}\r\n"
            f"--{boundary}\r\nContent-Type: {mime}\r\n\r\n").encode() + data + f"\r\n--{boundary}--".encode()
    return g.api(rt, "POST", UPLOAD, params={"uploadType": "multipart", "fields": "id,name,mimeType,size,webViewLink,modifiedTime"},
                 data=body, headers={"Content-Type": f"multipart/related; boundary={boundary}"})


@tool("drive_upload", "Upload a local file to Google Drive. Needs approval (a copy of the file leaves this computer).",
      Tier.CONSEQUENTIAL, group="google", timeout=600,
      params={"local_path": {"type": "string"}, "folder_id": {"type": "string"}, "name": {"type": "string"}},
      required=["local_path"],
      explain=lambda rt, a: {"summary": f"Upload {a['local_path']} to Google Drive", "affected": [a["local_path"]],
                             "risk": "A copy of this file is stored in your Google account.", "reversible": True})
def drive_upload(ctx: Ctx, local_path: str, folder_id: str | None = None, name: str | None = None) -> Result:
    import mimetypes
    try:
        p = check_path(ctx.rt.settings, local_path, False, ctx.origin)
    except PermissionDenied as e:
        raise ToolError(str(e), "permission")
    if not os.path.isfile(p):
        raise ToolError(f"no such file: {p}", "not_found")
    size = os.path.getsize(p)
    if size > 20_000_000:
        raise ToolError("files over 20 MB are not uploaded by JARVIS; use the Drive app for those", "invalid_input")
    with open(p, "rb") as f:
        data = f.read()
    meta = {"name": name or os.path.basename(p), **({"parents": [folder_id]} if folder_id else {})}
    up = _multipart(ctx.rt, meta, data, mimetypes.guess_type(p)[0] or "application/octet-stream")
    ok = int(up.get("size") or -1) == size
    return Result(_file(up), verified=ok, evidence="uploaded size matches the local file" if ok else "size could not be confirmed")


@tool("drive_download", "Save a Drive file to a local folder (never overwrites).", Tier.REVERSIBLE, group="google",
      private=True, timeout=600, params={"file_id": {"type": "string"}, "folder": {"type": "string"}}, required=["file_id"])
def drive_download(ctx: Ctx, file_id: str, folder: str | None = None) -> Result:
    from .. import win32
    from .files import _unique
    meta = g.api(ctx.rt, "GET", f"{DRIVE}/files/{file_id}", params={"fields": "id,name,mimeType,size"})
    mime, name = meta.get("mimeType", ""), re.sub(r'[<>:"/\\|?*]', "_", meta.get("name") or file_id)
    if mime in _EXPORT or mime.startswith("application/vnd.google-apps"):
        data = g.api(ctx.rt, "GET", f"{DRIVE}/files/{file_id}/export", params={"mimeType": "application/pdf"}, raw=True)
        name += ".pdf"
    else:
        data = g.api(ctx.rt, "GET", f"{DRIVE}/files/{file_id}", params={"alt": "media"}, raw=True)
    try:
        dest = check_path(ctx.rt.settings, os.path.join(folder or win32.known_folder("downloads"), name), True, ctx.origin)
    except PermissionDenied as e:
        raise ToolError(str(e), "permission")
    dest = _unique(dest)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "wb") as f:
        f.write(data)
    return Result({"saved_to": dest, "bytes": len(data)}, verified=os.path.getsize(dest) == len(data), evidence="file written and size confirmed")
