"""Stuck-loop detection: pure code, no LLM. The loop feeds every executed call to observe().

Rules (thresholds from Limits):
  repeat              same action key fails with the same error fingerprint N times; reset by
                      that action succeeding or failing with a NEW fingerprint (progress)
  consecutive_errors  N failures in a row of any kind; reset by any success
  total_errors        N failures in the run
  identical_success   same action with the same result N times in the run (re-reading loops)
Failures include denials, bad arguments and unknown tools. Profiles supply normalize (what counts
as the same action), extract (which part of a result is the error) and extra scrub patterns.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable

_DEFAULT_SCRUB = (
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?",  # timestamps
    r"\b\d{1,2}:\d{2}:\d{2}(?:\.\d+)?\b",                                          # clock times
    r"\b\d+(?:\.\d+)?\s?(?:ms|s|sec|secs|seconds|min)\b",                          # durations
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b",  # UUIDs
    r"\b0x[0-9a-fA-F]+\b",
    r"\b(?=[0-9a-f]*[a-f])[0-9a-f]{8,}\b",                                          # hex ids
)


def default_normalize(tool: str, args: Any) -> str:
    return f"{tool}:{json.dumps(args, sort_keys=True, default=str)}"


def default_extract(tool: str, text: str) -> str:
    return text


@functools.lru_cache(maxsize=16)
def _scrubbers(extra: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(p) for p in extra + _DEFAULT_SCRUB)  # profile patterns first


def fingerprint(text: str, extra_scrub: tuple[str, ...]) -> str:
    for pattern in _scrubbers(tuple(extra_scrub)):
        text = pattern.sub("<v>", text)
    return hashlib.sha1(text.encode("utf-8", errors="replace")).hexdigest()[:12]


@dataclass(frozen=True)
class StuckPolicy:
    normalize: Callable[[str, Any], str] = default_normalize
    extract: Callable[[str, str], str] = default_extract
    scrub_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class StuckSignal:
    rule: str  # repeat | consecutive_errors | total_errors | identical_success
    action: str
    fingerprint: str
    count: int


def _ordinal(n: int) -> str:
    return {1: "1st", 2: "2nd", 3: "3rd"}.get(n, f"{n}th")


class StuckDetector:
    def __init__(self, policy: StuckPolicy, limits: Any):
        self.policy = policy
        self.repeat = limits.stuck_repeat
        self.max_consecutive = limits.stuck_consecutive_errors
        self.max_total = limits.stuck_total_errors
        self.max_identical = limits.stuck_identical_success
        self.failures: dict[str, tuple[str, int]] = {}  # action -> (fingerprint, count)
        self.successes: Counter[tuple[str, str]] = Counter()
        self.consecutive = 0
        self.total = 0

    def observe(self, tool: str, args: Any, text: str, is_error: bool) -> tuple[StuckSignal | None, str]:
        """Returns (signal or None, warning note or ""). May raise: the loop treats that as fatal."""
        action = self.policy.normalize(str(tool), args)
        fp = fingerprint(self.policy.extract(str(tool), text), self.policy.scrub_patterns)
        if is_error:
            self.consecutive += 1
            self.total += 1
            previous = self.failures.get(action)
            count = previous[1] + 1 if previous and previous[0] == fp else 1
            self.failures[action] = (fp, count)
            if count >= self.repeat:
                return StuckSignal("repeat", action, fp, count), ""
            if self.consecutive >= self.max_consecutive:
                return StuckSignal("consecutive_errors", action, fp, self.consecutive), ""
            if self.total >= self.max_total:
                return StuckSignal("total_errors", action, fp, self.total), ""
            if count == self.repeat - 1:
                return None, (f"this is the {_ordinal(count)} identical failure of this action; "
                              f"the run stops at {self.repeat}")
            return None, ""

        self.consecutive = 0
        self.failures.pop(action, None)
        self.successes[(action, fp)] += 1
        seen = self.successes[(action, fp)]
        if seen >= self.max_identical:
            return StuckSignal("identical_success", action, fp, seen), ""
        if seen == self.max_identical - 1:
            return None, (f"this is the {_ordinal(seen)} identical call with an identical result; "
                          f"the run stops at {self.max_identical}")
        return None, ""
