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
                      r"not supported|is not a valid|unknown model|invalid model|is not available|unavailable for free)|"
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
    import hashlib
    strict_ids = "mistral.ai" in base            # Mistral only accepts 9-character alphanumeric call ids
    fix = (lambda i: hashlib.md5(str(i).encode()).hexdigest()[:9]) if strict_ids else (lambda i: i)
    cleaned = []
    for m in messages:
        if m.get("tool_calls"):
            m = {**m, "tool_calls": [{**{k: v for k, v in c.items() if k != "extra_content"}, "id": fix(c["id"])}
                                     for c in m["tool_calls"]]}
        elif m.get("role") == "tool" and strict_ids:
            m = {**m, "tool_call_id": fix(m.get("tool_call_id"))}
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
        from .ledger import Ledger
        self.ledger = Ledger()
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
            cd = max([self._cooldown.get(pid, 0)] + [time.time() + self.ledger.wait(pid, m, 1)
                                                      for m in {p.get("fast"), p.get("strong")} if m])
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
             max_tokens: int = 1500, temperature: float = 0.2, optional: bool = False,
             wait_budget: float = 45.0) -> dict:
        """Returns {content, tool_calls:[{id,name,arguments}], provider, model, usage}.
        Picks a model with free capacity. If everything is briefly busy, waits (cancellable) up to
        `wait_budget` seconds. `optional` work (background learning) never waits and never uses a
        model that is close to its limit."""
        for _ in range(3):
            try:
                return self._chat_once(messages, tools, tier, on_delta, cancel, max_tokens, temperature, optional)
            except GatewayError as e:
                wait = getattr(e, "wait_s", None)
                if optional or wait is None or wait > wait_budget or "cancelled" in str(e):
                    raise
                self.rt.bus.publish("notification", {"title": "Free AI tier busy", "message": f"Waiting {int(wait) + 1}s"})
                if (cancel or threading.Event()).wait(wait + 0.5):
                    raise GatewayError("cancelled", retryable=False) from None
        return self._chat_once(messages, tools, tier, on_delta, cancel, max_tokens, temperature, optional)

    @staticmethod
    def estimate(messages: list[dict], tools: list[dict] | None) -> int:
        """Rough token count (about 3.5 characters per token for this mix of JSON and English)."""
        return int(len(json.dumps(messages, default=str)) / 3.5 + (len(json.dumps(tools)) / 3.5 if tools else 0)) + 20

    def _chat_once(self, messages: list[dict], tools: list[dict] | None, tier: str,
                   on_delta: Callable[[str], None] | None, cancel: threading.Event | None,
                   max_tokens: int, temperature: float, optional: bool = False) -> dict:
        self.rt.power.require_active()
        if not self.rt.settings.get("ai.enabled", True):
            raise GatewayError("AI is disabled in Settings.", retryable=False)
        cfg = self.rt.settings.get("ai.providers", {})
        order = [p for p in self.rt.settings.get("ai.order", []) if p in cfg]
        est = self.estimate(messages, tools)
        errors: list[str] = []
        candidates: list[tuple[str, str]] = []
        tried = 0
        too_large = 0
        for pid in order:
            key = secrets.get_secret(key_name(pid))
            if not key:
                continue
            if self._cooldown.get(pid, 0) > time.time():
                errors.append(f"{pid}: key rejected recently")
                continue
            models: list[str] = []
            for m in ([cfg[pid].get(tier)] + ([cfg[pid].get("fast")] if tier == "strong" else [])):
                if m and m not in models:
                    models.append(m)
            healed_once = False
            idx = 0
            while idx < len(models):
                model = models[idx]
                candidates.append((pid, model))
                budget = self.ledger.fit(pid, model, est, max_tokens)
                if budget is None:
                    too_large += 1
                    errors.append(f"{pid}/{model}: request too large for its free limit")
                    idx += 1
                    continue
                wait = self.ledger.wait(pid, model, est + min(budget, 600))
                if wait > 0 or (optional and self.ledger.fit(pid, model, est * 2, max_tokens) is None):
                    errors.append(f"{pid}/{model}: busy for {int(wait)}s" if wait else f"{pid}/{model}: kept free")
                    idx += 1
                    continue
                tried += 1
                retried = False
                while True:
                    started = time.time()
                    try:
                        res = self._call(cfg[pid]["base_url"], key, model, messages, tools, on_delta, cancel,
                                         budget, temperature)
                        self.ledger.headers(pid, model, res.pop("_headers", None))
                        u = res.get("usage") or {}
                        self.ledger.used(pid, model, (u.get("prompt_tokens") or est) + (u.get("completion_tokens") or 0))
                        res.update(provider=pid, model=model)
                        self._record(pid, model, u, started, True, None)
                        self._last_error.pop(pid, None)
                        return res
                    except GatewayError as e:
                        self._record(pid, model, {}, started, False, str(e))
                        self._last_error[pid] = str(e)
                        errors.append(f"{pid}: {e}")
                        self.ledger.headers(pid, model, getattr(e, "headers", None))
                        self.ledger.error(pid, model, e.status, str(e), getattr(e, "retry_after", None))
                        if cancel is not None and cancel.is_set():
                            raise GatewayError("cancelled", retryable=False) from None
                        if e.status in (429, 413, 503, 529) or (e.status and _OVERLOADED.search(str(e))):
                            idx += 1                      # this model is out of room: try the next
                            break
                        if e.status in (400, 404, 410) and (_RETIRED.search(str(e)) or e.status == 410) and not healed_once:
                            healed_once = True
                            healed = self._heal(pid, tier if idx == 0 else "fast", model, str(e))
                            if healed:
                                model = models[idx] = healed
                                errors.append(f"{pid}: switched to {healed}")
                                continue
                        if e.status in (401, 403):
                            self._cooldown[pid] = time.time() + 600
                        elif (e.status is None or 500 <= e.status < 600) and not retried and "empty response" not in str(e):
                            retried = True
                            if (cancel or threading.Event()).wait(1.0):
                                raise GatewayError("cancelled", retryable=False) from None
                            continue
                        idx = len(models)                 # anything else: move on to the next provider
                        break
        if tried == 0 and not errors:
            raise GatewayError("No AI provider has an API key yet. Add one in Settings → AI providers "
                               "(Groq, Gemini, OpenRouter, Mistral, NVIDIA and SambaNova have free tiers).", retryable=False)
        waits = [self.ledger.wait(p, m, est) for p, m in candidates if self.ledger.fit(p, m, est, max_tokens) is not None]
        err = GatewayError("All AI providers failed — " + "; ".join(errors[-4:]))
        if waits and all(w > 0 for w in waits):
            err.wait_s = min(waits)                       # type: ignore[attr-defined]
            err.args = (f"All free AI capacity is busy; the next model frees up in about {int(min(waits)) + 1}s — "
                        + "; ".join(errors[-4:]),)
        err.too_large = bool(candidates) and too_large == len(candidates)   # type: ignore[attr-defined]
        raise err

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
                err429 = GatewayError(f"rate limited ({detail[:240] or 'try later'})", status=429)
                err429.retry_after = min(max(wait, 5.0), 6 * 3600.0)  # type: ignore[attr-defined]
                err429.headers = e.headers  # type: ignore[attr-defined]
                raise err429 from None
            if e.code in (401, 403):
                raise GatewayError(f"key rejected ({e.code}): {detail[:160]}", retryable=False, status=e.code) from None
            other = GatewayError(f"HTTP {e.code}: {detail[:240]}", status=e.code)
            other.headers = e.headers  # type: ignore[attr-defined]
            raise other from None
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
        headers = getattr(resp, "headers", None)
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
        return {"content": text, "tool_calls": tool_calls, "usage": usage, "_headers": headers}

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
        probe = [{"type": "function", "function": {"name": "get_time", "description": "Current local time",
                                                    "parameters": {"type": "object", "properties": {}, "required": []}}}]
        out: dict = {"ok": False}
        for tier in ("fast", "strong"):
            model = cfg.get(tier)
            for attempt in (1, 2):
                try:
                    r = self._call(cfg["base_url"], key, model, [{"role": "user", "content": "What time is it? Use the tool."}],
                                   probe, None, None, 400, 0)
                    out[tier] = {"model": model, "tool_calling": bool(r["tool_calls"]), "ms": int((time.time() - started) * 1000)}
                    break
                except GatewayError as e:
                    healed = self._heal(provider, tier, model, str(e)) if attempt == 1 and (_RETIRED.search(str(e)) or 'HTTP 410' in str(e)) else None
                    if healed:
                        model = healed
                        continue
                    out[tier] = {"model": model, "error": str(e)[:200]}
                    break
        out["ok"] = any(v.get("tool_calling") for v in out.values() if isinstance(v, dict))
        out["model"] = cfg.get("fast")
        if not out["ok"]:
            out["error"] = next((v["error"] for v in out.values() if isinstance(v, dict) and v.get("error")),
                                "the model answered but did not call a tool, so JARVIS cannot use it")
        return out

    def health(self) -> dict:
        """Per provider and model: key, current capacity, and how the last day went."""
        cfg = self.rt.settings.get("ai.providers", {})
        since = time.time() - 86400
        stats = {(r["provider"], r["model"]): r for r in self.rt.db.all(
            "SELECT provider, model, COUNT(*) calls, SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END) failed, "
            "CAST(AVG(CASE WHEN ok=1 THEN prompt_tokens END) AS INT) avg_tokens FROM usage WHERE ts>? GROUP BY 1, 2", (since,))}
        out = []
        for pid in self.rt.settings.get("ai.order", []):
            p = cfg.get(pid)
            if not p:
                continue
            models = []
            for tier in ("strong", "fast"):
                m = p.get(tier)
                if m and m not in [x["model"] for x in models]:
                    st = stats.get((pid, m), {})
                    models.append({**self.ledger.view(pid, m), "tier": tier, "calls_24h": st.get("calls", 0),
                                   "failed_24h": st.get("failed", 0), "avg_tokens": st.get("avg_tokens")})
            out.append({"id": pid, "has_key": secrets.has_secret(key_name(pid)), "models": models,
                        "key_rejected": self._cooldown.get(pid, 0) > time.time()})
        week = self.rt.db.one("SELECT SUM(state='completed') ok, SUM(state='failed') failed FROM tasks "
                              "WHERE kind='ai' AND created_at>?", (time.time() - 7 * 86400,))
        return {"providers": out, "ai_requests_7d": week}
