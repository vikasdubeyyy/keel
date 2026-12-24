"""Anthropic Messages API adapter: llm(system_prompt, messages, schemas) -> LLMReply.

- The model name is passed in (from the router, which reads AGENT_MODEL). Nothing here names a model.
- The API key comes only from the environment or a git-ignored .env file, is handed straight to
  the SDK client, and is never stored on this object, written, or logged.
- Every tool_use is paired with exactly one tool_result: the loop guarantees it, and the
  translation below refuses to send a conversation where it does not hold.
- The assistant's raw content (including thinking blocks) is replayed unchanged on the next turn.
- No server-side model fallback: switching model is a router decision, made by code.
- Refusal, truncation (max_tokens), pause_turn or an unknown stop reason raise LLMError, which
  the loop turns into status "error". A truncated tool call is never executed.
"""

from __future__ import annotations

import os
from typing import Any, Mapping

from agentkit.llm import KEY_SETTING, Backend, LLMConfigError, read_key
from agentkit.loop import LLMCallError, LLMReply, LLMUnavailable, ToolCall

KEY_VAR = "ANTHROPIC_API_KEY"
DEFAULT_MAX_TOKENS = 16000  # non-streaming requests stay under the SDK's HTTP timeout
OK_STOPS = ("end_turn", "tool_use", "stop_sequence")


class LLMError(LLMCallError):
    pass


class ProviderUnavailable(LLMError, LLMUnavailable):
    """An SDK connection or HTTP status error, after the SDK's own retries; not counted."""


def _unavailable(e: Exception) -> ProviderUnavailable | None:
    """Only the status code and the SDK's class name are shown: the SDK's message carries the
    provider's body text, which is not ours to show."""
    try:
        import anthropic
    except ImportError:
        return None
    if isinstance(e, anthropic.APIStatusError):
        return ProviderUnavailable(f"provider answered HTTP {e.status_code} ({type(e).__name__})")
    if isinstance(e, anthropic.APIConnectionError):
        return ProviderUnavailable(f"network error ({type(e).__name__}) after the SDK's retries")
    return None


def load_api_key(env: Mapping[str, str] | None = None, dotenv_path: str | None = None) -> str | None:
    """KEY_VAR, or KEY_SETTING when KEY_VAR is not set (see agentkit.llm.read_key)."""
    return read_key(KEY_VAR, os.environ if env is None else env, dotenv_path)


def make_client(api_key: str, timeout_s: float = 600.0, max_retries: int = 2) -> Any:
    import anthropic  # imported here: the kernel stays stdlib-only unless this adapter is used
    return anthropic.Anthropic(api_key=api_key, timeout=timeout_s, max_retries=max_retries)


def to_api_tools(schemas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"name": s["name"], "description": s["description"], "input_schema": s["parameters"]} for s in schemas]


