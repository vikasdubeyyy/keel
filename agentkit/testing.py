"""FakeLLM: a scripted stand-in for the model, for tests and for stepping through the loop."""

from __future__ import annotations

import copy
from typing import Any, Callable, Union

from agentkit.loop import LLMReply

ScriptItem = Union[LLMReply, Callable[[list[dict[str, Any]]], LLMReply]]


class FakeLLM:
    """Replays a script. Each item is an LLMReply or a function(messages) -> LLMReply.

    Records every call as (system_prompt, messages, tools), deep-copied, in self.calls.
    Raises AssertionError when the script is exhausted.
    """

    def __init__(self, script: list[ScriptItem]):
        self.script = list(script)
        self.calls: list[tuple[str, list[dict[str, Any]], list[dict[str, Any]]]] = []

    def __call__(self, system_prompt: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]]) -> LLMReply:
        self.calls.append((system_prompt, copy.deepcopy(messages), copy.deepcopy(tools)))
        if len(self.calls) > len(self.script):
            raise AssertionError(f"FakeLLM script exhausted after {len(self.script)} replies")
        item = self.script[len(self.calls) - 1]
        return item(copy.deepcopy(messages)) if callable(item) else item
