"""OpenAI-compatible chat adapter (hosted providers with free tiers, e.g. Groq).

- Standard library only (urllib). One small module per provider fixes its address and key name
  (see llm_groq.py); the address is code, never a setting, so no setting can send the API key or
  repo content to another host.
- https only, certificate checks on (urllib default). Proxies from the environment are ignored and
  redirects are refused, so the Authorization header never reaches another host.
- The key is read only from the environment or a git-ignored .env, never shown by checks, and
  returned by connect() so the CLI redacts it everywhere.
- Replies are size-capped and checked: an error, a cut-off ("length") or filtered reply, or any
  finish other than stop / tool_calls raises LLMError; nothing from that reply runs.
- Free-tier rate limits: HTTP 429 (and 503) are retried a few times, waiting what the server asks
  (Retry-After), capped. HTTP 500/502/504 and network failures (timeout, reset, DNS) get the same
  capped retry; a TLS certificate failure, a redirect, or any other status is not retried.
- Tool arguments arrive as a JSON string; anything that is not a JSON object is passed on as is and
  the loop's validate_args refuses it. Missing call ids are made unique.
- A tool call's `extra_content` object (Gemini 3's thought signature) is kept in LLMReply.raw and
  sent back unchanged on the same call next turn; it is never read, executed, or logged.
- Optional pacing (KEEL_LLM_MIN_INTERVAL, seconds, 0-60, default off): at least that long between
  two requests, retries included, shared by every LLM the factory makes. For free tiers that send
  no rate-limit headers (Gemini); a bad value fails closed.
- Error bodies may be an object or a one-item list (Gemini); only the message is shown, shortened.
- An unreadable token count is None (never 0): the loop then treats the budget as spent.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Mapping

from agentkit.llm import KEY_SETTING, Backend, LLMConfigError, read_key
from agentkit.loop import LLMCallError, LLMReply, LLMUnavailable, ToolCall

REPLY_MAX_BYTES = 4 * 1024 * 1024
ERROR_MAX_BYTES = 64 * 1024
CHAT_TIMEOUT_S = 120.0
RETRY_STATUSES = (429, 503)            # rate limited / overloaded: honour Retry-After
SERVER_ERROR_STATUSES = (500, 502, 504)  # transient server faults: same capped retry
# Transport failures worth a retry. HTTPError never reaches here: http_post turns it into HTTPStatus.
NETWORK_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException)
MAX_RETRIES = 3
MAX_WAIT_S = 60.0
DEFAULT_WAIT_S = 5.0
USER_AGENT = "keel-agent/0.1"
INTERVAL_SETTING = "KEEL_LLM_MIN_INTERVAL"
MAX_INTERVAL_S = 60.0

Post = Callable[[str, dict, Mapping[str, str], float], Any]


class LLMError(LLMCallError):
    pass


class ProviderUnavailable(LLMError, LLMUnavailable):
    """The provider failed or refused (HTTP error status, network, TLS, redirect); not counted."""


class HTTPStatus(Exception):
    """A non-2xx answer: status code, parsed body (or {}), Retry-After header (or None)."""

    def __init__(self, code: int, body: Any, retry_after: str | None):
        super().__init__(f"HTTP {code}")
        self.code, self.body, self.retry_after = code, body, retry_after


def _short(value: Any, limit: int = 200) -> str:
    text = value if isinstance(value, str) else repr(value)
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    return text if len(text) <= limit else text[:limit] + "..."


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        raise ProviderUnavailable("the provider answered with a redirect; refused")


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def http_post(url: str, payload: dict, headers: Mapping[str, str], timeout: float) -> Any:
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": USER_AGENT,
                                              **headers})
    try:
        with _opener().open(request, timeout=timeout) as response:
            body = response.read(REPLY_MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        try:
            parsed = json.loads(e.read(ERROR_MAX_BYTES).decode("utf-8"))
        except (ValueError, OSError):
            parsed = {}
        raise HTTPStatus(e.code, parsed, e.headers.get("Retry-After") if e.headers else None) from None
    if len(body) > REPLY_MAX_BYTES:
        raise LLMError("reply from the provider is too large")
    return json.loads(body.decode("utf-8"))


def to_openai_tools(schemas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"type": "function", "function": {"name": s["name"], "description": s["description"],
                                              "parameters": s["parameters"]}} for s in schemas]


def to_openai_messages(system_prompt: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    pending: list[str] = []  # tool-call ids still waiting for their results, in order
    for m in messages:
        role = m.get("role")
        if role == "tool":
            if not pending or m.get("tool_call_id") != pending[0]:
                raise LLMError("tool result does not match the next pending tool call")
            pending.pop(0)
            out.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m.get("content", "")})
            continue
        if pending:
            raise LLMError("tool calls without results; refusing to send an unpaired conversation")
        if role == "user":
            out.append({"role": "user", "content": m["content"]})
        elif role == "assistant":
            calls = m.get("tool_calls") or []
            msg: dict[str, Any] = {"role": "assistant", "content": m.get("content") or ""}
            if calls:
                msg["tool_calls"] = [{"id": c["id"], "type": "function", "function": {
                    "name": c["name"], "arguments": json.dumps(c["args"])}} for c in calls]
                raw = m.get("raw")
                extras = raw.get("extra_content") if isinstance(raw, dict) else None
                for tc in msg["tool_calls"] if isinstance(extras, dict) else []:
                    if isinstance(extras.get(tc["id"]), dict):
                        tc["extra_content"] = extras[tc["id"]]
            out.append(msg)
            pending = [c["id"] for c in calls]
        else:
            raise LLMError(f"unsupported message role {role!r}")
    if pending:
        raise LLMError("tool calls without results; refusing to send an unpaired conversation")
    return out


def _arguments(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value  # not an object: validate_args refuses it
    return value


def _count(usage: Any, name: str) -> int | None:
    value = usage.get(name) if isinstance(usage, dict) else None
    return value if type(value) is int and value >= 0 else None


def _error_object(body: Any) -> Any:
    if isinstance(body, list) and body:  # Gemini wraps the error object in a one-item list
        body = body[0]
    return body.get("error") if isinstance(body, dict) else None


def _body_delay(body: Any) -> str | None:
    """Gemini's wait, from google.rpc.RetryInfo in the error details: "37s" -> "37"."""
    error = _error_object(body)
    details = error.get("details") if isinstance(error, dict) else None
    for d in details if isinstance(details, list) else []:
        delay = d.get("retryDelay") if isinstance(d, dict) else None
        if isinstance(delay, str) and delay.endswith("s"):
            return delay[:-1]
    return None


