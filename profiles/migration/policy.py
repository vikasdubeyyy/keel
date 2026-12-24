"""Load the migration profile's policy data (policy.json) into kernel policy objects.

Strict: unknown keys or wrong types raise ValueError at startup. This is our own config, so
failing loudly here is correct; it never runs inside execute().
"""

from __future__ import annotations

import json
import os
from typing import Any, Mapping

from agentkit.commands import CommandPolicy
from agentkit.paths import PathPolicy

HERE = os.path.dirname(os.path.abspath(__file__))
POLICY_FILE = os.path.join(HERE, "policy.json")
# Trusted, empty Maven settings: every build gets -s/-gs pointing here, so user and global
# settings (which can hold credentials) are never read where untrusted code runs.
EMPTY_SETTINGS = os.path.join(HERE, "maven-settings-empty.xml")
_PLACEHOLDERS = {"{empty_settings}": EMPTY_SETTINGS}

_PATH_KEYS = {"no_read", "no_write", "extra_secrets"}
_COMMAND_KEYS = {"allowed", "never_tokens", "never_executables", "executable_env", "forced_args",
                 "on_unlisted_command"}


def _str_list(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ValueError(f"{where} must be a list of non-empty strings")
    return tuple(value)


def _exact_keys(obj: Any, keys: set[str], where: str) -> dict[str, Any]:
    if not isinstance(obj, dict) or set(obj) != keys:
        raise ValueError(f"{where} must have exactly the keys {sorted(keys)}")
    return obj


def load_policies(repo: str, env: Mapping[str, str] | None = None,
                  policy_file: str = POLICY_FILE) -> tuple[PathPolicy, CommandPolicy, str]:
    env = os.environ if env is None else env
    with open(policy_file, encoding="utf-8") as f:
        data = json.load(f)
    data = _exact_keys(data, {"paths", "commands"}, "policy")
    p = _exact_keys(data["paths"], _PATH_KEYS, "paths")
    c = _exact_keys(data["commands"], _COMMAND_KEYS, "commands")

    paths = PathPolicy(roots=(repo,),
                       no_read=_str_list(p["no_read"], "paths.no_read"),
                       no_write=_str_list(p["no_write"], "paths.no_write"),
                       extra_secrets=_str_list(p["extra_secrets"], "paths.extra_secrets"))

    if not isinstance(c["allowed"], list):
        raise ValueError("commands.allowed must be a list of argument lists")
    allowed = tuple(_str_list(shape, "commands.allowed[]") for shape in c["allowed"])

    executables: dict[str, str] = {}
    exe_env = c["executable_env"]
    if not isinstance(exe_env, dict):
        raise ValueError("commands.executable_env must map names to env var names")
    for name, var in exe_env.items():
        pinned = env.get(var)
        if pinned:
            if not os.path.isabs(pinned):
                raise ValueError(f"{var} must be an absolute path")
            executables[name] = pinned

    if not isinstance(c["forced_args"], dict):
        raise ValueError("commands.forced_args must map executable names to argument lists")
    forced = {name: tuple(_PLACEHOLDERS.get(a, a) for a in _str_list(args, "commands.forced_args[]"))
              for name, args in c["forced_args"].items()}

    unlisted = c["on_unlisted_command"]
    if unlisted not in ("deny", "ask"):
        raise ValueError("commands.on_unlisted_command must be 'deny' or 'ask'")

    commands = CommandPolicy(allowed=allowed,
                             never_tokens=frozenset(_str_list(c["never_tokens"], "commands.never_tokens")),
                             never_executables=frozenset(_str_list(c["never_executables"],
                                                                   "commands.never_executables")),
                             executables=executables, forced_args=forced)
    return paths, commands, unlisted
