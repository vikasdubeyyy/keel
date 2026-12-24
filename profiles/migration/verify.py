"""Migration done-checks (rule 8), in order. Code only, no LLM.

Item (plan entry) fields used here:
  id, kind ("characterize" | "migrate"), class_file, coverage_class, write_allow[],
  call_site_files[], rewrites[[pattern, replacement], ...], old_markers[], new_markers[]
ctx.baseline = {"store_dir": ..., "manifest": ...} recorded by a human (see baseline.py).
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

from agentkit.paths import glob_match
from agentkit.redact import redact
from agentkit.verify import CheckResult, VerifyContext, Verifier
from profiles.migration import baseline as bl
from profiles.migration import maven

FORBIDDEN = ("pom.xml", ".mvn/**", "PLAN.md", ".gitignore")
MAX_LISTED = 10


def _listed(paths: set[str] | list[str]) -> str:
    items = sorted(paths)
    more = f" (+{len(items) - MAX_LISTED} more)" if len(items) > MAX_LISTED else ""
    return ", ".join(items[:MAX_LISTED]) + more


def _listed_in_order(items: list[str]) -> str:
    more = f" (+{len(items) - MAX_LISTED} more)" if len(items) > MAX_LISTED else ""
    return ", ".join(items[:MAX_LISTED]) + more


def changed_files(workspace: str, manifest: dict[str, Any]) -> set[str]:
    ref = {k: v for k, v in bl.reference(manifest).items() if v is not None}
    cur = bl.snapshot(workspace)
    return {p for p in set(ref) | set(cur) if ref.get(p) != cur.get(p)}


def _read(path: str) -> str:
    with open(path, "rb") as f:
        return bl.normalized(f.read()).decode("utf-8", errors="replace")


class DiffScope:
    name = "diff_scope"

    def run(self, ctx: VerifyContext) -> CheckResult:
        item, manifest = ctx.item, ctx.baseline["manifest"]
        changed = changed_files(ctx.workspace, manifest)
        forbidden = {p for p in changed if any(glob_match(g, p) for g in FORBIDDEN)}
        if forbidden:
            return CheckResult(False, f"build or task files changed: {_listed(forbidden)}")
        outside = {p for p in changed if not any(glob_match(g, p) for g in item["write_allow"])}
        if outside:
            return CheckResult(False, f"files changed outside this item's scope: {_listed(outside)}")
        if item["kind"] == "characterize":
            main = {p for p in changed if p.startswith("src/main/")}
            if main:
                return CheckResult(False, f"characterization must not change production code: {_listed(main)}")
        if not changed:
            return CheckResult(False, "nothing changed")
        return CheckResult(True, f"{len(changed)} file(s) changed, all in scope")


class ApiMigrated:
    name = "api_migrated"

    def run(self, ctx: VerifyContext) -> CheckResult:
        item = ctx.item
        path = os.path.join(ctx.workspace, *item["class_file"].split("/"))
        if not os.path.isfile(path):
            return CheckResult(False, f"{item['class_file']} is missing")
        code = maven.strip_java(_read(path))
        old = [m for m in item["old_markers"] if m in code]
        if old:
            return CheckResult(False, f"old API still referenced: {', '.join(old)}")
        new = [m for m in item["new_markers"] if m not in code]
        if new:
            return CheckResult(False, f"new API not used: {', '.join(new)}")
        return CheckResult(True, "old API gone, new API present")


class BuildAndTests:
    name = "build_and_tests"

    def run(self, ctx: VerifyContext) -> CheckResult:
        try:
            tools = maven.resolve_tools()
        except maven.ToolMissing as e:
            return CheckResult(False, f"build tools not found: {e}")
        before = bl.snapshot(ctx.workspace)
        build = bl.run_build(ctx.workspace, ctx.output_dir, tools, run=ctx.run)
        pointer = os.path.join(ctx.output_dir, f"build-{ctx.item['id']}.txt")
        os.makedirs(ctx.output_dir, exist_ok=True)
        with open(pointer, "w", encoding="utf-8") as f:
            f.write(redact(build["log"]))
        with open(os.path.join(ctx.output_dir, "coverage.json"), "w", encoding="utf-8") as f:
            json.dump(build["coverage"], f)

        after = bl.snapshot(ctx.workspace)
        tampered = {p for p in set(before) | set(after) if before.get(p) != after.get(p)}
        if tampered:
            return CheckResult(False, f"files changed during the build: {_listed(tampered)}", pointer)
        if build["timed_out"]:
            return CheckResult(False, "build timed out", pointer)
        r = build["reports"]
        if build["exit_code"] != 0 or r["failures"] or r["errors"]:
            return CheckResult(False, f"build failed (exit {build['exit_code']}, {r['failures']} failures, "
                                      f"{r['errors']} errors)", pointer)
        if r["skipped"]:
            return CheckResult(False, f"{r['skipped']} test(s) skipped", pointer)
        need = bl.required_test_count(ctx.baseline["manifest"])
        if r["tests"] < need:
            return CheckResult(False, f"{r['tests']} tests ran; at least {need} required", pointer)
        return CheckResult(True, f"build green, {r['tests']} tests", pointer)


_STRING = re.compile(r'"(?:\\.|[^"\\\n])*"')
_SUPPRESS = re.compile(r'^\s*@SuppressWarnings\("deprecation"\)\s*$')


def _squash_code(segment: str) -> str:
    segment = re.sub(r"\s+", " ", segment)
    return re.sub(r" (?=\W)|(?<=\W) ", "", segment)  # a space only survives between two words


def _squash(code: str) -> str:
    """Formatting-insensitive form of Java code. String literals are kept VERBATIM, so changing
    a test argument such as " " to "" is still a difference."""
    out, pos = [], 0
    for m in _STRING.finditer(code):
        out.append(_squash_code(code[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(_squash_code(code[pos:]))
    return "".join(out).strip()


def canonical(source: str) -> tuple[frozenset[str], str]:
    imports, body = set(), []
    for line in source.split("\n"):
        stripped = line.strip()
        if _SUPPRESS.match(line):
            continue
        if stripped.startswith("import ") and stripped.endswith(";"):
            imports.add(re.sub(r"\s+", " ", stripped))
            continue
        body.append(line)
    return frozenset(imports), _squash("\n".join(body))


def apply_rewrites(source: str, rewrites: list[list[str]]) -> str:
    for pattern, replacement in rewrites:
        source = re.sub(pattern, replacement, source)
    return source


class LockedTests:
    name = "locked_tests"

    def run(self, ctx: VerifyContext) -> CheckResult:
        item, store, manifest = ctx.item, ctx.baseline["store_dir"], ctx.baseline["manifest"]
        call_sites = set(item.get("call_site_files", []))
        for rel in list(manifest["test_files"]) + sorted(manifest["locked"]):
            path = os.path.join(ctx.workspace, *rel.split("/"))
            if not os.path.isfile(path):
                return CheckResult(False, f"locked test deleted: {rel}")
            # A call site of THIS item is checked against its stored copy plus the mapped rewrites,
            # even if it was accepted earlier; every other accepted file must not change at all.
            if rel in manifest["accepted"] and rel not in call_sites:
                if bl.file_hash(path) != manifest["accepted"][rel]:
                    return CheckResult(False, f"accepted test changed: {rel}")
                continue
            current, original = _read(path), _read(bl.stored_copy(store, rel, manifest))
            if rel in call_sites:
                expected = apply_rewrites(original, item.get("rewrites", []))
                if canonical(current) != canonical(expected):
                    return CheckResult(False, f"{rel} changed beyond the mapped call sites")
            elif current != original:
                return CheckResult(False, f"locked test changed: {rel}")

        tests = disabled = 0
        for rel in bl.snapshot(ctx.workspace):
            if rel.startswith(bl.TEST_ROOT) and rel.endswith(".java"):
                t, d = bl.count_tests(_read(os.path.join(ctx.workspace, *rel.split("/"))))
                tests, disabled = tests + t, disabled + d
        need = bl.required_test_count(manifest)
        if disabled:
            return CheckResult(False, f"{disabled} @Disabled annotation(s) in test sources")
        if tests < need:
            return CheckResult(False, f"{tests} @Test methods in sources; at least {need} required")
        ran = maven.read_surefire(ctx.workspace)["tests"]
        if ran < need:
            return CheckResult(False, f"{ran} tests ran; at least {need} required")
        return CheckResult(True, f"locked tests intact, {tests} tests")


class TestShape:
    """A characterization test may use only the class's public API.

    Reflection on private fields, or naming the old API's types, makes a test that passes today
    and breaks after a correct migration, so it must never be locked. Tokens are searched in
    real code only (comments and string literals removed). The item's test_allow patterns are
    removed first, written against that stripped code (a string literal becomes one space): they
    cover old-API uses the migrate item's rewrites will map later, such as a public constructor
    that takes an OldClient. Each match is replaced by a space, so removal cannot join tokens."""
    __test__ = False  # not a test case, despite the name
    name = "test_shape"

    def run(self, ctx: VerifyContext) -> CheckResult:
        item = ctx.item
        forbid = item.get("test_forbid", [])
        if not forbid:
            return CheckResult(True, "no test-shape rules for this item")
        problems = []
        for rel in item["write_allow"]:
            path = os.path.join(ctx.workspace, *rel.split("/"))
            if not (rel.startswith(bl.TEST_ROOT) and rel.endswith(".java")) or not os.path.isfile(path):
                continue
            code = maven.strip_java(_read(path))
            for pattern in item.get("test_allow", []):
                code = re.sub(pattern, maven._blank, code)
            # Line numbers and token names only: the agent's code never goes into the summary,
            # which becomes a lesson in later prompts.
            hits = [f"line {n}: {', '.join(t for t in forbid if t in line)}"
                    for n, line in enumerate(code.split("\n"), 1) if any(t in line for t in forbid)]
            if hits:
                problems.append(f"{rel} {_listed_in_order(hits)}")
        if problems:
            hint = item.get("test_allow_hint", "")
            return CheckResult(False, "characterization tests must use only the public API of the class "
                                      "(no reflection, no old-API types): " + "; ".join(problems)
                               + (f". Allowed here only: {hint}" if hint else ""))
        return CheckResult(True, "tests use only the public API")


def _counts_ok(data: Any) -> bool:
    """Every value is [covered, missed] with non-negative ints (bool excluded)."""
    return isinstance(data, dict) and all(
        isinstance(v, list) and len(v) == 2
        and all(type(n) is int and n >= 0 for n in v) for v in data.values())


class Coverage:
    """Rule 8 'coverage not lower' = uncovered lines do not go up, for the item's class and in total.

    Not a percentage: a correct migration often shortens covered code, which lowers the
    percentage while adding no untested code. The percentage is reported for information only.
    """
    name = "coverage"

    def run(self, ctx: VerifyContext) -> CheckResult:
        path = os.path.join(ctx.output_dir, "coverage.json")
        if not os.path.isfile(path):
            return CheckResult(False, "no coverage data from the build")
        with open(path, encoding="utf-8") as f:
            now = json.load(f)
        base = ctx.baseline["manifest"]["coverage"]
        if not now:
            return CheckResult(False, "coverage could not be measured")
        if not _counts_ok(now) or not _counts_ok(base):
            return CheckResult(False, "coverage data is malformed")
        cls = ctx.item["coverage_class"]
        if cls not in now:
            return CheckResult(False, f"no coverage data for {cls}")
        covered, missed = now[cls]
        if cls in base and missed > base[cls][1]:
            return CheckResult(False, f"coverage of {cls} dropped: {missed} uncovered lines, "
                                      f"baseline {base[cls][1]}")
        total_now = sum(v[1] for v in now.values())
        total_base = sum(v[1] for v in base.values())
        if total_now > total_base:
            return CheckResult(False, f"total coverage dropped: {total_now} uncovered lines, baseline {total_base}")
        return CheckResult(True, f"{cls}: {missed} uncovered lines (baseline "
                                 f"{base[cls][1] if cls in base else 'n/a'}); lines {covered}/{covered + missed}")


def checks_for(item: dict[str, Any]) -> list:
    if item["kind"] == "characterize":
        return [DiffScope(), TestShape(), BuildAndTests(), LockedTests(), Coverage()]
    if item["kind"] == "migrate":
        return [DiffScope(), ApiMigrated(), BuildAndTests(), LockedTests(), Coverage()]
    return []  # unknown kind: Verifier treats "no checks" as not verified


VERIFIER = Verifier(checks_for)
