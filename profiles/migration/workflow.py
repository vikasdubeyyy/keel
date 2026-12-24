"""The migration agent as one AgentProfile: policy, tools, plan items and done-checks.

Everything here is data or hooks fed into the generic runner (agentkit/runner.py).
plan.json is written by a human and lives in our repo, outside the workspace: the agent can
neither read nor change it. PLAN.md (prose, in the workspace, write-protected) is what the agent
reads for the API mapping.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable, Mapping

from agentkit.commands import child_env
from agentkit.findings import FindingPolicy
from agentkit.output import capture
from agentkit.paths import glob_match
from agentkit.profile import AgentProfile
from agentkit.tools import BUILTIN_TOOLS, COMMAND_TOOLS, WRITE_TOOLS
from agentkit.verify import VerifyContext, VerifyResult
from agentkit.workflow import Block, Workflow, validate_items
from profiles.migration import baseline as bl
from profiles.migration import maven
from profiles.migration.policy import load_policies
from profiles.migration.verify import FORBIDDEN, VERIFIER, _listed, changed_files

HERE = os.path.dirname(os.path.abspath(__file__))
PLAN_FILE = os.path.join(HERE, "plan.json")
CATEGORIES = ("bug", "out_of_scope_change_needed", "plan_unclear", "test_gap", "security")
KINDS = ("characterize", "migrate")
ITEM_KEYS = {"id", "kind", "class_file", "coverage_class", "write_allow", "call_site_files", "rewrites",
             "old_markers", "new_markers", "depends_on", "requires_locked", "test_forbid", "test_allow",
             "test_allow_hint", "rewrite_hint"}
_REL = re.compile(r"^src/[A-Za-z0-9_./-]+$")

SYSTEM_PROMPT = """You migrate one Java class at a time from com.sandbox.legacy.OldClient to the
com.sandbox.api Client API, inside a Maven project. The workspace is your only world.