def _quota_kind(body: Any) -> str | None:
    """Which quota Gemini says is used up (google.rpc.QuotaFailure): "per-day quota used up (limit 20)",
    "per-minute quota used up", or None. Per-day wins: waiting a minute will not help then."""
    error = _error_object(body)
    details = error.get("details") if isinstance(error, dict) else None
    kinds: dict[str, str] = {}
    for d in details if isinstance(details, list) else []:
        violations = d.get("violations") if isinstance(d, dict) else None
        for v in violations if isinstance(violations, list) else []:
            quota_id = v.get("quotaId") if isinstance(v, dict) else None
            if not isinstance(quota_id, str):
                continue
            value = v.get("quotaValue")
            limit = f" (limit {_short(value, 20)})" if isinstance(value, str) and value else ""
            for word, kind in (("PerDay", "per-day"), ("PerMinute", "per-minute")):
                if word in quota_id:
                    kinds[kind] = limit
    for kind in ("per-day", "per-minute"):
        if kind in kinds:
            return f"{kind} quota used up{kinds[kind]}"
    return None


def _wait(err: HTTPStatus) -> float:
    """The server's wait (Retry-After header, else the body's retryDelay), capped; else a default."""
    raw = err.retry_after if err.retry_after is not None else _body_delay(err.body)
    try:
        seconds = float(raw) if raw is not None else DEFAULT_WAIT_S
    except ValueError:
        seconds = DEFAULT_WAIT_S
    if not math.isfinite(seconds):
        seconds = DEFAULT_WAIT_S
    return min(max(seconds, 0.0), MAX_WAIT_S)


