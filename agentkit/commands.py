"""Command allowlist: exact full shapes, a never-list, and trusted executable resolution.

resolve() runs in the preflight step (shutil.which and realpath touch the filesystem); the gate
only sees the resulting CommandVerdict. Nothing here runs a command.

Windows note: a .cmd/.bat executable is run through cmd.exe even with shell=False, and cmd.exe
interprets its arguments. Exact literal shapes are safe. If shapes ever gain placeholders, every
placeholder value must match [A-Za-z0-9_.#-]+.
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from typing import Any

from agentkit.paths import is_inside
from agentkit.redact import secret_env_name

_EXE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
_SAFE_FORCED_ARG = re.compile(r"^[A-Za-z0-9_.:\\/=+-]+$")  # letters, digits, path chars only
_EXE_SUFFIXES = (".exe", ".cmd", ".bat", ".com", ".ps1")


# Environment variables a child process may see. Everything else (API keys, tokens, cloud
# credentials, HOME/USERPROFILE) is withheld. Profiles may add names, never secret-looking ones.
BASE_ENV_PASSTHROUGH: tuple[str, ...] = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP",
    "LANG", "LC_ALL", "TZ",
)


@dataclass(frozen=True)
class CommandPolicy:
    allowed: tuple[tuple[str, ...], ...] = ()
    never_tokens: frozenset[str] = frozenset()
    never_executables: frozenset[str] = frozenset()
    executables: dict[str, str] = field(default_factory=dict)  # pinned absolute paths by name
    env_passthrough: tuple[str, ...] = ()  # extra env var NAMES the child may see
    # Arguments OUR code appends after a match, by executable name (e.g. pinned config files).
    # The model cannot pass these itself; the never-list is checked on the model's argv only.
    forced_args: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self):
        for name in self.env_passthrough:
            if secret_env_name(name):
                raise ValueError(f"refusing to pass secret-looking variable {name!r} to commands")
        for exe, args in self.forced_args.items():
            for arg in args:
                if not _SAFE_FORCED_ARG.match(arg):  # .cmd files go through cmd.exe: no metachars
                    raise ValueError(f"unsafe forced argument for {exe!r}: {arg!r}")


def child_env(extra: tuple[str, ...]) -> dict[str, str]:
    """Build a child environment from an allowlist of names. Values come from our environment."""
    env: dict[str, str] = {}
    for name in BASE_ENV_PASSTHROUGH + tuple(extra):
        value = os.environ.get(name)
        if value is not None and not secret_env_name(name):
            env[name] = value
    return env


@dataclass(frozen=True)
class CommandVerdict:
    kind: str  # allowed | unlisted | never | invalid
    argv: tuple[str, ...]  # argv[0] replaced by the resolved absolute path (allowed/unlisted)
    reason: str


def _exe_base(token: str) -> str:
    base = re.split(r"[\\/]", token)[-1].lower()
    for suffix in _EXE_SUFFIXES:
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def matches_allowlist(argv: list[str], allowed: tuple[tuple[str, ...], ...]) -> bool:
    """Exact, whole-command equality. Never a prefix match."""
    return tuple(argv) in set(allowed)


def _never(argv: list[str], policy: CommandPolicy) -> str | None:
    if _exe_base(argv[0]) in {e.lower() for e in policy.never_executables}:
        return "executable is on the never-list"
    for token in argv[1:]:
        for banned in policy.never_tokens:
            if token == banned or token.startswith(banned + "="):
                return "argument is on the never-list"
    return None


def resolve(argv: Any, policy: CommandPolicy, roots: tuple[str, ...]) -> CommandVerdict:
    """roots: normalized workspace roots (PathPolicy.roots). Executables inside them are denied."""
    if not isinstance(argv, list):
        return CommandVerdict("invalid", (), "commands must be argument lists, not strings")
    if not argv or not all(isinstance(t, str) and t and "\x00" not in t for t in argv):
        return CommandVerdict("invalid", (), "every argument must be a non-empty string")
    never = _never(argv, policy)
    if never:
        return CommandVerdict("never", (), never)
    if not _EXE_NAME.match(argv[0]):
        return CommandVerdict("invalid", (), "executable must be a bare name")

    kind = "allowed" if matches_allowlist(argv, policy.allowed) else "unlisted"
    pinned = policy.executables.get(argv[0])
    if pinned is not None:
        if not (os.path.isabs(pinned) and os.path.isfile(pinned)):
            return CommandVerdict("invalid", (), "pinned executable is missing")
        exe = pinned
    else:
        exe = shutil.which(argv[0])
        if exe is None:
            return CommandVerdict("invalid", (), "executable not found")
    real = os.path.realpath(exe)
    if is_inside(os.path.normcase(real), roots):
        return CommandVerdict("never", (), "executable resolves inside the workspace")
    forced = tuple(policy.forced_args.get(argv[0], ()))
    return CommandVerdict(kind, (real, *argv[1:], *forced),
                          "" if kind == "allowed" else "command is not on the allowlist")
