"""Provider-neutral LLM layer: Anthropic (Claude) or Google Gemini.

Choose with LLM_PROVIDER=anthropic|gemini; by default the provider whose key is configured is used
(ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN, or GEMINI_API_KEY / GOOGLE_API_KEY). LLM_MODEL overrides the model;
for Gemini, when LLM_MODEL is unset the model is picked at runtime from `client.models.list()`.

Each provider exposes the same operations:
    complete(system, user, max_tokens)              -> Reply   (one shot)
    conversation(system, tools, history)            -> Conversation, with
        .send_user(text) / .send_tool_results(results) / .resume()  -> Reply
The conversation keeps the provider's NATIVE history so Claude thinking blocks and Gemini thought
signatures are passed back unchanged (both APIs require that during tool use).
Reply = text, tool_calls [{id, name, args}], stop (end | tool_use | refusal | max_tokens | pause), usage
with provider-neutral keys: input_tokens, output_tokens, cached_tokens, reasoning_tokens.

Free-tier friendliness: a process-wide requests-per-minute limiter (LLM_RPM; Gemini default 10) and
exponential back-off with retry on 429 / 5xx, honouring a server-provided retry delay when present.
"""
from __future__ import annotations

import json
import os
import random
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field

FALLBACK_BETA = "server-side-fallback-2026-07-01"
ANTHROPIC_DEFAULT_MODEL = "claude-opus-5-5"


class LLMUnavailable(RuntimeError):
    pass


class QuotaExhausted(RuntimeError):
    """Daily request quota used up: retrying wastes time and quota, so callers should stop and resume later."""


def _is_daily_quota(e: Exception) -> bool:
    t = str(e)
    return ("PerDay" in t or "per day" in t.lower() or "RequestsPerDay" in t) and (
        "429" in t or "RESOURCE_EXHAUSTED" in t or getattr(e, "code", None) == 429)


def empty_usage() -> dict:
    return {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0, "reasoning_tokens": 0}


def add_usage(acc: dict, u: dict) -> dict:
    for k, v in u.items():
        acc[k] = acc.get(k, 0) + (v or 0)
    return acc


@dataclass
class Reply:
    text: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    stop: str = "end"
    usage: dict = field(default_factory=empty_usage)


# ----------------------------------------------------------------------------- provider choice
def provider_name() -> str:
    p = os.environ.get("LLM_PROVIDER", "").strip().lower()
    if p in ("anthropic", "gemini"):
        return p
    has_gemini = bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
    has_claude = bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"))
    return "gemini" if has_gemini and not has_claude else "anthropic"


def llm_available() -> bool:
    """Best-effort check without a network call."""
    if provider_name() == "gemini":
        return bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
    from pathlib import Path
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN") or os.environ.get("ANTHROPIC_PROFILE"):
        return True
    cfg = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "anthropic"
    return cfg.exists() and any(cfg.iterdir())


def get_llm(model: str | None = None, client=None, provider: str | None = None):
    """The configured provider. `client` injects an SDK client (tests)."""
    if (provider or provider_name()) == "gemini":
        return GeminiLLM(model=model, client=client)
    return AnthropicLLM(model=model, client=client)


# ----------------------------------------------------------------------------- rate limiting / retry
class RateLimiter:
    """Sliding-window requests-per-minute limiter shared by all threads of the process."""

    def __init__(self, rpm: float):
        self.rpm, self.lock, self.times = rpm, threading.Lock(), deque()

    def wait(self) -> None:
        if not self.rpm or self.rpm <= 0:
            return
        while True:
            with self.lock:
                now = time.monotonic()
                while self.times and now - self.times[0] >= 60:
                    self.times.popleft()
                if len(self.times) < self.rpm:
                    self.times.append(now)
                    return
                sleep = 60 - (now - self.times[0]) + 0.05
            time.sleep(sleep)


_LIMITERS: dict[str, RateLimiter] = {}
_LIMITER_LOCK = threading.Lock()


def limiter(provider: str) -> RateLimiter:
    with _LIMITER_LOCK:
        if provider not in _LIMITERS:
            default = {"gemini": "10", "anthropic": "0"}[provider]
            _LIMITERS[provider] = RateLimiter(float(os.environ.get("LLM_RPM", default)))
        return _LIMITERS[provider]


