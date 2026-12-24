"""Permission gate: a PURE function from verdicts to allow | ask | deny.

It never reads files, resolves paths or runs anything; those happen in preflight (paths.py,
commands.py), whose verdicts are inputs here. Fail closed: anything unrecognised is deny, and
with no human present, ask becomes deny.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from agentkit.commands import CommandVerdict
from agentkit.paths import PathVerdict

Kind = Literal["allow", "ask", "deny"]
PATH_ACCESS = ("read", "list", "write")


@dataclass(frozen=True)
class Decision:
    kind: Kind
    reason: str
    missed_approval: bool = False  # True only when a human could have allowed it (ask -> deny)


def _decide(access: str | None, path: PathVerdict | None, command: CommandVerdict | None,
            on_unlisted_command: str, allow_record: bool) -> Decision:
    if access in PATH_ACCESS:
        if path is None:
            return Decision("deny", "no path verdict")
        if path.kind == "ok":
            return Decision("allow", "")
        return Decision("deny", path.reason or "path not allowed")
    if access == "command":
        if command is None:
            return Decision("deny", "no command verdict")
        if command.kind == "allowed":
            return Decision("allow", "")
        if command.kind == "unlisted" and on_unlisted_command == "ask":
            return Decision("ask", command.reason)
        return Decision("deny", command.reason or "command not allowed")
    if access == "record":  # touches nothing outside our process; the path must still be readable
        if allow_record is not True:
            return Decision("deny", "recording is not enabled for this profile")
        if path is None:
            return Decision("deny", "no path verdict")
        if path.kind == "ok":
            return Decision("allow", "")
        return Decision("deny", path.reason or "path not allowed")
    return Decision("deny", "unknown tool or undeclared access")


def check_permission(access: str | None, path: PathVerdict | None, command: CommandVerdict | None,
                     *, on_unlisted_command: str = "deny", interactive: bool = False,
                     allow_record: bool = False) -> Decision:
    decision = _decide(access, path, command, on_unlisted_command, allow_record)
    if decision.kind == "ask" and interactive is not True:
        return Decision("deny", "approval required but no human present", missed_approval=True)
    return decision
