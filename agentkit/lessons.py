"""Lessons between fresh loops. Written only by code, from verifier and loop results.

The model's own text is never stored: it can carry instructions copied from file contents into
every later prompt. A lesson is built from the Outcome reason (check name and its redacted
summary, or the run status), cleaned, capped, and kept per item.
"""

from __future__ import annotations

from typing import Any

from agentkit.findings import sanitize
from agentkit.state import VERSION, StateError, atomic_write_json, read_json

MAX_PER_ITEM = 5
MAX_CHARS = 300


def lesson_from_outcome(item_id: str, attempt: int, outcome: Any) -> str:
    return f"{item_id} attempt {attempt} failed: {outcome.reason}"


def _validate(data: Any) -> None:
    ok = (isinstance(data, dict) and data.get("version") == VERSION and isinstance(data.get("items"), dict)
          and all(isinstance(v, list) and all(isinstance(s, str) for s in v) for v in data["items"].values()))
    if not ok:
        raise StateError("lessons file has an unknown format or version")


class LessonStore:
    def __init__(self, path: str):
        self.path = path

    def _load(self) -> dict[str, Any]:
        return read_json(self.path, lambda: {"version": VERSION, "items": {}}, _validate)

    def add(self, item_id: str, text: str) -> None:
        data = self._load()
        lessons = data["items"].setdefault(item_id, [])
        lessons.append(sanitize(text, MAX_CHARS))
        data["items"][item_id] = lessons[-MAX_PER_ITEM:]
        atomic_write_json(self.path, data)

    def for_item(self, item_id: str) -> str:
        return "\n".join(f"- {s}" for s in self._load()["items"].get(item_id, []))