def _retry_delay(err: Exception) -> float | None:
    m = re.search(r"retry(?:Delay|[-_ ]after)?['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s?", str(err), re.I)
    return float(m.group(1)) if m else None


def with_retry(fn, is_retryable, max_retries: int | None = None, log=print):
    max_retries = int(os.environ.get("LLM_MAX_RETRIES", "8")) if max_retries is None else max_retries
    for attempt in range(max_retries + 1):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 - classified below
            if _is_daily_quota(e):
                raise QuotaExhausted(f"daily quota exhausted: {str(e)[:300]}") from e
            if attempt >= max_retries or not is_retryable(e):
                raise
            delay = min(300.0, _retry_delay(e) or (2 ** attempt + random.random()))
            if log:
                log(f"[llm] {type(e).__name__}: retry {attempt + 1}/{max_retries} in {delay:.1f}s")
            time.sleep(delay)


# ----------------------------------------------------------------------------- Anthropic
class AnthropicLLM:
    provider = "anthropic"

    def __init__(self, model: str | None = None, client=None):
        self.model = model or os.environ.get("LLM_MODEL") or os.environ.get("DATASCOPE_MODEL") or ANTHROPIC_DEFAULT_MODEL
        if client is None:
            try:
                import anthropic
                client = anthropic.Anthropic()   # API key, auth token or `ant auth login` profile
            except Exception as e:  # noqa: BLE001
                raise LLMUnavailable(f"Claude API credentials not configured: {e}") from e
        self.client = client

    def _create(self, **kw):
        kwargs = dict(model=self.model, betas=[FALLBACK_BETA], fallbacks="default",
                      output_config={"effort": os.environ.get("DATASCOPE_EFFORT", "medium")}, **kw)

        def call():
            limiter(self.provider).wait()
            try:
                return self.client.beta.messages.create(**kwargs)
            except TypeError as e:   # the SDK raises TypeError when no credentials can be resolved
                if "authentication" in str(e).lower():
                    raise LLMUnavailable("Claude API credentials not configured: set ANTHROPIC_API_KEY in .env "
                                         "(or run `ant auth login`)") from e
                raise

        def retryable(e):
            try:
                import anthropic
                return isinstance(e, (anthropic.RateLimitError, anthropic.InternalServerError,
                                      anthropic.APIConnectionError))
            except ImportError:
                return False
        return with_retry(call, retryable)

    @staticmethod
    def _reply(resp) -> Reply:
        u = resp.usage
        usage = {"input_tokens": getattr(u, "input_tokens", 0) or 0, "output_tokens": getattr(u, "output_tokens", 0) or 0,
                 "cached_tokens": getattr(u, "cache_read_input_tokens", 0) or 0, "reasoning_tokens": 0}
        text = "".join(b.text for b in resp.content if getattr(b, "type", None) == "text")
        calls = [{"id": b.id, "name": b.name, "args": b.input if isinstance(b.input, dict) else json.loads(b.input)}
                 for b in resp.content if getattr(b, "type", None) == "tool_use"]
        stop = {"refusal": "refusal", "max_tokens": "max_tokens", "pause_turn": "pause"}.get(resp.stop_reason, "end")
        if stop == "end" and calls:
            stop = "tool_use"
        return Reply(text, calls, stop, usage)

    def complete(self, system: str, user: str, max_tokens: int = 8000) -> Reply:
        resp = self._create(max_tokens=max_tokens,
                            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                            messages=[{"role": "user", "content": user}])
        return self._reply(resp)

    def conversation(self, system: str, tools: list[dict], history: list[dict] | None = None):
        return _AnthropicConversation(self, system, tools, history or [])