Rules (code enforces all of them; breaking one just wastes your attempt):
- Change only the files your task lists. Everything else is read-only.
- Never touch pom.xml, .mvn, PLAN.md or .gitignore. Never weaken, disable or delete a test.
- Characterization tests use only the public API of the class: no reflection, no OldClient.
- Build and test with run_command ["mvn", "-o", "test"]. No other command is needed.
- If you see a problem outside your task, call report_finding. Do not fix it.
- When the work is complete, reply with a short summary and no tool calls. Code then runs the
  checks and decides whether the item is done; you cannot mark anything done."""


# ---------------------------------------------------------------- plan

def _str_list(value: Any, where: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ValueError(f"{where} must be a list of strings")
    return value


def _check_item(item: Any) -> None:
    if not isinstance(item, dict) or set(item) != ITEM_KEYS:
        raise ValueError("plan item has missing or unknown fields")
    iid = item["id"]
    if item["kind"] not in KINDS:
        raise ValueError(f"{iid}: kind must be one of {KINDS}")
    for key in ("class_file", "coverage_class"):
        if not isinstance(item[key], str) or not item[key]:
            raise ValueError(f"{iid}: {key} must be a string")
    for key in ("write_allow", "call_site_files", "old_markers", "new_markers", "depends_on", "requires_locked",
                "test_forbid"):
        _str_list(item[key], f"{iid}.{key}")
    if not isinstance(item["test_allow"], list) or not all(isinstance(p, str) for p in item["test_allow"]):
        raise ValueError(f"{iid}.test_allow must be a list of patterns")
    for pattern in item["test_allow"]:
        try:
            re.compile(pattern)
        except re.error:
            raise ValueError(f"{iid}: test_allow pattern does not compile") from None
    for key in ("test_allow_hint", "rewrite_hint"):
        hint = item[key]
        if not isinstance(hint, str) or len(hint) > 300 or any(c in hint for c in "\r\n"):
            raise ValueError(f"{iid}.{key} must be one line of at most 300 characters")
    if item["rewrites"] and not item["rewrite_hint"]:
        raise ValueError(f"{iid}: rewrites need a rewrite_hint telling the agent the exact form")
    if not item["write_allow"]:
        raise ValueError(f"{iid}: write_allow must not be empty")
    for path in item["write_allow"] + item["call_site_files"] + item["requires_locked"]:
        if not _REL.match(path) or ".." in path.split("/") or "*" in path:
            raise ValueError(f"{iid}: {path!r} must be an exact path under src/")
        if any(glob_match(g, path) for g in FORBIDDEN):
            raise ValueError(f"{iid}: {path!r} is a protected file")
    if not set(item["call_site_files"]) <= set(item["write_allow"]):
        raise ValueError(f"{iid}: call_site_files must be inside write_allow")
    if not isinstance(item["rewrites"], list):
        raise ValueError(f"{iid}: rewrites must be a list")
    for pair in item["rewrites"]:
        if not (isinstance(pair, list) and len(pair) == 2 and all(isinstance(p, str) for p in pair)):
            raise ValueError(f"{iid}: each rewrite is [pattern, replacement]")
        try:
            re.compile(pair[0])
        except re.error:
            raise ValueError(f"{iid}: rewrite pattern does not compile") from None


def load_plan(path: str = PLAN_FILE) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or set(data) != {"version", "items"} or data["version"] != 1:
        raise ValueError("plan file must be {version: 1, items: [...]}")
    for item in data["items"] if isinstance(data["items"], list) else [None]:
        _check_item(item)
    validate_items(data["items"])
    return data["items"]


# ---------------------------------------------------------------- hooks

def task_text(item: Mapping[str, Any], prose: str) -> str:
    files = "\n".join(f"- {p}" for p in item["write_allow"])
    if item["kind"] == "characterize":
        goal = (f"Write characterization tests for {item['class_file']} against the CURRENT (old) API. "
                "Pin its present behaviour, including error cases. Do not change production code. "
                "Use only the public API of the class: no reflection (getDeclaredField, setAccessible). ")
        if item["test_allow_hint"]:
            goal += ("The only allowed use of OldClient or com.sandbox.legacy is exactly this: "
                     f"{item['test_allow_hint']}. ")
        else:
            goal += "Also do not name OldClient or com.sandbox.legacy anywhere in code. "
        goal += "Code rejects anything else, because such a test would break after a correct migration."
    else:
        goal = (f"Migrate {item['class_file']} from OldClient to the new Client API, following the API "
                "mapping in PLAN.md. Keep behaviour identical.")
        if item["call_site_files"]:
            goal += (" Update only the call sites in these tests, exactly as PLAN.md maps them; "
                     "assertions must stay identical: " + ", ".join(item["call_site_files"]) + ".")
        if item["rewrite_hint"]:
            goal += (f" The exact call-site change, checked by code: {item['rewrite_hint']}. Make it in place, "
                     "on the same line: no new variables or statements, no other change to any lambda or "
                     "assertion.")
    parts = [f"Item: {item['id']} ({item['kind']})", goal, f"You may change only these files:\n{files}"]
    if prose:
        parts.append(f"## Plan\n{prose}")
    return "\n\n".join(parts)


def _review_line(rel: str, writer: str | None) -> str:
    """The human step for a test file that waits for a lock (single quotes: safe in PowerShell)."""
    if writer:
        return (f"Review {rel} (python main.py review). If it pins real behaviour: "
                f"python main.py lock {writer} -- if not: python main.py reset {writer} --note 'why'")
    return f"Review {rel}, then: python main.py lock {rel}"


class MigrationHooks:
    def __init__(self, repo: str, store_dir: str, resolve_tools: Callable[[], Any] = maven.resolve_tools,
                 items: list[dict[str, Any]] | tuple = ()):
        self.repo, self.store_dir, self.resolve_tools = repo, store_dir, resolve_tools
        self.items = list(items)

    def writer_of(self, rel: str) -> str | None:
        """The characterize item that writes this test file, if any."""
        for item in self.items:
            if item["kind"] == "characterize" and rel in item["write_allow"]:
                return item["id"]
        return None

    def review(self, state: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Characterization tests that passed and wait for a human lock, with facts code can check."""
        from profiles.migration.verify import TestShape
        manifest = self._manifest()
        if manifest is None:
            return []
        out = []
        for item in self.items:
            if item["kind"] != "characterize" or state.get(item["id"], {}).get("outcome") != "success":
                continue
            for rel in item["write_allow"]:
                path = os.path.join(self.repo, *rel.split("/"))
                if rel in manifest["locked"] or not rel.endswith(".java") or not os.path.isfile(path):
                    continue
                with open(path, encoding="utf-8", errors="replace") as f:
                    tests, _ = bl.count_tests(f.read())
                shape = TestShape().run(VerifyContext(self.repo, dict(item, write_allow=[rel]), {}, None, ""))
                out.append({"item": item["id"], "file": rel, "tests": tests,
                            "shape_ok": shape.passed, "shape": shape.summary})
        return out

    def checks(self) -> list[tuple[str, bool, str]]:
        """Setup checks for doctor / the check before a run. Read-only."""
        out = []
        missing = self._tools_missing()
        out.append(("build tools", missing is None, "mvn, java and JaCoCo found" if missing is None else
                    f"not found: {missing}. Set KEEL_MVN to mvn.cmd (or put mvn on PATH); java must be on PATH"))
        manifest = self._manifest()
        out.append(("baseline", manifest is not None,
                    f"recorded at {manifest['commit'][:12]}, {manifest['test_count']} tests" if manifest else
                    "not recorded: python main.py baseline record (on a clean sandbox at the baseline tag)"))
        if manifest is None:
            out.append(("workspace", True, "not checked (no baseline yet)"))
        else:
            scope = [p for item in self.items for p in item["write_allow"]]
            foreign = self._outside(manifest, scope)
            out.append(("workspace", not foreign, "no changes outside the plan's files" if not foreign else
                        f"changed outside the agent: {_listed(foreign)}. Undo them (an IDE folder: close "
                        "that project in the IDE and delete the folder)"))
        return out

    def close_check(self) -> tuple[str | None, dict[str, Any]]:
        """keel close: the result must be committed past the baseline tag, with nothing left
        uncommitted, so no later start-over can delete it. Read-only; git goes through the guard."""
        try:
            head = bl._git(self.repo, "rev-parse", "HEAD").strip()
            tagged = bl._git(self.repo, "rev-parse", "baseline^{commit}").strip()
            status = bl._git(self.repo, "status", "--porcelain", "--untracked-files=all")
        except bl.BaselineError as e:
            return f"cannot read the repo with git: {e}", {}
        if head == tagged:
            return ("the repo is still at the baseline tag: commit the result on a branch first "
                    "(git switch -c <branch>, git add -A, git commit)"), {}
        changes = {line[3:].strip() for line in status.splitlines() if line.strip()}
        if changes:
            return f"uncommitted changes: {_listed(changes)}. Commit them first", {}
        return None, {"result_commit": head}

    def success_hint(self, item: Mapping[str, Any]) -> str | None:
        """A characterize item can succeed while its test still waits for a human lock; say so even
        before a migrate item blocks on it. Same wording as the tests_locked hint, so it shows once."""
        manifest = self._manifest()
        if item["kind"] != "characterize" or manifest is None:
            return None
        waiting = [rel for rel in item["write_allow"] if rel.endswith(".java") and rel not in manifest["locked"]
                   and os.path.isfile(os.path.join(self.repo, *rel.split("/")))]
        return " ".join(_review_line(rel, item["id"]) for rel in waiting) or None

    def hint(self, item: Mapping[str, Any], block: Mapping[str, Any]) -> str | None:
        """One plain-language next step for a human, per block condition. Never shown to the agent."""
        check = block["release_condition"].get("check")
        if check == "tests_locked":
            # The block is re-checked only by a run, so files may have been locked since: skip those.
            paths = block["release_condition"].get("paths", [])
            manifest = self._manifest()
            waiting = [rel for rel in paths if manifest is None or rel not in manifest["locked"]]
            if paths and not waiting:
                return f"{_listed(paths)} now locked; the next run re-checks this by itself."
            return " ".join(_review_line(rel, self.writer_of(rel)) for rel in waiting) or None
        if check == "workspace_clean":
            return (f"{block['reason'].split('. ')[0]}. Undo those changes (for an IDE folder: close that project "
                    "in the IDE and delete the folder). The next run re-checks this by itself.")
        if check == "build_tools":
            return ("Maven/Java/JaCoCo not found: see python main.py doctor, then set KEEL_MVN (or put mvn on PATH). "
                    "The next run re-checks this by itself.")
        if check == "baseline_recorded":
            return "Record the baseline once: python main.py baseline record"
        return None

    def _tools_missing(self) -> str | None:
        try:
            self.resolve_tools()  # the same lookup the build check uses
        except maven.ToolMissing as e:
            return str(e)
        return None

    def _manifest(self) -> dict[str, Any] | None:
        if not os.path.isfile(os.path.join(self.store_dir, bl.MANIFEST)):
            return None
        return bl.load(self.store_dir)

    def precondition(self, item: Mapping[str, Any]) -> Block | None:
        manifest = self._manifest()
        if manifest is None:
            return Block("baseline not recorded", "human", {"check": "baseline_recorded"})
        missing = self._tools_missing()
        if missing:
            return Block(f"build tools not found: {missing}. Put mvn on PATH or set KEEL_MVN in this "
                         "terminal (and java on PATH), then run again", "human", {"check": "build_tools"})
        missing = [p for p in item["requires_locked"] if p not in manifest["locked"]]
        if missing:
            return Block(f"characterization test not reviewed and locked: {', '.join(missing)}", "human",
                         {"check": "tests_locked", "paths": list(item["requires_locked"])})
        return None

    def release_check(self, condition: Mapping[str, Any]) -> bool:
        manifest = self._manifest()
        if condition.get("check") == "build_tools":
            return self._tools_missing() is None
        if condition.get("check") == "baseline_recorded":
            return manifest is not None
        if condition.get("check") == "workspace_clean" and manifest is not None:
            scope = condition.get("scope")
            ok = isinstance(scope, list) and all(isinstance(p, str) for p in scope)
            return ok and not self._outside(manifest, scope)
        if condition.get("check") == "tests_locked" and manifest is not None:
            paths = condition.get("paths")
            return isinstance(paths, list) and all(p in manifest["locked"] for p in paths)
        return False

    def _outside(self, manifest: dict[str, Any], scope: list[str]) -> set[str]:
        return {p for p in changed_files(self.repo, manifest) if not any(glob_match(g, p) for g in scope)}

    def workspace_check(self, item: Mapping[str, Any]) -> Block | None:
        """Before each attempt: anything changed outside this item's scope was changed by someone
        else (an IDE folder, a stray edit). The attempt would fail diff_scope, so stop for a human."""
        manifest = self._manifest()
        if manifest is None:
            return None  # the precondition blocks this item already
        outside = self._outside(manifest, list(item["write_allow"]))
        if outside:
            return Block(f"workspace changed outside the agent: {_listed(outside)}. Undo these changes "
                         "(close the IDE on this repo), then run release-check", "human",
                         {"check": "workspace_clean", "scope": list(item["write_allow"])})
        return None

    def reset(self, item: Mapping[str, Any]) -> None:
        """Human reset: put the item's files back to the baseline and un-accept them. Checks every
        file before changing any. A locked test the item relies on (a migrate item's call site) goes
        back to its locked copy and stays locked; any other locked test is refused, and so are
        production files without a stored copy."""
        manifest = self._manifest()
        if manifest is None:
            raise ValueError("baseline not recorded")
        actions = []
        for rel in item["write_allow"]:
            path = os.path.join(self.repo, *rel.split("/"))
            locked = manifest["locked"].get(rel)
            if locked is not None and rel not in item["requires_locked"]:
                raise ValueError(f"{rel} is a locked test; unlock it first (python main.py unlock "
                                 f"{self.writer_of(rel) or rel}), then reset")
            if os.path.isdir(path) and not os.path.islink(path):
                raise ValueError(f"{rel} is a folder; remove it by hand")
            present = os.path.lexists(path)
            if locked is not None:
                if present and not os.path.islink(path) and bl.file_hash(path) == locked["sha256"]:
                    continue
                if not os.path.isfile(bl.stored_copy(self.store_dir, rel, manifest)):
                    raise ValueError(f"{rel} is locked but its locked copy is missing from the baseline "
                                     "store; restore it by hand")
                actions.append(("restore", rel, path))
                continue
            base = manifest["files"].get(rel)
            if base is None:
                if present:
                    actions.append(("delete", rel, path))
            elif present and bl.file_hash(path) == base:
                continue
            elif rel in manifest["test_files"]:
                actions.append(("restore", rel, path))
            else:
                raise ValueError(f"{rel} differs from the baseline and has no stored copy; restore it by hand "
                                 f"(git checkout baseline -- {rel}), then reset again")
        for kind, rel, path in actions:
            if kind == "delete":
                os.unlink(path)
            else:
                if os.path.islink(path):
                    os.unlink(path)
                bl._copy_normalized(bl.stored_copy(self.store_dir, rel, manifest), path)
        bl.unaccept_files(self.store_dir, list(item["write_allow"]))

    def verify(self, item: Mapping[str, Any], output_dir: str, findings: list | None = None) -> VerifyResult:
        """findings are not part of migration's done-checks (they are out-of-scope reports)."""
        def run(argv: list[str]):
            return capture(argv, self.repo, child_env(()), bl.BUILD_TIMEOUT_S, bl.BUILD_MAX_BYTES)
        ctx = VerifyContext(self.repo, item, {"store_dir": self.store_dir, "manifest": bl.load(self.store_dir)},
                            run, output_dir)
        return VERIFIER.verify(ctx)

    def on_success(self, item: Mapping[str, Any]) -> None:
        """Verified items stop counting as out-of-scope changes for later items."""
        changed = changed_files(self.repo, bl.load(self.store_dir))
        bl.accept_files(self.store_dir, self.repo, sorted(changed))


