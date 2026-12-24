"""Ollama adapter (a local model): llm(system_prompt, messages, schemas) -> LLMReply.

- Standard library only (urllib). No API key: nothing secret exists here.
- Loopback only. The chat request carries repo content, so the server must be on this machine:
  KEEL_OLLAMA_URL (default http://127.0.0.1:11434) must name localhost, 127.0.0.1 or [::1], with no
  user info and no path. Proxies from the environment are ignored and redirects are refused, so
  nothing can route the request to another host.
- Replies are size-capped and checked: an error, an unfinished reply or any stop other than "stop"
  (e.g. "length", a truncated tool call) raises LLMError, which the loop turns into status "error".
- Ollama sends no tool-call ids; the adapter makes unique ones so every call gets one result.
- Tool arguments arrive as an object or a JSON string. Anything else is passed on as is, and the
  loop's validate_args answers "arguments must be a JSON object" without running anything.
- An unreadable token count is None (never 0): the loop then treats the budget as spent.
- The context window is sent explicitly (KEEL_OLLAMA_CTX). Ollama cuts a longer prompt without an
  error, so a reply whose prompt filled the whole window is treated as cut off: LLMError.
"""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Mapping

from agentkit.llm import Backend, LLMConfigError
from agentkit.loop import LLMCallError, LLMReply, LLMUnavailable, ToolCall

URL_SETTING = "KEEL_OLLAMA_URL"
CTX_SETTING = "KEEL_OLLAMA_CTX"
DEFAULT_CTX = 16384      # Ollama's own default can be 4096, and it cuts longer prompts silently
CTX_RANGE = (2048, 262144)
DEFAULT_URL = "http://127.0.0.1:11434"
LOOPBACK = ("localhost", "127.0.0.1", "::1")
REPLY_MAX_BYTES = 4 * 1024 * 1024
CHAT_TIMEOUT_S = 600.0   # local models can be slow
CHECK_TIMEOUT_S = 3.0

Post = Callable[[str, dict, float], Any]
Get = Callable[[str, float], Any]


class LLMError(LLMCallError):
    pass


class ProviderUnavailable(LLMError, LLMUnavailable):
    """The Ollama server is unreachable or refused the request; not counted against an item."""


# Transport failures: the server is not running, slow, or dropped the connection.
NETWORK_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException)


def _short(value: Any, limit: int = 200) -> str:
    text = value if isinstance(value, str) else repr(value)
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    return text if len(text) <= limit else text[:limit] + "..."


def check_local_url(url: str) -> str:
    """The server URL, normalized, or LLMConfigError if it is not a plain loopback address."""
    try:
        parts = urllib.parse.urlsplit((url or "").strip())
        port = parts.port
    except ValueError:
        raise LLMConfigError(f"{URL_SETTING} is not a valid URL") from None
    if parts.scheme not in ("http", "https") or parts.hostname not in LOOPBACK:
        raise LLMConfigError(f"{URL_SETTING} must be a loopback address (localhost, 127.0.0.1 or [::1]): "
                             "the chat request carries repo content")
    if parts.username or parts.password or parts.path not in ("", "/") or parts.query or parts.fragment:
        raise LLMConfigError(f"{URL_SETTING} must be just scheme://host:port")
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None else "")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        raise ProviderUnavailable("the Ollama server answered with a redirect; refused")


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _read_json(request: urllib.request.Request, timeout: float) -> Any:
    with _opener().open(request, timeout=timeout) as response:
        body = response.read(REPLY_MAX_BYTES + 1)
    if len(body) > REPLY_MAX_BYTES:
        raise LLMError("reply from the Ollama server is too large")
    return json.loads(body.decode("utf-8"))


def http_post(url: str, payload: dict, timeout: float) -> Any:
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": "application/json"})
    try:
        return _read_json(request, timeout)
    except urllib.error.HTTPError as e:  # Ollama puts {"error": ...} in the body
        try:
            return json.loads(e.read(64 * 1024).decode("utf-8"))
        except (ValueError, OSError):
            raise ProviderUnavailable(f"Ollama server answered HTTP {e.code}") from None


def http_get(url: str, timeout: float) -> Any:
    return _read_json(urllib.request.Request(url, method="GET"), timeout)


def to_ollama_tools(schemas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"type": "function", "function": {"name": s["name"], "description": s["description"],
                                              "parameters": s["parameters"]}} for s in schemas]


