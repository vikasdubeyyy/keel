"""What a profile supplies for multi-item runs. Mechanism here; items, checks and rules are data
and hooks from the profile. The runner (runner.py) is the only caller."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from agentkit.findings import FindingPolicy
from agentkit.verify import VerifyResult

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")


@dataclass(frozen=True)
class Block:
    reason: str
    owner: str                    # who must act, e.g. "human"
    condition: dict[str, Any]     # structured release condition, evaluated by release_check


def _no_block(item: dict[str, Any]) -> Block | None:
    return None


def _never_released(condition: dict[str, Any]) -> bool:
    return False


def _nothing(item: dict[str, Any]) -> None:
    return None


def _no_hint(item: dict[str, Any], block: dict[str, Any]) -> str | None:
    return None


def _no_success_hint(item: dict[str, Any]) -> str | None:
    return None


def _no_close_check() -> tuple[str | None, dict[str, Any]]:
    return None, {}


def _no_checks() -> list[tuple[str, bool, str]]:
    return []


@dataclass
class Workflow:
    items: list[dict[str, Any]]                                   # ordered; each has id, kind, depends_on?
    task_text: Callable[[dict[str, Any]], str]                    # built by code from item data
    write_scope: Callable[[dict[str, Any]], tuple[str, ...]]      # workspace globs this item may write
    # (item, output_dir, findings recorded by this attempt); no LLM. Findings are copies, already
    # checked by the sink (category, readable path in a root, line 1..100000, cleaned description).
    verify: Callable[[dict[str, Any], str, list[dict[str, Any]]], VerifyResult]
    precondition: Callable[[dict[str, Any]], Block | None] = _no_block
    release_check: Callable[[dict[str, Any]], bool] = _never_released
    on_success: Callable[[dict[str, Any]], None] = _nothing       # e.g. accept the item's files
    # Before EVERY attempt: has something outside the agent changed the workspace? A Block stops
    # the item for its owner without spending an attempt or a model call.
    workspace_check: Callable[[dict[str, Any]], Block | None] = _no_block
    # Human-only (CLI reset): put the item's files back. Raises ValueError to refuse. None means
    # the profile cannot undo writes, so the kernel refuses to reset items that have a write scope.
    reset: Callable[[dict[str, Any]], None] | None = None
    # (item, stored block record) -> one plain-language next step for the human, or None to fall
    # back to the block reason and its release-check command. Used by next_steps, never by the agent.
    hint: Callable[[dict[str, Any], dict[str, Any]], str | None] = _no_hint
    # (succeeded item) -> a human step still open after success (e.g. review and lock its output),
    # or None. Used by next_steps, never by the agent.
    success_hint: Callable[[dict[str, Any]], str | None] = _no_success_hint
    # Setup checks for `doctor` and the check before a run: [(name, ok, detail or how to fix)].
    # Read-only; never shown to the agent.
    checks: Callable[[], list[tuple[str, bool, str]]] = _no_checks
    # Human-only (CLI close): (reason to refuse or None, facts for CLOSED.json). Read-only. E.g. a
    # profile refuses until its result is saved somewhere a later reset cannot delete it.
    close_check: Callable[[], tuple[str | None, dict[str, Any]]] = _no_close_check
    finding_policy: FindingPolicy | None = None                   # None: no report_finding tool
    exclude_dirs: tuple[str, ...] = field(default=(".git",))      # skipped by scope snapshots


def validate_items(items: Any) -> None:
    if not isinstance(items, list) or not items:
        raise ValueError("plan must be a non-empty list of items")
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("every plan item must be an object")
        iid = item.get("id")
        if not isinstance(iid, str) or not _ID.match(iid) or iid in seen:
            raise ValueError(f"plan item id {iid!r} is missing, unsafe or duplicated")
        if not isinstance(item.get("kind"), str) or not item["kind"]:
            raise ValueError(f"plan item {iid} has no kind")
        deps = item.get("depends_on", [])
        if not isinstance(deps, list) or any(d not in seen for d in deps):
            raise ValueError(f"plan item {iid} depends on an unknown or later item")
        seen.add(iid)
