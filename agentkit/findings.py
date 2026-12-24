"""Findings: problems the agent saw outside its task. Structured, unverified, human-decided.

The agent reports through one tool (access "record"). The tool only appends to an in-memory
sink for the current run; the runner saves the sink afterwards. The file must pass
classify_path(read) in preflight. Category comes from the profile's fixed list. Descriptions are
redacted, stripped of control characters and capped. Later runs see only file, line, category and
status, never the description. Only a human changes status, through the CLI.
"""

from __future__ import annotations

import os
import time
import unicodedata
from dataclasses import dataclass
from typing import Any

from agentkit.redact import redact
from agentkit.state import VERSION, StateError, atomic_write_json, is_count, read_json
from agentkit.tools import Tool, ToolResult, error

MAX_LINE = 100_000
STATUSES = ("unverified", "verified", "rejected")
NOTE_MAX = 500
FIELD_MAX = 200
KEYS = {"id", "file", "line", "category", "description", "status", "run_id", "item", "log",
        "reported_at", "note", "decided_by", "decided_at"}


@dataclass(frozen=True)
class FindingPolicy:
    categories: tuple[str, ...]
    max_per_run: int = 5
    max_description: int = 500


def sanitize(text: Any, cap: int) -> str:
    """Redact, turn every control/format character (newlines, ESC, bidi overrides) into a space,
    collapse whitespace, cap."""
    text = redact(str(text))
    text = "".join(" " if unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") else c for c in text)
    return " ".join(text.split())[:cap]


class FindingSink:
    """Per-run, in memory. The tool cannot touch the findings file."""

    def __init__(self, policy: FindingPolicy, workspace: str):
        self.policy = policy
        self.workspace = workspace
        self.records: list[dict[str, Any]] = []

    def add(self, file: str, line: Any, category: str, description: str) -> ToolResult:
        if category not in self.policy.categories:
            return error(f"category must be one of: {', '.join(self.policy.categories)}")
        if type(line) is not int or not 1 <= line <= MAX_LINE:
            return error(f"line must be an integer from 1 to {MAX_LINE}")
        rel = os.path.relpath(file, self.workspace).replace(os.sep, "/")
        if rel.startswith(".."):
            return error("file must be inside the workspace")
        if any((r["file"], r["line"], r["category"]) == (rel, line, category) for r in self.records):
            return ToolResult("already reported in this run; not recorded again")
        if len(self.records) >= self.policy.max_per_run:
            return error(f"finding limit of {self.policy.max_per_run} per run reached; not recorded")
        self.records.append({"file": rel, "line": line, "category": category,
                             "description": sanitize(description, self.policy.max_description)})
        return ToolResult("recorded as an unverified finding; a human will review it. Do not fix it.")


def report_finding_tool(sink: FindingSink) -> Tool:
    def fn(file: str, line: Any, category: str, description: str) -> ToolResult:
        return sink.add(file, line, category, description)

    return Tool(
        name="report_finding",
        fn=fn,
        description=("Report a problem you noticed that is OUTSIDE your task. Never fix it yourself. "
                     f"category: one of {', '.join(sink.policy.categories)}."),
        parameters={"type": "object", "properties": {
            "file": {"type": "string"}, "line": {"type": "integer"},
            "category": {"type": "string"}, "description": {"type": "string"}},
            "required": ["file", "line", "category", "description"]},
        access="record",
        path_arg="file",
    )


def _validate(data: Any) -> None:
    if not isinstance(data, dict) or data.get("version") != VERSION or not isinstance(data.get("findings"), list):
        raise StateError("findings file has an unknown format or version")
    for f in data["findings"]:
        ok = (isinstance(f, dict) and set(f) == KEYS and f["status"] in STATUSES and is_count(f["line"])
              and all(isinstance(f[k], str) for k in KEYS - {"line"}))
        if not ok:
            raise StateError("findings file holds an invalid record")


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


class FindingStore:
    def __init__(self, path: str):
        self.path = path

    def load(self) -> dict[str, Any]:
        return read_json(self.path, lambda: {"version": VERSION, "findings": []}, _validate)

    def add_run(self, records: list[dict[str, Any]], *, run_id: str, item_id: str, log: str) -> list[str]:
        if not records:
            return []
        data = self.load()
        seen = {(f["file"], f["line"], f["category"]) for f in data["findings"]}
        ids = []
        for r in records:
            key = (r["file"], r["line"], r["category"])
            if key in seen:
                continue
            seen.add(key)
            fid = f"F{len(data['findings']) + 1}"
            data["findings"].append({
                "id": fid, "file": r["file"], "line": r["line"], "category": r["category"],
                "description": r["description"], "status": "unverified", "run_id": run_id,
                "item": item_id, "log": log, "reported_at": _now(), "note": "", "decided_by": "",
                "decided_at": ""})
            ids.append(fid)
        _validate(data)
        atomic_write_json(self.path, data)
        return ids

    def decide(self, fid: str, status: str, note: str, who: str) -> None:
        """Human-only (CLI). Changes status, note, decided_by and decided_at; nothing else."""
        if status not in ("verified", "rejected"):
            raise ValueError("status must be verified or rejected")
        data = self.load()
        for f in data["findings"]:
            if f["id"] == fid:
                f.update(status=status, note=sanitize(note, NOTE_MAX), decided_by=sanitize(who, FIELD_MAX),
                         decided_at=_now())
                atomic_write_json(self.path, data)
                return
        raise KeyError(fid)

    def known_text(self) -> str:
        """For later prompts: structured fields only, never the description."""
        return "\n".join(f"- {f['file']}:{f['line']} [{f['category']}] {f['status']}"
                         for f in self.load()["findings"])


def _plain(value: Any, cap: int = FIELD_MAX) -> str:
    """One terminal-safe field: control characters escaped, length cut."""
    text = str(value)
    out = "".join(c if unicodedata.category(c) not in ("Cc", "Cf", "Zl", "Zp")
                  else c.encode("unicode_escape").decode("ascii") for c in text)
    return out if len(out) <= cap else out[:cap] + "..."


def render(findings: list[dict[str, Any]]) -> str:
    return "\n".join(
        f"{_plain(f['id'], 12)} {_plain(f['status'], 12)} {_plain(f['file'])}:{_plain(f['line'], 8)} "
        f"[{_plain(f['category'], 40)}] {_plain(f['description'], 500)}"
        + (f" | note: {_plain(f['note'], NOTE_MAX)} ({_plain(f['decided_by'], 60)})" if f["note"] else "")
        for f in findings)