def to_api_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    pending: list[str] = []  # tool_use ids still waiting for their results
    results: list[dict[str, Any]] = []

    def flush() -> None:
        nonlocal results
        if pending:
            raise LLMError("tool calls without results; refusing to send an unpaired conversation")
        if results:
            out.append({"role": "user", "content": results})
            results = []

    for m in messages:
        role = m.get("role")
        if role == "tool":
            if not pending or m.get("tool_call_id") != pending[0]:
                raise LLMError("tool result does not match the next pending tool call")
            pending.pop(0)
            results.append({"type": "tool_result", "tool_use_id": m["tool_call_id"],
                            "content": m.get("content", ""), "is_error": bool(m.get("is_error"))})
            continue
        flush()
        if role == "user":
            out.append({"role": "user", "content": m["content"]})
        elif role == "assistant":
            calls = m.get("tool_calls") or []
            if m.get("raw") is not None:
                content = m["raw"]
            else:
                content = ([{"type": "text", "text": m["content"]}] if m.get("content") else [])
                content += [{"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["args"]}
                            for c in calls]
            out.append({"role": "assistant", "content": content})
            pending = [c["id"] for c in calls]
        else:
            raise LLMError(f"unsupported message role {role!r}")
    flush()
    return out


def _block_dict(block: Any) -> dict[str, Any]:
    return block.to_dict() if hasattr(block, "to_dict") else dict(block)


class AnthropicLLM:
    def __init__(self, client: Any, model: Any, max_tokens: int = DEFAULT_MAX_TOKENS):
        if not isinstance(model, str) or not model.strip():
            raise LLMError("a model name is required (set AGENT_MODEL)")
        self._client = client
        self.model = model.strip()
        self.max_tokens = max_tokens

    def __repr__(self) -> str:
        return f"AnthropicLLM(model={self.model!r})"

    def __call__(self, system_prompt: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]]) -> LLMReply:
        request = dict(model=self.model, max_tokens=self.max_tokens, system=system_prompt,
                       messages=to_api_messages(messages), tools=to_api_tools(tools),
                       cache_control={"type": "ephemeral"})  # stable prefix: tools, system, earlier turns
        try:
            response = self._client.messages.create(**request)
        except Exception as e:  # noqa: BLE001 - only SDK API errors are reclassified; others pass on
            unavailable = _unavailable(e)
            if unavailable is None:
                raise
            raise unavailable from None
        stop = getattr(response, "stop_reason", None)
        if stop not in OK_STOPS:
            raise LLMError(f"model stopped with {stop!r}; nothing from this reply is executed")
        texts, calls = [], []
        for b in response.content:
            if b.type == "text":
                texts.append(b.text)
            elif b.type == "tool_use":
                calls.append(ToolCall(b.id, b.name, b.input))
        inp, out = _usage(getattr(response, "usage", None))
        return LLMReply(text="\n".join(texts), tool_calls=calls, input_tokens=inp,  # type: ignore[arg-type]
                        output_tokens=out, raw=[_block_dict(b) for b in response.content])  # type: ignore[arg-type]


def _count(usage: Any, name: str, *, optional: bool) -> int | None:
    value = getattr(usage, name, None)
    if value is None and optional:
        return 0  # cache fields are absent when caching did not apply
    return value if type(value) is int and value >= 0 else None


def _usage(usage: Any) -> tuple[int | None, int | None]:
    """Unreadable counts become None (never 0), so the loop treats the budget as spent."""
    if usage is None:
        return None, None
    parts = [_count(usage, "input_tokens", optional=False),
             _count(usage, "cache_read_input_tokens", optional=True),
             _count(usage, "cache_creation_input_tokens", optional=True)]
    inp = None if None in parts else sum(parts)  # type: ignore[arg-type]
    return inp, _count(usage, "output_tokens", optional=False)


def _checks(env: Mapping[str, str], dotenv: str) -> list[tuple[str, bool, str]]:
    has_key = bool(load_api_key(env, dotenv))
    out = [("API key", has_key, "found" if has_key else
            f"set {KEY_VAR} or {KEY_SETTING} in the environment or in the git-ignored .env file")]
    try:
        import anthropic  # noqa: F401
        out.append(("anthropic SDK", True, "installed"))
    except ImportError:
        out.append(("anthropic SDK", False, "pip install -r requirements.txt"))
    return out


def _connect(env: Mapping[str, str], dotenv: str, *, make_client: Any = make_client) -> tuple[Any, tuple[str, ...]]:
    """The key goes into the SDK client, and back to the caller only so it can be redacted."""
    key = load_api_key(env, dotenv)
    if not key:
        raise LLMConfigError(f"no API key: set {KEY_VAR} or {KEY_SETTING}")
    try:
        client = make_client(key)
    except ImportError:
        raise LLMConfigError("the anthropic package is not installed (pip install -r requirements.txt)") from None
    return (lambda model: AnthropicLLM(client, model)), (key,)


BACKEND = Backend(name="anthropic", checks=_checks, connect=_connect)
