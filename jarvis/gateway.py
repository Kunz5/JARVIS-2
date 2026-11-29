"""Intelligence gateway: provider-independent access to cloud chat models.

All supported providers speak the OpenAI chat-completions dialect, so one adapter covers them.
Handles streaming, tool calls, timeouts, rate limits, cooldowns and fallback between providers.
Keys live in Windows Credential Manager. No request is ever made while JARVIS is switched off.
"""
from __future__ import annotations

import json
import logging
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from . import secrets

log = logging.getLogger("jarvis.gateway")
UA = "jarvis-runtime/2.0"


# An error that means "this model name is gone", as opposed to any other bad request.
_RETIRED = re.compile(r"model.{0,80}(does not exist|not found|no longer available|decommission|deprecat|"
                      r"not supported|is not a valid|unknown model|invalid model)|"
                      r"(unknown|invalid|unsupported) model", re.I | re.S)


_OVERLOADED = re.compile(r"high demand|overloaded|currently unavailable|try again later|UNAVAILABLE", re.I)


def _is_gemini(base: str) -> bool:
    return "generativelanguage.googleapis.com" in base


def adapt_for_provider(base: str, messages: list[dict], tools: list[dict] | None) -> tuple[list[dict], list[dict] | None]:
    """Each provider speaks a slightly different dialect of the same API. One conversation can move
    between providers mid-task (rate limits, outages), so the history is adjusted per request:

      Gemini   requires every earlier tool call to carry the signature Gemini itself attached.
               Tool calls made by another provider have none, so those turns are rewritten as
               plain text ("I called X, it returned Y"). Gemini's own calls are kept as they are.
      others   reject unknown fields (Gemini's signatures) and some validate tool arguments
               strictly, refusing `null` for an optional argument. Signatures are removed and
               optional arguments are declared as also accepting null.
    """
    import copy
    if _is_gemini(base):
        foreign: dict[str, str] = {}
        out: list[dict] = []
        pending: list[str] = []
        for m in messages:
            calls = m.get("tool_calls") if m.get("role") == "assistant" else None
            if calls and any("extra_content" not in c for c in calls):
                for c in calls:
                    foreign[c["id"]] = c["function"]["name"]
                used = "; ".join(f"{c['function']['name']}({c['function']['arguments'][:300]})" for c in calls)
                out.append({"role": "assistant", "content": ((m.get("content") or "") + f"\n[I called: {used}]").strip()})
                continue
            if m.get("role") == "tool" and m.get("tool_call_id") in foreign:
                pending.append(f"{foreign[m['tool_call_id']]} returned: {m.get('content', '')}")
                continue
            if pending:
                out.append({"role": "user", "content": "Tool results:\n" + "\n".join(pending)})
                pending = []
            out.append(m)
        if pending:
            out.append({"role": "user", "content": "Tool results:\n" + "\n".join(pending)})
        return out, tools
    cleaned = []
    for m in messages:
        if m.get("tool_calls"):
            m = {**m, "tool_calls": [{k: v for k, v in c.items() if k != "extra_content"} for c in m["tool_calls"]]}
        cleaned.append(m)
    if tools:
        tools = copy.deepcopy(tools)
        for t in tools:
            params = t["function"].get("parameters") or {}
            required = set(params.get("required") or [])
            for name, spec in (params.get("properties") or {}).items():
                if name not in required and isinstance(spec.get("type"), str):
                    spec["type"] = [spec["type"], "null"]
    return cleaned, tools