class _AnthropicConversation:
    def __init__(self, llm: AnthropicLLM, system, tools, history):
        self.llm = llm
        self.system = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        self.tools = [{"name": t["name"], "description": t["description"], "strict": True,
                       "input_schema": t["parameters"]} for t in tools]
        self.messages = list(history)

    def _send(self) -> Reply:
        resp = self.llm._create(max_tokens=16000, system=self.system, messages=self.messages, tools=self.tools)
        self.messages.append({"role": "assistant", "content": resp.content})   # unchanged: keeps thinking blocks
        return self.llm._reply(resp)

    def send_user(self, text: str) -> Reply:
        self.messages.append({"role": "user", "content": text})
        return self._send()

    def send_tool_results(self, results: list[dict]) -> Reply:
        self.messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": r["id"], "content": r["content"],
             **({"is_error": True} if r.get("is_error") else {})} for r in results]})
        return self._send()

    def resume(self) -> Reply:     # after stop == "pause"
        return self._send()


# ----------------------------------------------------------------------------- Gemini
_GEMINI_REFUSAL = {"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "RECITATION", "IMAGE_SAFETY"}


def _version_key(name: str) -> float:
    nums = re.findall(r"\d+(?:\.\d+)?", name)
    return float(nums[0]) if nums else 0.0


def gemini_models(client) -> list[str]:
    """Model ids (without 'models/') that support generateContent, newest first."""
    out = []
    for m in client.models.list():
        actions = getattr(m, "supported_actions", None) or []
        if actions and "generateContent" not in actions:
            continue
        name = m.name.split("/")[-1]
        if name.startswith("gemini"):
            out.append(name)
    return sorted(set(out), key=lambda n: (-_version_key(n), n))


def pick_gemini_model(names: list[str], lite: bool = False) -> str | None:
    """Newest Flash (or Flash-Lite) text model; stable ids preferred over previews at the same version."""
    skip = ("image", "tts", "audio", "live", "embedding", "thinking-exp", "computer")
    cands = [n for n in names if "flash" in n and (("lite" in n) == lite) and not any(x in n for x in skip)]
    if not cands:
        return None
    return sorted(cands, key=lambda n: (-_version_key(n), "preview" in n or "exp" in n, len(n)))[0]


class GeminiLLM:
    provider = "gemini"

    def __init__(self, model: str | None = None, client=None):
        if client is None:
            key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
            if not key:
                raise LLMUnavailable("Gemini API key not configured: set GEMINI_API_KEY in .env")
            try:
                from google import genai
            except ImportError as e:
                raise LLMUnavailable("pip install google-genai") from e
            from google.genai import types
            # without an HTTP timeout an overloaded model can hold the connection open indefinitely
            timeout_ms = int(float(os.environ.get("LLM_TIMEOUT_S", "90")) * 1000)
            # v1beta: function calling and system instructions are not enabled on v1 for every model
            client = genai.Client(api_key=key, http_options=types.HttpOptions(timeout=timeout_ms, api_version="v1beta"))
        self.client = client
        self.fallbacks: list[str] = []
        self.auto = not (model or os.environ.get("LLM_MODEL"))
        self.model = model or os.environ.get("LLM_MODEL") or self._default_model()

    def _default_model(self) -> str:
        names = gemini_models(self.client)
        m = pick_gemini_model(names)
        if not m:
            raise LLMUnavailable("no Gemini Flash model is available to this key; set LLM_MODEL")
        # remaining Flash models, newest first, used only when the auto-picked one stays overloaded (503)
        for lite in (False, True):            # all Flash first, then Flash-Lite
            rest = list(names)
            while (nxt := pick_gemini_model(rest, lite=lite)) is not None:
                rest.remove(nxt)
                if nxt != m:
                    self.fallbacks.append(nxt)
        return m

    def _generate(self, contents, config):
        def call():
            limiter(self.provider).wait()
            return self.client.models.generate_content(model=self.model, contents=contents, config=config)

        def is_timeout(e):
            return "timeout" in type(e).__name__.lower() or "timed out" in str(e).lower()

        def retryable(e):
            code = getattr(e, "code", None) or getattr(e, "status_code", None)
            return (code in (429, 500, 502, 503, 504) or "RESOURCE_EXHAUSTED" in str(e) or "UNAVAILABLE" in str(e)
                    or is_timeout(e))

        while True:
            try:
                # an auto-picked model gets few retries on overload, then the next model is tried
                return with_retry(call, retryable, max_retries=2 if self.auto and self.fallbacks else None)
            except Exception as e:  # noqa: BLE001
                overloaded = (getattr(e, "code", None) in (503, 504) or "UNAVAILABLE" in str(e)
                              or "DEADLINE_EXCEEDED" in str(e) or is_timeout(e))
                if not (self.auto and self.fallbacks and overloaded):
                    raise
                print(f"[llm] {self.model} overloaded or timing out; falling back to {self.fallbacks[0]}")
                self.model = self.fallbacks.pop(0)

    @staticmethod
    def _reply(resp) -> Reply:
        um = getattr(resp, "usage_metadata", None)
        usage = {"input_tokens": getattr(um, "prompt_token_count", 0) or 0,
                 "output_tokens": getattr(um, "candidates_token_count", 0) or 0,
                 "cached_tokens": getattr(um, "cached_content_token_count", 0) or 0,
                 "reasoning_tokens": getattr(um, "thoughts_token_count", 0) or 0}
        cands = getattr(resp, "candidates", None) or []
        fb = getattr(resp, "prompt_feedback", None)
        if not cands:
            return Reply("", [], "refusal" if fb is not None and getattr(fb, "block_reason", None) else "end", usage)
        cand = cands[0]
        parts = list(cand.content.parts or []) if cand.content else []
        text = "".join(p.text for p in parts if getattr(p, "text", None) and not getattr(p, "thought", False))
        calls = []
        for i, p in enumerate(parts):
            fc = getattr(p, "function_call", None)
            if fc:
                calls.append({"id": fc.id or f"synthetic_{i}", "name": fc.name, "args": dict(fc.args or {})})
        reason = getattr(cand.finish_reason, "name", str(cand.finish_reason or "STOP"))
        stop = ("refusal" if reason in _GEMINI_REFUSAL else "max_tokens" if reason == "MAX_TOKENS"
                else "tool_use" if calls else "end")
        return Reply(text, calls, stop, usage)

    def _config(self, system: str, tools=None, max_tokens: int = 8000):
        from google.genai import types
        kw = dict(system_instruction=system, max_output_tokens=max_tokens)
        if tools:
            kw["tools"] = [types.Tool(function_declarations=[
                types.FunctionDeclaration(name=t["name"], description=t["description"],
                                          parameters_json_schema=t["parameters"]) for t in tools])]
            kw["automatic_function_calling"] = types.AutomaticFunctionCallingConfig(disable=True)
        return types.GenerateContentConfig(**kw)

    def complete(self, system: str, user: str, max_tokens: int = 8000) -> Reply:
        from google.genai import types
        contents = [types.Content(role="user", parts=[types.Part.from_text(text=user)])]
        return self._reply(self._generate(contents, self._config(system, None, max_tokens)))

    def conversation(self, system: str, tools: list[dict], history: list[dict] | None = None):
        return _GeminiConversation(self, system, tools, history or [])


class _GeminiConversation:
    def __init__(self, llm: GeminiLLM, system, tools, history):
        from google.genai import types
        self.llm, self.types = llm, types
        self.config = llm._config(system, tools, 16000)
        self.contents = [types.Content(role="model" if h["role"] == "assistant" else "user",
                                       parts=[types.Part.from_text(text=str(h["content"]))]) for h in history]

    def _send(self) -> Reply:
        resp = self.llm._generate(self.contents, self.config)
        cands = getattr(resp, "candidates", None) or []
        if cands and cands[0].content:
            self.contents.append(cands[0].content)       # unchanged: keeps thought signatures
        return self.llm._reply(resp)

    def send_user(self, text: str) -> Reply:
        self.contents.append(self.types.Content(role="user", parts=[self.types.Part.from_text(text=text)]))
        return self._send()

    def send_tool_results(self, results: list[dict]) -> Reply:
        t = self.types
        parts = [t.Part(function_response=t.FunctionResponse(
            id=None if str(r["id"]).startswith("synthetic_") else r["id"], name=r["name"],
            response={"error": r["content"]} if r.get("is_error") else {"result": r["content"]})) for r in results]
        self.contents.append(t.Content(role="user", parts=parts))
        return self._send()

    def resume(self) -> Reply:
        return self._send()
