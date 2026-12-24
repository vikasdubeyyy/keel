"""Model selection seam. A router is code, not a model.

The PoC uses StaticRouter: one fixed model from the AGENT_MODEL environment variable for every
step. The runner calls choose() only at the start of a fresh per-item loop, never mid-conversation
(switching models mid-loop loses the prompt cache). A table router or "escalate when stuck" is
later work; any model name it proposes must be validated by code against an allowed list.
"""

from __future__ import annotations

import os
from typing import Any, Mapping, Protocol

ENV_VAR = "AGENT_MODEL"


class RouterError(ValueError):
    pass


class ModelRouter(Protocol):
    def choose(self, step_kind: str, context: Mapping[str, Any]) -> str: ...


class StaticRouter:
    def __init__(self, model: Any):
        if not isinstance(model, str) or not model.strip():
            raise RouterError("model name must be a non-empty string")
        self.model = model.strip()

    def choose(self, step_kind: str, context: Mapping[str, Any]) -> str:
        return self.model


def static_router_from_env(env: Mapping[str, str] | None = None) -> StaticRouter:
    env = os.environ if env is None else env
    model = env.get(ENV_VAR)
    if not model or not model.strip():
        raise RouterError(f"set {ENV_VAR} to the model name")
    return StaticRouter(model)