def build_profile(repo: str, store_dir: str, *, plan: list[dict[str, Any]] | None = None, task_prose: str = "",
                  env: Mapping[str, str] | None = None, interactive: bool = False) -> AgentProfile:
    paths, commands, unlisted = load_policies(repo, env=env)
    items = load_plan() if plan is None else plan
    for item in items:
        _check_item(item)
    validate_items(items)
    hooks = MigrationHooks(paths.roots[0], store_dir, items=items)
    workflow = Workflow(
        items=items,
        task_text=lambda item: task_text(item, task_prose),
        write_scope=lambda item: tuple(item["write_allow"]),
        verify=hooks.verify,
        precondition=hooks.precondition,
        release_check=hooks.release_check,
        on_success=hooks.on_success,
        workspace_check=hooks.workspace_check,
        reset=hooks.reset,
        hint=hooks.hint,
        success_hint=hooks.success_hint,
        close_check=hooks.close_check,
        checks=hooks.checks,
        finding_policy=FindingPolicy(categories=CATEGORIES),
        exclude_dirs=(".git", "target"),
    )
    return AgentProfile(
        name="migration", system_prompt=SYSTEM_PROMPT,
        tools={**BUILTIN_TOOLS, **WRITE_TOOLS, **COMMAND_TOOLS},
        path_policy=paths, command_policy=commands, interactive=interactive,
        on_unlisted_command=unlisted, stuck=maven.STUCK_POLICY, workflow=workflow)
