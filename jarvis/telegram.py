"""Phone access through a private Telegram bot.

JARVIS polls Telegram over an outbound HTTPS connection, so nothing on the laptop is opened to the
internet. Only one Telegram account - the one that paired with the code shown in JARVIS - is
obeyed; messages from anyone else are ignored. Requests run exactly like typed ones: risky steps
arrive on the phone as Approve / Deny buttons. Off with the master switch.
"""
from __future__ import annotations

import json
import logging
import os
import secrets as pysecrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import secrets

log = logging.getLogger("jarvis.telegram")
API = "https://api.telegram.org/bot{token}/{method}"
PHONE_NOTE = ("\n\n(Sent from the user's phone. They cannot see this laptop's screen: to give them a file, "
              "call send_to_phone with its path. Keep the reply short.)")


class Telegram:
    def __init__(self, rt: Any):
        self.rt = rt
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.tasks: dict[str, int] = {}          # task id -> chat that asked for it
        self.pair_code: str | None = None
        self.last_error = ""
        rt.bus.listen(self._on_event)

    # ------------------------------------------------------------------ setup
    def token(self) -> str | None:
        return secrets.get_secret("telegram/token")

    def chat_id(self) -> int | None:
        v = self.rt.settings.get("telegram.chat_id")
        return int(v) if v else None

    def set_token(self, token: str) -> dict:
        token = "".join(ch for ch in token if 32 < ord(ch) < 127)
        me = self._call("getMe", token=token)          # raises if the token is wrong
        secrets.set_secret("telegram/token", token)
        self.rt.settings.update({"telegram": {"chat_id": None, "bot": me.get("username")}})
        self.pair_code = f"{pysecrets.randbelow(10 ** 6):06d}"
        self.restart()
        return self.status()

    def new_code(self) -> dict:
        self.pair_code = f"{pysecrets.randbelow(10 ** 6):06d}"
        return self.status()

    def unpair(self) -> dict:
        self.rt.settings.update({"telegram": {"chat_id": None}})
        self.pair_code = f"{pysecrets.randbelow(10 ** 6):06d}"
        return self.status()

    def status(self) -> dict:
        return {"configured": bool(self.token()), "bot": self.rt.settings.get("telegram.bot"),
                "paired": self.chat_id() is not None, "running": self.running(),
                "pair_code": None if self.chat_id() else self.pair_code, "last_error": self.last_error}

    # ------------------------------------------------------------------ lifecycle
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> None:
        if self.running() or not self.token() or not self.rt.power.active:
            return
        if not self.chat_id() and not self.pair_code:
            self.pair_code = f"{pysecrets.randbelow(10 ** 6):06d}"
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="telegram", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def restart(self) -> None:
        self.stop()
        if self._thread:
            self._thread.join(3)
        self.start()

    # ------------------------------------------------------------------ Telegram API
    def _call(self, method: str, token: str | None = None, http_timeout: float = 20, **params: Any) -> Any:
        url = API.format(token=token or self.token(), method=method)
        data = urllib.parse.urlencode({k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
                                       for k, v in params.items() if v is not None}).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=http_timeout) as r:  # noqa: S310
                body = json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read())
            except (json.JSONDecodeError, OSError):
                body = {"description": f"HTTP {e.code}"}
            raise RuntimeError(f"Telegram: {body.get('description', e.code)}") from None
        if not body.get("ok"):
            raise RuntimeError(f"Telegram: {body.get('description', 'request failed')}")
        return body["result"]

    def send(self, text: str, buttons: list | None = None, chat: int | None = None) -> None:
        chat = chat or self.chat_id()
        if not chat or not self.rt.power.active:
            return
        try:
            self._call("sendMessage", chat_id=chat, text=text[:4000],
                       reply_markup={"inline_keyboard": buttons} if buttons else None)
        except (RuntimeError, OSError) as e:
            self.last_error = str(e)

    def send_file(self, path: str, caption: str = "") -> None:
        chat = self.chat_id()
        if not chat:
            raise RuntimeError("no phone is paired with JARVIS")
        self.rt.power.require_active()
        boundary = "jarvis" + os.urandom(10).hex()
        name = os.path.basename(path).replace('"', "")
        with open(path, "rb") as f:
            data = f.read()
        body = b"".join([
            f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat}\r\n'.encode(),
            f'--{boundary}\r\nContent-Disposition: form-data; name="caption"\r\n\r\n{caption[:900]}\r\n'.encode(),
            f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n".encode(), data, f"\r\n--{boundary}--\r\n".encode()])
        req = urllib.request.Request(API.format(token=self.token(), method="sendDocument"), data=body,
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:  # noqa: S310
                if not json.loads(r.read()).get("ok"):
                    raise RuntimeError("Telegram did not accept the file")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Telegram refused the file (HTTP {e.code}); files over 50 MB cannot be sent") from None

    # ------------------------------------------------------------------ receiving
    def _loop(self) -> None:
        offset = None
        while not self._stop.is_set() and self.rt.power.active:
            try:
                updates = self._call("getUpdates", http_timeout=60, offset=offset, timeout=50,
                                     allowed_updates=["message", "callback_query"])
                self.last_error = ""
            except Exception as e:  # noqa: BLE001 — network drops are normal: back off and keep going
                self.last_error = str(e)[:200]
                if self._stop.wait(15):
                    break
                continue
            for u in updates if isinstance(updates, list) else []:
                offset = u["update_id"] + 1
                try:
                    self._handle(u)
                except Exception:  # noqa: BLE001 — one bad message must not stop the bridge
                    log.exception("telegram update failed")
        self.rt.db.close_thread()

    def _handle(self, u: dict) -> None:
        if "callback_query" in u:
            cq = u["callback_query"]
            if cq["from"]["id"] != self.chat_id():
                return
            kind, aid, verdict = (cq.get("data") or "::").split(":", 2)
            note = "Done."
            if kind == "ap":
                try:
                    self.rt.engine.decide(aid, verdict == "y")
                    note = "Approved." if verdict == "y" else "Denied."
                except Exception as e:  # noqa: BLE001 — already decided, expired, or JARVIS is off
                    note = str(e)[:150]
            self._call("answerCallbackQuery", callback_query_id=cq["id"], text=note)
            return
        msg = u.get("message") or {}
        chat, text = msg.get("chat", {}).get("id"), (msg.get("text") or "").strip()
        sender = msg.get("from", {}).get("id")
        if not chat or not text:
            return
        if self.chat_id() is None:
            if self.pair_code and text.replace("/start", "").replace("/pair", "").strip() == self.pair_code \
                    and msg.get("chat", {}).get("type") == "private":
                self.rt.settings.update({"telegram": {"chat_id": sender}})
                self.pair_code = None
                self.send("Paired. I'm JARVIS on your laptop. Ask me for anything there.", chat=chat)
                self.rt.notify("Phone paired", "Your Telegram account now controls JARVIS.", force=True)
            return                                       # strangers get no answer at all
        if sender != self.chat_id():
            return
        if text.lower() in ("/start", "/help"):
            self.send("Ask me anything you'd ask at the laptop: find files, combine PDFs, check email, run tasks. "
                      "Risky actions come here as Approve / Deny buttons.")
            return
        try:
            task = self.rt.ask_ai(text + PHONE_NOTE, title=text)
        except Exception as e:  # noqa: BLE001 — e.g. switched off
            self.send(f"I can't do that right now: {e}")
            return
        self.tasks[task["id"]] = chat
        self._call("sendChatAction", chat_id=chat, action="typing")
        threading.Thread(target=self._reply, args=(task["id"],), name="telegram-reply", daemon=True).start()

    def _reply(self, task_id: str) -> None:
        try:
            t = self.rt.engine.wait(task_id, 900, terminal=True)
            if not t:
                return
            res = t.get("result") or {}
            if t["state"] == "completed":
                self.send(res.get("answer") or "Done.")
            elif t["state"] == "failed":
                self.send("That didn't work: " + (t.get("error") or "unknown error")[:500])
            elif t["state"] == "cancelled":
                self.send("Cancelled.")
            else:
                self.send(f"Still working on it ({t['state']}).")
        finally:
            self.tasks.pop(task_id, None)
            self.rt.db.close_thread()

    def _on_event(self, kind: str, data: dict) -> None:
        if kind == "approval" and data.get("state") == "pending" and data.get("task_id") in self.tasks:
            aid = data["id"]
            threading.Thread(target=self.send, args=(f"Approve? {data.get('summary', '')}",
                                                     [[{"text": "Approve", "callback_data": f"ap:{aid}:y"},
                                                       {"text": "Deny", "callback_data": f"ap:{aid}:n"}]]),
                             daemon=True).start()