def to_ollama_messages(system_prompt: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    pending: list[str] = []  # tool-call ids still waiting for their results, in order
    for m in messages:
        role = m.get("role")
        if role == "tool":
            if not pending or m.get("tool_call_id") != pending[0]:
                raise LLMError("tool result does not match the next pending tool call")
            pending.pop(0)
            out.append({"role": "tool", "tool_name": m.get("name", ""), "content": m.get("content", "")})
            continue
        if pending:
            raise LLMError("tool calls without results; refusing to send an unpaired conversation")
        if role == "user":
            out.append({"role": "user", "content": m["content"]})
        elif role == "assistant":
            calls = m.get("tool_calls") or []
            msg: dict[str, Any] = {"role": "assistant", "content": m.get("content") or ""}
            if calls:
                msg["tool_calls"] = [{"function": {"name": c["name"], "arguments": c["args"]}} for c in calls]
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


def _count(data: Mapping[str, Any], name: str) -> int | None:
    value = data.get(name)
    return value if type(value) is int and value >= 0 else None


class OllamaLLM:
    def __init__(self, model: Any, base_url: str, post: Post | None = None, timeout_s: float = CHAT_TIMEOUT_S,
                 num_ctx: int = DEFAULT_CTX):
        if not isinstance(model, str) or not model.strip():
            raise LLMError("a model name is required (set AGENT_MODEL)")
        self.model = model.strip()
        self.base_url = check_local_url(base_url)
        self._post = post or http_post
        self.timeout_s = timeout_s
        self.num_ctx = num_ctx

    def __repr__(self) -> str:
        return f"OllamaLLM(model={self.model!r}, base_url={self.base_url!r})"

    def __call__(self, system_prompt: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]]) -> LLMReply:
        payload = {"model": self.model, "messages": to_ollama_messages(system_prompt, messages),
                   "tools": to_ollama_tools(tools), "stream": False, "options": {"num_ctx": self.num_ctx}}
        try:
            data = self._post(self.base_url + "/api/chat", payload, self.timeout_s)
        except NETWORK_ERRORS as e:
            raise ProviderUnavailable(f"cannot reach the Ollama server ({type(e).__name__}); is it running?") from None
        if not isinstance(data, dict):
            raise LLMError("unreadable reply from the Ollama server")
        if "error" in data:
            raise ProviderUnavailable(f"Ollama server error: {_short(data['error'])}")
        if data.get("done") is not True or data.get("done_reason") != "stop":
            raise LLMError(f"model stopped with {_short(data.get('done_reason'))}; nothing from this reply "
                           "is executed")
        prompt_tokens = _count(data, "prompt_eval_count")
        if prompt_tokens is not None and prompt_tokens >= self.num_ctx:
            raise LLMError(f"the prompt filled the whole context window ({self.num_ctx} tokens) and was cut "
                           f"off; raise {CTX_SETTING}")
        message = data.get("message")
        if not isinstance(message, dict):
            raise LLMError("reply from the Ollama server has no message")
        calls = []
        for raw in message.get("tool_calls") or []:
            fn = raw.get("function") if isinstance(raw, dict) else None
            if not isinstance(fn, dict) or not isinstance(fn.get("name"), str):
                raise LLMError("unreadable tool call in the reply")
            calls.append(ToolCall(f"call_{uuid.uuid4().hex[:16]}", fn["name"], _arguments(fn.get("arguments"))))
        text = message.get("content")
        return LLMReply(text=text if isinstance(text, str) else "", tool_calls=calls,
                        input_tokens=prompt_tokens,  # type: ignore[arg-type]
                        output_tokens=_count(data, "eval_count"))  # type: ignore[arg-type]


def _url(env: Mapping[str, str]) -> str:
    return check_local_url((env.get(URL_SETTING) or "").strip() or DEFAULT_URL)


def _ctx(env: Mapping[str, str]) -> int:
    raw = (env.get(CTX_SETTING) or "").strip()
    if not raw:
        return DEFAULT_CTX
    lo, hi = CTX_RANGE
    if not raw.isdigit() or not lo <= int(raw) <= hi:
        raise LLMConfigError(f"{CTX_SETTING} must be a whole number of tokens from {lo} to {hi}")
    return int(raw)


def _checks(env: Mapping[str, str], dotenv: str, *, get: Get | None = None) -> list[tuple[str, bool, str]]:
    """Read-only: asks the local server for its model list. Never sends repo content."""
    try:
        url = _url(env)
    except LLMConfigError as e:
        return [("Ollama server", False, str(e))]
    try:
        tags = (get or http_get)(url + "/api/tags", CHECK_TIMEOUT_S)
        names = {m.get("name") for m in tags.get("models", []) if isinstance(m, dict)}
    except Exception:  # noqa: BLE001 - any failure means "not reachable"
        return [("Ollama server", False, f"not reachable at {url}: start the Ollama app or run: ollama serve")]
    out = [("Ollama server", True, url)]
    try:
        out.append(("Ollama context", True, f"{_ctx(env)} tokens"))
    except LLMConfigError as e:
        out.append(("Ollama context", False, str(e)))
    model = (env.get("AGENT_MODEL") or "").strip()
    if not model:
        out.append(("Ollama model", False, "set AGENT_MODEL to a local model name"))
    elif model in names or f"{model}:latest" in names:
        out.append(("Ollama model", True, f"{model} is pulled"))
    else:
        out.append(("Ollama model", False, f"{model} is not pulled: ollama pull {model}"))
    return out


def _connect(env: Mapping[str, str], dotenv: str, *, post: Post | None = None) -> tuple[Any, tuple[str, ...]]:
    url, ctx = _url(env), _ctx(env)
    return (lambda model: OllamaLLM(model, url, post=post, num_ctx=ctx)), ()


BACKEND = Backend(name="ollama", checks=_checks, connect=_connect)
