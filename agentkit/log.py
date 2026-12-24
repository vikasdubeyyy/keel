"""JSONL run log: one object per iteration plus a final run_end line.

Never logs full tool output: only length and a short preview of already-redacted text.
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any

PREVIEW_CHARS = 300


def preview(text: str, limit: int = PREVIEW_CHARS) -> str:
    return text if len(text) <= limit else text[:limit]


def input_ref(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """A fingerprint of what the model was shown, without storing it."""
    blob = json.dumps(messages, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return {"count": len(messages), "sha1": hashlib.sha1(blob).hexdigest()[:12]}


class RunLog:
    def __init__(self, path: str, run_id: str):
        self.path = path
        self.run_id = run_id
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, exist_ok=True)

    def _write(self, obj: dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=False, default=str)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def iteration(self, iteration: int, ref: dict[str, Any], reply: dict[str, Any],
                  tools: list[dict[str, Any]]) -> None:
        self._write({"event": "iteration", "run_id": self.run_id, "iteration": iteration,
                     "input_ref": ref, "reply": reply, "tools": tools})

    def run_end(self, status: str, iterations: int, tool_calls: int, text: str,
                stuck: dict[str, Any] | None = None) -> None:
        self._write({"event": "run_end", "run_id": self.run_id, "status": status,
                     "iterations": iterations, "tool_calls": tool_calls, "text": preview(text),
                     "stuck": stuck})