def _is_certificate_failure(e: BaseException) -> bool:
    return isinstance(e, ssl.SSLCertVerificationError) or \
        isinstance(getattr(e, "reason", None), ssl.SSLCertVerificationError)


def _error_detail(err: HTTPStatus) -> str:
    detail = _error_object(err.body)
    if isinstance(detail, dict):
        detail = detail.get("message")
    return _short(detail) if detail else ""


def _error_text(err: HTTPStatus) -> str:
    detail = _error_detail(err)
    return f"provider answered HTTP {err.code}" + (f": {detail}" if detail else "")


def read_interval(env: Mapping[str, str]) -> float:
    """KEEL_LLM_MIN_INTERVAL in seconds; unset or empty is 0 (off). Raises ValueError otherwise."""
    raw = (env.get(INTERVAL_SETTING) or "").strip()
    if not raw:
        return 0.0
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{INTERVAL_SETTING} must be a number of seconds (0 to {MAX_INTERVAL_S:g})") from None
    if not 0.0 <= value <= MAX_INTERVAL_S:  # also refuses nan and inf
        raise ValueError(f"{INTERVAL_SETTING} must be between 0 and {MAX_INTERVAL_S:g} seconds")
    return value


class Pacer:
    """At least `interval` seconds between two requests. One per backend connection, so it spans
    every item of a run. A clock that goes back never makes a wait longer than the interval."""

    def __init__(self, interval: float, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Any] = time.sleep):
        self.interval, self._clock, self._sleep, self._last = interval, clock, sleep, None

    def wait(self) -> None:
        if self._last is not None:  # an interval of 0 never gives a positive gap
            gap = min(self.interval, self._last + self.interval - self._clock())
            if gap > 0:
                self._sleep(gap)

    def mark(self) -> None:
        self._last = self._clock()


