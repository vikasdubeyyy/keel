"""Verify-before-done: ordered, code-only checks and the outcome decision.

The model's "done" is a claim. A Verifier runs the profile's checks for an item, in order,
stopping at the first failure. decide_outcome turns (run status, verification) into an Outcome;
nothing the model says can change it. No LLM is involved anywhere in this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol, Sequence

from agentkit.redact import redact

SUMMARY_MAX = 500


@dataclass(frozen=True)
class CheckResult:
    passed: bool
    summary: str
    pointer: str = ""  # path to saved evidence (e.g. a redacted build log), for humans


@dataclass(frozen=True)
class VerifyContext:
    workspace: str
    item: Mapping[str, Any]      # the plan entry being verified (data, from the planner)
    baseline: Mapping[str, Any]  # the recorded baseline manifest (data, recorded by a human)
    run: Callable[[list[str]], Any]  # code-chosen command runner (capture with caps and env allowlist)
    output_dir: str


class Check(Protocol):
    name: str

    def run(self, ctx: VerifyContext) -> CheckResult: ...


@dataclass(frozen=True)
class VerifyResult:
    passed: bool
    results: tuple[tuple[str, CheckResult], ...]
    failed_check: str | None


def _clean(summary: Any) -> str:
    return redact(str(summary))[:SUMMARY_MAX]


class Verifier:
    def __init__(self, checks_for: Callable[[Mapping[str, Any]], Sequence[Check]]):
        self.checks_for = checks_for

    def verify(self, ctx: VerifyContext) -> VerifyResult:
        try:
            checks = list(self.checks_for(ctx.item))
        except Exception as e:  # noqa: BLE001
            return VerifyResult(False, (("select_checks", CheckResult(False, f"raised {type(e).__name__}")),),
                                "select_checks")
        if not checks:  # nothing verified is not "verified"
            return VerifyResult(False, (("select_checks", CheckResult(False, "no checks for this item")),),
                                "select_checks")
        results: list[tuple[str, CheckResult]] = []
        for check in checks:
            name = str(getattr(check, "name", type(check).__name__))
            try:
                r = check.run(ctx)
                if not isinstance(r, CheckResult) or not isinstance(r.passed, bool):
                    r = CheckResult(False, "check returned an invalid result")
            except Exception as e:  # noqa: BLE001 - a broken check fails closed
                r = CheckResult(False, f"check raised {type(e).__name__}")
            r = CheckResult(r.passed, _clean(r.summary), r.pointer)
            results.append((name, r))
            if not r.passed:
                return VerifyResult(False, tuple(results), name)
        return VerifyResult(True, tuple(results), None)


@dataclass(frozen=True)
class Outcome:
    kind: str  # success | failed | unavailable (provider failed; not counted)   (blocked | denied: M6)
    reason: str
    run_status: str
    failed_check: str | None = None
    verify: VerifyResult | None = None


# What a fresh loop should do differently after hitting a limit. Built by code; no model text.
LIMIT_ADVICE = {"stopped_iterations": "the model-turn limit", "stopped_tool_calls": "the tool-call limit",
                "stopped_budget": "the token budget"}


def decide_outcome(run: Any, verify: Callable[[], VerifyResult]) -> Outcome:
    """run: a RunResult. verify is only called when the run finished with status "done"."""
    if run.status == "unavailable":  # the provider failed, not the model: the runner gives the attempt back
        return Outcome("unavailable", run.text or "the LLM provider failed", run.status)
    if run.status != "done":
        reason = f"run ended with status {run.status}; not verified"
        if run.status in LIMIT_ADVICE:
            reason += (f". It reached {LIMIT_ADVICE[run.status]} before finishing: explore less, act on what "
                       "you have found and finish sooner")
        return Outcome("failed", reason, run.status)
    try:
        v = verify()
        if not isinstance(v, VerifyResult):
            raise TypeError("verifier returned an invalid result")
    except Exception as e:  # noqa: BLE001
        return Outcome("failed", f"verification raised {type(e).__name__}", run.status)
    if v.passed:
        return Outcome("success", "all checks passed", run.status, None, v)
    summary = dict(v.results)[v.failed_check].summary if v.failed_check else ""
    return Outcome("failed", f"check {v.failed_check} failed: {summary}", run.status, v.failed_check, v)
