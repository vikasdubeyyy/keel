"""Run state: one JSON file per profile and workspace, written only by the runner and the CLI.

Writes are atomic (temp file in the same folder, then os.replace) and validated first. A file
that cannot be read, is malformed or has an unknown version stops the run: it is never reset,
because silently starting over would re-run finished items or forget blocks.
"""

from __future__ import annotations

import json
import os
import tempfile
from typing import Any, Callable

VERSION = 1
OUTCOMES = ("pending", "success", "failed", "blocked", "denied")
RECORD_KEYS = {"outcome", "attempts", "reason", "failed_check", "last_run", "block", "hold", "released"}
BLOCK_KEYS = {"reason", "owner", "release_condition", "release_command", "resume", "attempts", "bounces",
              "bounce_cap"}
HOLD_KEYS = {"held_by", "hold_until"}
HOLD_PROCESS_KEYS = {"pid", "host"}  # optional, together: which process set the hold (for unhold)


class StateError(Exception):
    pass


def atomic_write_json(path: str, data: Any) -> None:
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: str, default: Callable[[], Any], validate: Callable[[Any], None]) -> Any:
    if not os.path.exists(path):
        return default()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise StateError(f"cannot read {os.path.basename(path)}: {type(e).__name__}") from None
    validate(data)
    return data


def is_count(value: Any) -> bool:
    return type(value) is int and value >= 0


def new_record() -> dict[str, Any]:
    return {"outcome": "pending", "attempts": 0, "reason": "", "failed_check": None, "last_run": None,
            "block": None, "hold": None, "released": False}


def _valid_block(block: Any) -> bool:
    return (isinstance(block, dict) and set(block) == BLOCK_KEYS
            and all(isinstance(block[k], str) for k in ("reason", "owner", "release_command"))
            and isinstance(block["release_condition"], dict)
            and isinstance(block["release_condition"].get("check"), str)
            and isinstance(block["resume"], dict)
            and all(is_count(block[k]) for k in ("attempts", "bounces", "bounce_cap")))


def _valid_hold(hold: Any) -> bool:
    if not isinstance(hold, dict) or set(hold) not in (HOLD_KEYS, HOLD_KEYS | HOLD_PROCESS_KEYS):
        return False
    process_ok = "pid" not in hold or (type(hold["pid"]) is int and isinstance(hold["host"], str))
    return isinstance(hold["held_by"], str) and type(hold["hold_until"]) in (int, float) and process_ok


def _validate(data: Any) -> None:
    if not isinstance(data, dict) or data.get("version") != VERSION or not isinstance(data.get("items"), dict):
        raise StateError("state file has an unknown format or version")
    for item_id, rec in data["items"].items():
        if not isinstance(rec, dict) or set(rec) != RECORD_KEYS:
            raise StateError(f"state record {item_id!r} has unexpected fields")
        ok = (rec["outcome"] in OUTCOMES and is_count(rec["attempts"]) and isinstance(rec["reason"], str)
              and isinstance(rec["released"], bool)
              and (rec["block"] is None or _valid_block(rec["block"]))
              and (rec["hold"] is None or _valid_hold(rec["hold"]))
              and (rec["outcome"] == "blocked") == (rec["block"] is not None))
        if not ok:
            raise StateError(f"state record {item_id!r} is invalid")


class StateStore:
    def __init__(self, path: str):
        self.path = path

    def load(self) -> dict[str, Any]:
        return read_json(self.path, lambda: {"version": VERSION, "items": {}}, _validate)

    def save(self, data: dict[str, Any]) -> None:
        _validate(data)
        atomic_write_json(self.path, data)