class OpenAICompatLLM:
    def __init__(self, model: Any, base_url: str, api_key: str, post: Post | None = None,
                 timeout_s: float = CHAT_TIMEOUT_S, sleep: Callable[[float], Any] = time.sleep,
                 pacer: Pacer | None = None):
        if not isinstance(model, str) or not model.strip():
            raise LLMError("a model name is required (set AGENT_MODEL)")
        if not isinstance(base_url, str) or urllib.parse.urlsplit(base_url).scheme != "https":
            raise LLMError("the provider address must be https")
        if not isinstance(api_key, str) or not api_key:
            raise LLMError("an API key is required")
        self.model, self.base_url = model.strip(), base_url.rstrip("/")
        self._key, self._post, self.timeout_s, self._sleep = api_key, post or http_post, timeout_s, sleep
        self.pacer = pacer or Pacer(0.0)

    def __repr__(self) -> str:
        return f"OpenAICompatLLM(model={self.model!r}, base_url={self.base_url!r})"

    def _send(self, payload: dict) -> Any:
        headers = {"Authorization": f"Bearer {self._key}"}
        for attempt in range(MAX_RETRIES + 1):
            self.pacer.wait()
            try:
                try:
                    return self._post(self.base_url + "/chat/completions", payload, headers, self.timeout_s)
                finally:
                    self.pacer.mark()  # every request counts, failed ones and retries too
            except HTTPStatus as e:
                if e.code not in RETRY_STATUSES + SERVER_ERROR_STATUSES:
                    raise ProviderUnavailable(_error_text(e)) from None
                if attempt == MAX_RETRIES:
                    said = f" ({_error_detail(e)})" if _error_detail(e) else ""  # e.g. per-minute or per-day
                    quota = _quota_kind(e.body) if e.code == 429 else None
                    if quota:  # first, so a cut-off message cannot hide it
                        then = ("wait until it resets or set another AGENT_MODEL" if quota.startswith("per-day")
                                else "run again in a minute, or set KEEL_LLM_MIN_INTERVAL")
                        raise ProviderUnavailable(f"rate limit: {quota}; {then}{said}") from None
                    if e.code in RETRY_STATUSES:
                        raise ProviderUnavailable(f"rate limit: still HTTP {e.code} after {MAX_RETRIES} retries{said}; "
                                                  "wait a while or use a smaller model") from None
                    raise ProviderUnavailable(f"provider error: still HTTP {e.code} after {MAX_RETRIES} retries"
                                              f"{said}") from None
                self._sleep(_wait(e))
            except NETWORK_ERRORS as e:
                if _is_certificate_failure(e):  # not transient; retrying would not help
                    raise ProviderUnavailable("the provider's TLS certificate check failed; refused") from None
                if attempt == MAX_RETRIES:
                    raise ProviderUnavailable(f"network error ({type(e).__name__}) after {MAX_RETRIES} retries; "
                                   "check the connection") from None
                self._sleep(DEFAULT_WAIT_S)
        raise LLMError("unreachable")  # pragma: no cover

    def __call__(self, system_prompt: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]]) -> LLMReply:
        payload: dict[str, Any] = {"model": self.model, "messages": to_openai_messages(system_prompt, messages),
                                   "stream": False}
        if tools:
            payload["tools"] = to_openai_tools(tools)
        data = self._send(payload)
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise LLMError("unreadable reply from the provider")
        choice = choices[0]
        finish = choice.get("finish_reason")
        if finish not in ("stop", "tool_calls"):
            raise LLMError(f"model stopped with {_short(finish)}; nothing from this reply is executed")
        message = choice.get("message")
        if not isinstance(message, dict):
            raise LLMError("reply from the provider has no message")
        calls, extras = [], {}
        for raw in message.get("tool_calls") or []:
            fn = raw.get("function") if isinstance(raw, dict) else None
            if not isinstance(fn, dict) or not isinstance(fn.get("name"), str):
                raise LLMError("unreadable tool call in the reply")
            call_id = raw.get("id") if isinstance(raw.get("id"), str) and raw.get("id") else \
                f"call_{uuid.uuid4().hex[:16]}"
            calls.append(ToolCall(call_id, fn["name"], _arguments(fn.get("arguments"))))
            if isinstance(raw.get("extra_content"), dict):  # opaque; only ever sent back, never read
                extras[call_id] = raw["extra_content"]
        text = message.get("content")
        usage = data.get("usage")
        return LLMReply(text=text if isinstance(text, str) else "", tool_calls=calls,
                        input_tokens=_count(usage, "prompt_tokens"),  # type: ignore[arg-type]
                        output_tokens=_count(usage, "completion_tokens"),  # type: ignore[arg-type]
                        raw={"extra_content": extras} if extras else None)


def _pacing_check(env: Mapping[str, str]) -> tuple[str, bool, str]:
    try:
        interval = read_interval(env)
    except ValueError as e:
        return ("pacing", False, str(e))
    return ("pacing", True, f"at least {interval:g} s between calls" if interval else
            f"off (set {INTERVAL_SETTING} to slow down for a free tier)")


def make_backend(name: str, base_url: str, key_var: str) -> Backend:
    """A backend for one provider. base_url and key_var are fixed in that provider's module."""

    def checks(env: Mapping[str, str], dotenv: str) -> list[tuple[str, bool, str]]:
        has_key = bool(read_key(key_var, env, dotenv))  # AGENT_MODEL is checked by the caller, once
        return [("API key", has_key, "found" if has_key else
                 f"set {key_var} or {KEY_SETTING} in the environment or in the git-ignored .env file"),
                ("provider", True, f"{name} at {urllib.parse.urlsplit(base_url).hostname}"),
                _pacing_check(env)]

    def connect(env: Mapping[str, str], dotenv: str, *, post: Post | None = None) -> tuple[Any, tuple[str, ...]]:
        key = read_key(key_var, env, dotenv)
        if not key:
            raise LLMConfigError(f"no API key: set {key_var} or {KEY_SETTING}")
        try:
            pacer = Pacer(read_interval(env))
        except ValueError as e:
            raise LLMConfigError(str(e)) from None
        return (lambda model: OpenAICompatLLM(model, base_url, key, post=post, pacer=pacer)), (key,)

    return Backend(name=name, checks=checks, connect=connect)
