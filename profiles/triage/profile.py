"""Read-only CI-failure triager: the second profile, built only from kernel parts.

It reads one CI log and the repo, and reports where the failure comes from as findings
(file, line, category, description). It has no write tools and no commands; the path policy has
no write scope. Done is decided by code: at least one finding, every finding names a line that
exists in a repo file, and not every finding merely restates a failing test line the log's
Surefire summary already names. A human verifies findings through the CLI, as for migration.
"""

from __future__ import annotations

import hashlib
import os
import re
from typing import Any, Mapping

from agentkit.findings import FindingPolicy
from agentkit.paths import PathPolicy, is_inside
from agentkit.profile import AgentProfile, Limits
from agentkit.tools import BUILTIN_TOOLS, SEARCH_TOOLS
from agentkit.verify import CheckResult, VerifyResult
from agentkit.workflow import Block, Workflow

CATEGORIES = ("test_failure", "compile_error", "flaky_test", "dependency", "infrastructure",
              "configuration", "unknown")
NO_READ = (".git/**",)
LOG_READ_MAX_BYTES = 8 * 1024 * 1024
# A Surefire summary entry: "[ERROR]   FooTest.method:48 ...", "[ERROR]   Run 1: Foo$Inner.m:7 ...".
# It always names the test's own failing line: where the failure shows, not why. Stack frames are
# not read on purpose, because a frame can be the cause (an exception thrown in production code).
SUMMARY_ENTRY = re.compile(r"^\[ERROR\]\s+(?:Run \d+:\s+)?([A-Za-z_]\w*)(?:\$[\w$]*)?\.[\w$]+:(\d+)", re.M)

SYSTEM_PROMPT = """You triage one failed CI run. You can only read files; you cannot change anything.

Read the CI log first, then the source files it points to; search_text finds a class, method or
error message when you do not know its file. Find the root cause, not the first
error line. For each cause, call report_finding with the repo file and line where it comes from,
one category, and a short description. Report at most a few findings. When you are finished,
reply with a one-paragraph summary and no tool calls. Code checks your findings."""


def symptom_lines(log_text: str) -> set[tuple[str, int]]:
    """(test file name, line) for every Surefire summary entry in the log."""
    return {(m.group(1) + ".java", int(m.group(2))) for m in SUMMARY_ENTRY.finditer(log_text)}


def _read_log(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return f.read(LOG_READ_MAX_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return ""  # no summary to compare with: the other checks still decide


def item_id_for(log_path: str) -> str:
    """Same log content, same item: a log that was already triaged is not triaged again."""
    try:
        with open(log_path, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()[:12]
    except OSError:
        digest = "missing"
    return f"triage-{digest}"


class TriageHooks:
    def __init__(self, repo: str, policy: PathPolicy):
        self.repo, self.policy = repo, policy

    def task_text(self, item: Mapping[str, Any]) -> str:
        return (f"CI log: {item['log']}\n\nTriage this failed CI run in the repository at {self.repo}. "
                "Report each root cause with report_finding.")

    def precondition(self, item: Mapping[str, Any]) -> Block | None:
        log = item["log"]
        if not os.path.isfile(log):
            return Block("CI log not found", "human", {"check": "log_present", "path": log})
        return None

    def checks(self, log: str) -> list[tuple[str, bool, str]]:
        ok = os.path.isfile(log)
        return [("CI log", ok, log if ok else "not found: pass the CI log with --task-file <path>")]

    def release_check(self, condition: Mapping[str, Any]) -> bool:
        return condition.get("check") == "log_present" and os.path.isfile(str(condition.get("path")))

    def verify(self, item: Mapping[str, Any], output_dir: str, findings: list[dict[str, Any]]) -> VerifyResult:
        result = self._check(findings)
        if result.passed:
            result = self._beyond_symptoms(findings, _read_log(item["log"]))
        return VerifyResult(result.passed, (("findings", result),), None if result.passed else "findings")

    def _check(self, findings: list[dict[str, Any]]) -> CheckResult:
        if not findings:
            return CheckResult(False, "no finding was reported; report the root cause with report_finding")
        for f in findings:
            path = os.path.realpath(os.path.join(self.repo, *f["file"].split("/")))
            if not is_inside(os.path.normcase(path), (self.policy.roots[0],)) or not os.path.isfile(path):
                return CheckResult(False, f"{f['file']} is not a file in the repository")
            with open(path, "rb") as fh:
                lines = fh.read().count(b"\n") + 1
            if f["line"] > lines:
                return CheckResult(False, f"{f['file']} has {lines} lines; line {f['line']} does not exist")
        return CheckResult(True, f"{len(findings)} finding(s), all pointing at existing lines")

    def _beyond_symptoms(self, findings: list[dict[str, Any]], log_text: str) -> CheckResult:
        symptoms = symptom_lines(log_text)
        at = [(os.path.basename(f["file"]), f["line"]) for f in findings]
        if all(a in symptoms for a in at):  # findings are never empty here
            named = ", ".join(f"{name}:{line}" for name, line in sorted(set(at)))
            return CheckResult(False, f"every finding ({named}) is a failing test line the log already names; "
                                      "that is where the failure shows, not why. Read the code those tests call "
                                      "and report the line that causes it")
        return CheckResult(True, f"{len(findings)} finding(s), all pointing at existing lines, "
                                 "not only at failing test lines")


def build_profile(repo: str, log_path: str | None, *, limits: Limits | None = None) -> AgentProfile:
    repo = os.path.realpath(repo)
    log = os.path.realpath(log_path) if log_path else os.path.join(repo, ".no-log-given")
    roots = (repo,) if is_inside(os.path.normcase(log), (os.path.normcase(repo),)) else (repo, os.path.dirname(log))
    policy = PathPolicy(roots=roots, no_read=NO_READ)  # write_allow None: no writes anywhere
    hooks = TriageHooks(repo, policy)
    workflow = Workflow(
        items=[{"id": item_id_for(log), "kind": "triage", "log": log}],
        task_text=hooks.task_text,
        write_scope=lambda item: (),
        verify=hooks.verify,
        precondition=hooks.precondition,
        release_check=hooks.release_check,
        finding_policy=FindingPolicy(categories=CATEGORIES),
        checks=lambda: hooks.checks(log),
    )
    return AgentProfile(name="triage", system_prompt=SYSTEM_PROMPT, tools={**BUILTIN_TOOLS, **SEARCH_TOOLS},
                        limits=limits or Limits(max_iterations=25, max_tool_calls=25),
                        path_policy=policy, workflow=workflow)
