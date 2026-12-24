"""LLM vendor seam. The kernel talks to models only through the LLM protocol in loop.py; this
module picks which adapter builds them.

- KEEL_LLM names a backend from BACKENDS, a fixed list. The setting is never imported or used as a
  path: unknown names fail closed. Default: anthropic.
- A backend owns its setup checks (never returning secret values) and its secrets: connect()
  returns the model-name -> LLM factory and the secret strings the caller must redact.
- Adapter rules (tests/test_llm_backends.py AdapterContract): translate Keel's neutral messages and
  tool schemas; an unreadable token count is reported as None, never 0, so the loop fails closed;
  LLMReply.raw is the adapter's own payload and is read back only by the adapter that wrote it
  (models change only at the start of an attempt, so one adapter owns a whole conversation).
"""

from __future__ import annotations

import importlib
import os
from dataclasses import dataclass
from typing import Any, Callable, Mapping

SETTING = "KEEL_LLM"
DEFAULT = "anthropic"
KEY_SETTING = "KEEL_API_KEY"  # accepted by every hosted backend, after its own key name
BACKENDS: dict[str, str] = {"anthropic": "agentkit.llm_anthropic", "ollama": "agentkit.llm_ollama",
                            "groq": "agentkit.llm_groq", "gemini": "agentkit.llm_gemini"}  # name -> module with BACKEND

Check = tuple[str, bool, str]


class LLMConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Backend:
    name: str
    # (env, dotenv path) -> [(name, ok, detail or how to fix)]; read-only, never a secret value
    checks: Callable[[Mapping[str, str], str], list[Check]]
    # (env, dotenv path, **overrides) -> (model name -> LLM, secrets to redact); raises LLMConfigError
    connect: Callable[..., tuple[Callable[[str], Any], tuple[str, ...]]]


def read_key(var: str, env: Mapping[str, str], dotenv: str | None) -> str | None:
    """The provider's own variable, then KEY_SETTING. Each is looked up in the environment first,
    then in the .env file. Nothing else is read."""
    for name in (var, KEY_SETTING):
        key = (env.get(name) or "").strip() or _dotenv_value(name, dotenv)
        if key:
            return key
    return None


def _dotenv_value(var: str, dotenv: str | None) -> str | None:
    if dotenv and os.path.isfile(dotenv):
        with open(dotenv, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("export "):
                    line = line[len("export "):].strip()
                name, sep, value = line.partition("=")
                if sep and name.strip() == var:
                    return value.strip().strip('"').strip("'") or None
    return None


def known() -> str:
    return ", ".join(sorted(BACKENDS))


def load_backend(name: str) -> Backend:
    if name not in BACKENDS:
        raise LLMConfigError(f"unknown LLM backend {name!r}; set {SETTING} to one of: {known()}")
    backend = importlib.import_module(BACKENDS[name]).BACKEND
    if not isinstance(backend, Backend) or backend.name != name:
        raise LLMConfigError(f"LLM backend {name!r} is not set up correctly")
    return backend


def backend_from_env(env: Mapping[str, str]) -> Backend:
    return load_backend((env.get(SETTING) or "").strip() or DEFAULT)