class GatewayError(Exception):
    def __init__(self, message: str, retryable: bool = True, status: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status


def key_name(provider: str) -> str:
    return f"ai/{provider}"


class Gateway:
    def __init__(self, rt: Any):
        self.rt = rt
        self._cooldown: dict[str, float] = {}
        self._overloaded: dict[tuple[str, str], float] = {}     # (provider, model) -> busy until
        self._last_error: dict[str, str] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ status
    def status(self) -> list[dict]:
        cfg = self.rt.settings.get("ai.providers", {})
        out = []
        for pid in self.rt.settings.get("ai.order", []):
            p = cfg.get(pid)
            if not p:
                continue
            cd = self._cooldown.get(pid, 0)
            out.append({"id": pid, "base_url": p["base_url"], "fast": p.get("fast"), "strong": p.get("strong"),
                        "has_key": secrets.has_secret(key_name(pid)),
                        "cooling_down_s": max(0, int(cd - time.time())),
                        "last_error": self._last_error.get(pid)})
        return out

    def configured(self) -> bool:
        return any(p["has_key"] for p in self.status())

    def usage_summary(self) -> dict:
        since = time.time() - 86400
        rows = self.rt.db.all("SELECT provider, COUNT(*) calls, SUM(prompt_tokens) pt, SUM(completion_tokens) ct, "
                              "SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END) errors, AVG(ms) avg_ms "
                              "FROM usage WHERE ts>? GROUP BY provider", (since,))
        return {"last_24h": rows}

    # ------------------------------------------------------------------ chat
    def chat(self, messages: list[dict], tools: list[dict] | None = None, tier: str = "fast",
             on_delta: Callable[[str], None] | None = None, cancel: threading.Event | None = None,
             max_tokens: int = 4096, temperature: float = 0.2) -> dict:
        """Returns {content, tool_calls:[{id,name,arguments}], provider, model, usage}.
        Free tiers rate-limit by the minute: if every provider is merely cooling down for a short
        time, wait it out once (cancellable) instead of failing a task that is half done."""
        try:
            return self._chat_once(messages, tools, tier, on_delta, cancel, max_tokens, temperature)
        except GatewayError as e:
            waits = [c - time.time() for p, c in self._cooldown.items() if secrets.has_secret(key_name(p))]
            wait = min([w for w in waits if w > 0], default=0)
            if not (0 < wait <= 40) or "cancelled" in str(e):
                raise
            self.rt.bus.publish("notification", {"title": "Rate limited", "message": f"Waiting {int(wait) + 1}s for the free tier"})
            if (cancel or threading.Event()).wait(wait + 0.5):
                raise GatewayError("cancelled", retryable=False) from None
            self._cooldown.clear()
            return self._chat_once(messages, tools, tier, on_delta, cancel, max_tokens, temperature)

    def _chat_once(self, messages: list[dict], tools: list[dict] | None, tier: str,
                   on_delta: Callable[[str], None] | None, cancel: threading.Event | None,
                   max_tokens: int, temperature: float) -> dict:
        self.rt.power.require_active()
        if not self.rt.settings.get("ai.enabled", True):
            raise GatewayError("AI is disabled in Settings.", retryable=False)
        cfg = self.rt.settings.get("ai.providers", {})
        order = [p for p in self.rt.settings.get("ai.order", []) if p in cfg]
        errors: list[str] = []
        tried = 0
        for pid in order:
            key = secrets.get_secret(key_name(pid))
            if not key:
                continue
            if self._cooldown.get(pid, 0) > time.time():
                errors.append(f"{pid}: cooling down after a rate limit")
                continue
            model = cfg[pid].get(tier) or cfg[pid].get("fast")
            if self._overloaded.get((pid, model), 0) > time.time() and cfg[pid].get("fast"):
                model = cfg[pid]["fast"]          # its strong model said "too busy" recently: don't wait on it again
            tried += 1
            for attempt in (1, 2):
                started = time.time()
                try:
                    res = self._call(cfg[pid]["base_url"], key, model, messages, tools, on_delta, cancel,
                                     max_tokens, temperature)
                    res.update(provider=pid, model=model)
                    self._record(pid, model, res.get("usage", {}), started, True, None)
                    self._last_error.pop(pid, None)
                    return res
                except GatewayError as e:
                    self._record(pid, model, {}, started, False, str(e))
                    self._last_error[pid] = str(e)
                    errors.append(f"{pid}: {e}")
                    if cancel is not None and cancel.is_set():
                        raise GatewayError("cancelled", retryable=False)
                    if e.status == 429:
                        # Free tiers meter each model separately: before giving up on the provider,
                        # try its lighter model once.
                        alt = cfg[pid].get("fast")
                        if tier == "strong" and alt and alt != model and attempt == 1:
                            model = alt
                            errors.append(f"{pid}: strong model rate-limited, trying {alt}")
                            continue
                        self._cooldown[pid] = time.time() + getattr(e, "retry_after", 30.0)
                        break
                    if e.status in (400, 404) and _RETIRED.search(str(e)) and attempt == 1:
                        # Providers retire models. Ask what exists now, pick the closest, remember it.
                        healed = self._heal(pid, tier, model, str(e))
                        if healed:
                            model = healed
                            errors.append(f"{pid}: switched {tier} model to {healed}")
                            continue
                        break
                    if e.status in (401, 403):
                        self._cooldown[pid] = time.time() + 600  # bad key: stop hammering it
                        break
                    if e.status in (503, 529) or (e.status and _OVERLOADED.search(str(e))):
                        # "High demand": retrying the same model just burns seconds. Remember it for a
                        # while, try this provider's lighter model once, otherwise move on.
                        self._overloaded[(pid, model)] = time.time() + 120
                        alt = cfg[pid].get("fast")
                        if alt and alt != model and attempt == 1 and self._overloaded.get((pid, alt), 0) <= time.time():
                            model = alt
                            continue
                        break
                    if e.status is not None and 500 <= e.status < 600 and attempt == 1:
                        if (cancel or threading.Event()).wait(1.0):
                            raise GatewayError("cancelled", retryable=False)
                        continue  # one retry on a server error, then fall through to the next provider
                    break
        if tried == 0 and not errors:
            raise GatewayError("No AI provider has an API key yet. Add one in Settings → AI providers "
                               "(Groq, Gemini and OpenRouter have free tiers).", retryable=False)
        raise GatewayError("All AI providers failed — " + "; ".join(errors[-4:]))

    _SKIP = ("whisper", "tts", "guard", "embed", "orpheus", "speech", "audio", "image", "rerank", "moderation",
             "preview", "transcribe", "research", "live", "customtools", "robotics", "computer-use")
    _PREFER = {
        "strong": ("gpt-oss-120b", "llama-3.3-70b", "70b", "120b", "kimi", "qwen", "flash", "pro", "large"),
        "fast": ("gpt-oss-20b", "8b-instant", "8b", "20b", "flash-lite", "mini", "small", "qwen", "flash"),
    }

    @classmethod
    def pick_model(cls, models: list[str], tier: str, hint: str = "") -> str | None:
        """Choose a replacement model. `hint` is the provider's error text: if it names the model
        to move to ("please use models/x"), and that model exists, take the provider's advice."""
        usable = [m for m in models if not any(s in m.lower() for s in cls._SKIP)]
        for name in re.findall(r"use (?:the )?[`'\"]?(?:models/)?([A-Za-z0-9][\w.\-:/]+)", hint):
            name = name.rstrip(".")
            for m in usable:
                if m == name or m.endswith("/" + name):
                    return m

        def version(m: str) -> list[float]:
            return [float(x) for x in re.findall(r"\d+(?:\.\d+)?", m)]

        for want in cls._PREFER.get(tier, ()):
            hits = [m for m in usable if want in m.lower() and not (tier == "strong" and want == "flash" and "lite" in m.lower())]
            if hits:
                return max(hits, key=version) if ("flash" in want or want == "pro") else hits[0]   # newest of a family
        return usable[0] if usable else None

    def _heal(self, provider: str, tier: str, failed: str, hint: str = "") -> str | None:
        try:
            models = self.list_models(provider)
            if provider == "openrouter":
                models = [m for m in models if m.endswith(":free")]   # never drift onto a paid model
            choice = self.pick_model(models, tier, hint)
        except (GatewayError, OSError, ValueError):
            return None
        if not choice or choice == failed:
            return None
        self.rt.settings.set(f"ai.providers.{provider}.{tier}", choice)
        log.warning("%s model '%s' is unavailable; now using '%s' for %s", provider, failed, choice, tier)
        return choice

    def _record(self, provider: str, model: str, usage: dict, started: float, ok: bool, error: str | None) -> None:
        try:
            self.rt.db.run("INSERT INTO usage(ts,provider,model,prompt_tokens,completion_tokens,ms,ok,error) "
                           "VALUES(?,?,?,?,?,?,?,?)",
                           (time.time(), provider, model, usage.get("prompt_tokens"), usage.get("completion_tokens"),
                            int((time.time() - started) * 1000), int(ok), error[:300] if error else None))
        except Exception:  # usage accounting must never break a request
            log.exception("usage record failed")

    def _open(self, url: str, key: str, body: dict | None, timeout: float) -> Any:
        self.rt.power.require_active()
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method="POST" if data else "GET", headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json",
            "Accept": "text/event-stream" if body and body.get("stream") else "application/json", "User-Agent": UA})
        try:
            return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 — https URL from settings
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                payload = json.loads(e.read().decode("utf-8", "replace"))
                err = payload.get("error", payload) if isinstance(payload, dict) else payload
                if isinstance(err, list) and err:
                    err = err[0].get("error", err[0])
                detail = err.get("message", "") if isinstance(err, dict) else str(err)
            except Exception:  # noqa: BLE001 — body is optional detail
                pass
            if e.code == 429:
                try:
                    wait = float(e.headers.get("retry-after", "30"))
                except ValueError:
                    wait = 30.0
                err429 = GatewayError(f"rate limited ({detail[:120] or 'try later'})", status=429)
                err429.retry_after = min(max(wait, 5.0), 900.0)  # type: ignore[attr-defined]
                raise err429 from None
            if e.code in (401, 403):
                raise GatewayError(f"key rejected ({e.code}): {detail[:160]}", retryable=False, status=e.code) from None
            raise GatewayError(f"HTTP {e.code}: {detail[:200]}", status=e.code) from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise GatewayError(f"network error: {reason}") from None

    def _call(self, base: str, key: str, model: str, messages: list[dict], tools: list[dict] | None,
              on_delta: Callable[[str], None] | None, cancel: threading.Event | None,
              max_tokens: int, temperature: float) -> dict:
        messages, tools = adapt_for_provider(base, messages, tools)
        body: dict[str, Any] = {"model": model, "messages": messages, "stream": True,
                                "max_tokens": max_tokens, "temperature": temperature}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        timeout = float(self.rt.settings.get("ai.request_timeout_s", 45))
        resp = self._open(base.rstrip("/") + "/chat/completions", key, body, timeout)
        content: list[str] = []
        calls: dict[int, dict] = {}
        usage: dict = {}
        try:
            for raw in resp:
                if cancel is not None and cancel.is_set():
                    raise GatewayError("cancelled", retryable=False)
                if not self.rt.power.active:
                    raise GatewayError("JARVIS was switched off", retryable=False)
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if chunk.get("error"):
                    err = chunk["error"]
                    raise GatewayError(f"provider error: {err.get('message', err) if isinstance(err, dict) else err}"[:300])
                usage = chunk.get("usage") or (chunk.get("x_groq") or {}).get("usage") or usage
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    text = delta.get("content")
                    if text:
                        content.append(text)
                        if on_delta:
                            on_delta(text)
                    for tc in delta.get("tool_calls") or []:
                        slot = calls.setdefault(tc.get("index", len(calls)), {"id": "", "name": "", "arguments": ""})
                        slot["id"] = tc.get("id") or slot["id"]
                        if tc.get("extra_content"):          # e.g. Gemini's thought signature: must be echoed back
                            slot["extra_content"] = tc["extra_content"]
                        fn = tc.get("function") or {}
                        slot["name"] = fn.get("name") or slot["name"]
                        slot["arguments"] += fn.get("arguments") or ""
        except (socket.timeout, TimeoutError, ConnectionError, OSError) as e:
            raise GatewayError(f"stream interrupted: {e}") from None
        finally:
            resp.close()
        tool_calls = []
        for i in sorted(calls):
            c = calls[i]
            if c["name"]:
                tool_calls.append({"id": c["id"] or f"call_{i}", "name": c["name"], "arguments": c["arguments"] or "{}",
                                   **({"extra_content": c["extra_content"]} if c.get("extra_content") else {})})
        text = "".join(content)
        if not text and not tool_calls:
            raise GatewayError("the model returned an empty response")
        if not usage:
            usage = {"prompt_tokens": sum(len(str(m.get("content") or "")) for m in messages) // 4,
                     "completion_tokens": len(text) // 4, "estimated": True}
        return {"content": text, "tool_calls": tool_calls, "usage": usage}

    # ------------------------------------------------------------------ discovery / test
    def list_models(self, provider: str) -> list[str]:
        cfg = self.rt.settings.get("ai.providers", {}).get(provider)
        key = secrets.get_secret(key_name(provider))
        if not cfg or not key:
            raise GatewayError("provider has no API key", retryable=False)
        with self._open(cfg["base_url"].rstrip("/") + "/models", key, None, 20) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        items = data.get("data") or data.get("models") or []
        return sorted(str(m.get("id") or m.get("name")) for m in items if isinstance(m, dict))

    def test(self, provider: str) -> dict:
        cfg = self.rt.settings.get("ai.providers", {}).get(provider)
        key = secrets.get_secret(key_name(provider))
        if not cfg or not key:
            return {"ok": False, "error": "no API key saved"}
        started = time.time()
        try:
            r = self._call(cfg["base_url"], key, cfg.get("fast"), [{"role": "user", "content": "Reply with the single word: ready"}],
                           None, None, None, 400, 0)
            return {"ok": True, "model": cfg.get("fast"), "ms": int((time.time() - started) * 1000), "reply": r["content"][:60]}
        except GatewayError as e:
            return {"ok": False, "error": str(e)}
