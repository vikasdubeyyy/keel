"""Per-item fresh loops over a profile's plan. The only writer of state, lessons and findings files.

For each item, in order: skip finished or held items; wait for dependencies; re-check a block's
release condition (up to the bounce cap); check preconditions; then up to max_attempts fresh
loops. Each loop: router.choose -> llm_factory(model) -> run_task with a per-item write scope ->
decide_outcome with the profile's verifier (no LLM). On any outcome other than success, code
rolls the item's write scope back from its own snapshot. The model never marks anything done.
"""

from __future__ import annotations

import dataclasses
import glob
import json
import os
import shutil
import socket
import time
from dataclasses import dataclass
from typing import Any, Callable

from agentkit.findings import FindingSink, FindingStore, report_finding_tool, sanitize
from agentkit.lessons import LessonStore, lesson_from_outcome
from agentkit.loop import LLM, Approver, new_run_id, run_task
from agentkit.paths import glob_match, is_inside
from agentkit.process import pid_alive
from agentkit.profile import AgentProfile
from agentkit.redact import redact
from agentkit.router import ModelRouter
from agentkit.state import StateStore, new_record
from agentkit.verify import Outcome, decide_outcome
from agentkit.workflow import Block, Workflow, validate_items

HUMAN_RELEASE = {"check": "human_release"}
EXIT = {"success": 0, "failed": 1, "denied": 4, "blocked": 3, "waiting": 3, "held": 3,
        "unavailable": 5, "not_started": 5}  # 5: the LLM provider failed; nothing was counted


@dataclass(frozen=True)
class RunPaths:
    root: str  # outside every workspace root; the agent's tools can never reach it

    @property
    def state(self) -> str:
        return os.path.join(self.root, "state.json")

    @property
    def findings(self) -> str:
        return os.path.join(self.root, "findings.json")

    @property
    def lessons(self) -> str:
        return os.path.join(self.root, "lessons.json")

    def store(self, name: str) -> str:
        """A profile's own data folder under the runs root (e.g. a baseline store)."""
        if not name or os.sep in name or "/" in name or name in (".", ".."):
            raise ValueError("store name must be a plain folder name")
        return os.path.join(self.root, name)

    @property
    def runs(self) -> str:
        return os.path.join(self.root, "runs")


@dataclass
class PlanResult:
    outcomes: dict[str, str]
    exit_code: int
    run_id: str


def release_command(item_id: str) -> str:
    return f"python main.py release-check {item_id}"


# ---------------------------------------------------------------- scope snapshot and rollback

def _scope_files(workspace: str, globs: tuple[str, ...], exclude_dirs: tuple[str, ...]) -> list[str]:
    found = []
    for folder, dirs, files in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in exclude_dirs]
        for name in files:
            full = os.path.join(folder, name)
            rel = os.path.relpath(full, workspace).replace(os.sep, "/")
            if not os.path.islink(full) and any(glob_match(g, rel) for g in globs):
                found.append(rel)
    return found


def snapshot_scope(workspace: str, globs: tuple[str, ...], exclude_dirs: tuple[str, ...], dest: str) -> list[str]:
    saved = _scope_files(workspace, globs, exclude_dirs)
    for rel in saved:
        target = os.path.join(dest, *rel.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(os.path.join(workspace, *rel.split("/")), target)
    return saved


def restore_scope(workspace: str, globs: tuple[str, ...], exclude_dirs: tuple[str, ...], dest: str,
                  saved: list[str]) -> None:
    for rel in _scope_files(workspace, globs, exclude_dirs):
        if rel not in saved:
            os.unlink(os.path.join(workspace, *rel.split("/")))
    for rel in saved:
        target = os.path.join(workspace, *rel.split("/"))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(os.path.join(dest, *rel.split("/")), target)


# ---------------------------------------------------------------- helpers

def _block_record(block: Block, item: dict[str, Any], attempts: int, bounce_cap: int) -> dict[str, Any]:
    return {"reason": block.reason, "owner": block.owner, "release_condition": dict(block.condition),
            "release_command": release_command(item["id"]), "resume": {"item": item["id"], "step": item["kind"]},
            "attempts": attempts, "bounces": 0, "bounce_cap": bounce_cap}


def _safe_check(workflow: Workflow, condition: dict[str, Any]) -> bool:
    if condition.get("check") == "human_release":
        return False  # only the CLI's release command clears these
    try:
        return workflow.release_check(condition) is True
    except Exception:  # noqa: BLE001 - a broken check keeps the block
        return False


def _check_paths(profile: AgentProfile, paths: RunPaths) -> Workflow:
    workflow = profile.workflow
    if not isinstance(workflow, Workflow):
        raise ValueError("profile has no workflow")
    if profile.path_policy is None:
        raise ValueError("profile has no path policy")
    validate_items(workflow.items)
    root = os.path.normcase(os.path.realpath(paths.root))
    if is_inside(root, profile.path_policy.roots) or any(
            os.path.normcase(r) == root for r in profile.path_policy.roots):
        raise ValueError("runs root must be outside the workspace")
    return workflow


def check_release(profile: AgentProfile, paths: RunPaths, item_id: str) -> bool:
    """For the CLI: does the item's block release now? Does not change state."""
    rec = StateStore(paths.state).load()["items"].get(item_id)
    if rec is None or rec["outcome"] != "blocked":
        return rec is not None
    return rec["released"] or _safe_check(profile.workflow, rec["block"]["release_condition"])


def release(paths: RunPaths, item_id: str) -> None:
    """Human-only (CLI): release a blocked item, whatever its condition. Attempts restart."""
    store = StateStore(paths.state)
    data = store.load()
    rec = data["items"].get(item_id)
    if rec is None or rec["outcome"] != "blocked":
        raise KeyError(item_id)
    rec["released"] = True
    store.save(data)


def reset(profile: AgentProfile, paths: RunPaths, item_id: str, note: str, *,
          clock: Callable[[], float] = time.time) -> None:
    """Human-only (CLI): send an item back to pending. The profile's reset hook puts its files
    back first; if it refuses (ValueError), nothing changes. The note becomes a lesson, so the
    next fresh loop for this item sees the reviewer's reason."""
    workflow = _check_paths(profile, paths)
    items = {i["id"]: i for i in workflow.items}
    if item_id not in items:
        raise KeyError(item_id)
    if not isinstance(note, str) or not note.strip():
        raise ValueError("a reset needs a note saying why")
    store = StateStore(paths.state)
    data = store.load()
    rec = data["items"].get(item_id)
    if rec is not None and rec["hold"] and rec["hold"]["hold_until"] > clock():
        raise ValueError(f"{item_id} is held by a running run")
    after = [i["id"] for i in workflow.items if item_id in i.get("depends_on", [])
             and data["items"].get(i["id"], {}).get("outcome") == "success"]
    if after:
        raise ValueError(f"reset {', '.join(after)} first; they were built on {item_id}")
    item = items[item_id]
    if workflow.reset is not None:
        workflow.reset(item)
    elif tuple(workflow.write_scope(item)):
        raise ValueError("this profile cannot put an item's files back, so it cannot reset items")
    data = store.load()
    data["items"][item_id] = new_record()
    store.save(data)
    LessonStore(paths.lessons).add(item_id, f"Human review: {note.strip()}")


def unhold(paths: RunPaths, item_id: str, *, clock: Callable[[], float] = time.time,
           alive: Callable[[object], bool] = pid_alive, host: Callable[[], str] = socket.gethostname) -> None:
    """Human-only (CLI): clear the hold of a run that died without cleaning up (its terminal was
    closed). Only when code can see that run's process is gone on this machine; a hold without a
    process (older Keel), from another machine, or whose process may be alive is refused, because
    two runs working on one item would overwrite each other. The killed attempt stays counted."""
    store = StateStore(paths.state)
    data = store.load()
    rec = data["items"].get(item_id)
    if rec is None:
        raise KeyError(item_id)
    hold = rec["hold"]
    if not hold or hold["hold_until"] <= clock():
        raise ValueError(f"{item_id} is not held")
    until = time.strftime("%H:%M", time.localtime(hold["hold_until"]))
    if "pid" not in hold:
        raise ValueError(f"{item_id} is held by run {hold['held_by']}, which did not record its process; "
                         f"wait until {until}")
    if hold["host"] != host():
        raise ValueError(f"{item_id} is held by run {hold['held_by']} on {hold['host']}; unhold it there, "
                         f"or wait until {until}")
    if alive(hold["pid"]):
        raise ValueError(f"run {hold['held_by']} (process {hold['pid']}) is still running; let it finish "
                         "or stop it first")
    rec["hold"] = None
    store.save(data)


RUN_AGAIN = "Then run again: python main.py"


def last_closed(paths: RunPaths) -> str | None:
    """The newest archive left by close(), if any."""
    found = sorted(glob.glob(glob.escape(paths.root) + "-closed-*"))
    return found[-1] if found else None


def close(profile: AgentProfile, paths: RunPaths, note: str, *,
          clock: Callable[[], float] = time.time) -> str:
    """Human-only: archive a finished run so Keel stops judging a repo it has handed over. Every
    item must have succeeded, nothing may be held, and the profile's close_check must agree. The
    workspace is never touched. Returns the archive folder; raises ValueError to refuse."""
    workflow = _check_paths(profile, paths)
    if not os.path.isfile(paths.state):
        raise ValueError("no active run to close")
    items = StateStore(paths.state).load()["items"]
    unfinished = [i["id"] for i in workflow.items if items.get(i["id"], {}).get("outcome") != "success"]
    if unfinished:
        raise ValueError(f"not finished; these items have not succeeded: {', '.join(unfinished)}")
    now = clock()
    held = [iid for iid, rec in items.items() if rec.get("hold") and rec["hold"]["hold_until"] > now]
    if held:
        raise ValueError(f"a run is still working on: {', '.join(held)}")
    try:
        problem, info = workflow.close_check()
    except Exception as e:  # noqa: BLE001 - fail closed: not closed
        raise ValueError(f"close check raised {type(e).__name__}; not closed") from None
    if problem:
        raise ValueError(f"not closed: {problem}")
    unverified = [f["id"] for f in FindingStore(paths.findings).load()["findings"] if f["status"] == "unverified"]
    stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(now))
    archive = f"{paths.root}-closed-{stamp}"
    n = 1
    while os.path.exists(archive):
        n += 1
        archive = f"{paths.root}-closed-{stamp}-{n}"
    os.rename(paths.root, archive)
    record = {k: v for k, v in dict(info).items() if isinstance(k, str)}
    record.update({"closed_at": stamp, "note": note, "items": [i["id"] for i in workflow.items],
                   "unverified_findings": unverified})
    with open(os.path.join(archive, "CLOSED.json"), "w", encoding="utf-8") as f:
        json.dump(record, f, indent=2)
    return archive


def next_steps(profile: AgentProfile, paths: RunPaths, clock: Callable[[], float] = time.time) -> list[str]:
    """What the human should do next, from stored state only (no checks run, nothing changed).
    Profile hints explain its own block conditions; the kernel covers human_release, stopped
    re-checks, unverified findings and "run again"."""
    workflow = _check_paths(profile, paths)
    items = StateStore(paths.state).load()["items"]
    if not items:
        closed = last_closed(paths) if not os.path.exists(paths.state) else None
        if closed:
            return [f"No active run: the last one was closed ({closed}). To start a new one: python main.py"]
        return ["Run the agent: python main.py"]
    steps: list[str] = []
    runnable = False
    for item in workflow.items:
        iid = item["id"]
        rec = items.get(iid)
        if rec is not None and rec["outcome"] == "success":
            try:
                hint = workflow.success_hint(item)
            except Exception:  # noqa: BLE001 - a broken hint only loses a reminder
                hint = None
            if isinstance(hint, str) and hint and hint not in steps:
                steps.append(hint)
            continue
        hold = rec["hold"] if rec is not None else None
        if hold and hold["hold_until"] > clock():
            until = time.strftime("%H:%M", time.localtime(hold["hold_until"]))
            steps.append(f"{iid}: held by run {hold['held_by']} until {until}. If no run is working on it any "
                         f"more (its terminal was closed): python main.py unhold {iid}")
            continue
        if rec is not None and rec["outcome"] == "pending" and rec["reason"].startswith("not counted:"):
            steps.append(sanitize(f"{iid}: last attempt {rec['reason']}. Fix the cause (API key, model name, "
                                  "network) or wait for the provider", 500))
            runnable = True
            continue
        if rec is None or rec["outcome"] != "blocked" or rec["released"]:
            runnable = True
            continue
        block = rec["block"]
        if block["release_condition"].get("check") == "human_release":
            where = os.path.join(paths.runs, *rec["last_run"].split("/")) + "-after" if rec["last_run"] else paths.runs
            step = (f"{iid}: {block['reason']}. Look at what it wrote ({where}), then retry: "
                    f"python main.py release {iid} -- or start it over with a lesson: "
                    f"python main.py reset {iid} --note 'why'")
        else:
            try:
                hint = workflow.hint(item, block)
            except Exception:  # noqa: BLE001 - a broken hint falls back to the plain reason
                hint = None
            step = hint if isinstance(hint, str) and hint else f"{iid}: {block['reason']}. Check: {block['release_command']}"
            if block["bounces"] >= block["bounce_cap"]:
                step += f" (automatic re-checks stopped; afterwards: python main.py release {iid})"
            else:
                runnable = True
        if step not in steps:
            steps.append(step)
    if not steps and not runnable:
        steps.append("All items succeeded.")
    unverified = sum(1 for f in FindingStore(paths.findings).load()["findings"] if f["status"] == "unverified")
    if unverified:
        steps.append(f"{unverified} unverified finding(s): python main.py findings list")
    if runnable or any("release" in s or "unhold" in s for s in steps):
        steps.append(RUN_AGAIN)
    return steps


# ---------------------------------------------------------------- the runner

class _Run:
    def __init__(self, profile: AgentProfile, llm_factory: Callable[[str], LLM], router: ModelRouter,
                 paths: RunPaths, approver: Approver | None, clock: Callable[[], float],
                 progress: Callable[[str], None] | None = None):
        self.profile, self.llm_factory, self.router, self.paths = profile, llm_factory, router, paths
        self.approver, self.clock, self.progress = approver, clock, progress
        self.workflow: Workflow = profile.workflow
        self.limits = profile.limits
        self.store = StateStore(paths.state)
        self.lessons = LessonStore(paths.lessons)
        self.findings = FindingStore(paths.findings)
        self.run_id = new_run_id()
        self.workspace = profile.path_policy.roots[0]  # type: ignore[union-attr]

    def say(self, line: str, indent: str = "") -> None:
        """Progress for the human. Lines are built here from ids, counts, check names and block
        reasons, never from model text; cleaned anyway. A broken callback never stops the run."""
        if self.progress is None:
            return
        try:
            self.progress(indent + sanitize(redact(line, self.profile.redact_patterns), 300))
        except Exception:  # noqa: BLE001
            pass

    def _block(self, item: dict[str, Any], block: Block, attempts: int, **changes: Any) -> str:
        self._update(item["id"], outcome="blocked", reason=block.reason,
                     block=_block_record(block, item, attempts, self.limits.bounce_cap), **changes)
        self.say(f"{item['id']}: blocked: {block.reason}")
        return "blocked"

    # state helpers: always re-load, change one record, save
    def _update(self, item_id: str, **changes: Any) -> dict[str, Any]:
        data = self.store.load()
        rec = data["items"].setdefault(item_id, new_record())
        rec.update(changes)
        self.store.save(data)
        return rec

    def _record(self, item_id: str) -> dict[str, Any]:
        return self.store.load()["items"].get(item_id) or new_record()

    def item(self, item: dict[str, Any], done: dict[str, str]) -> str:
        iid = item["id"]
        rec = self._record(iid)
        if rec["outcome"] == "success":
            return "success"
        if any(done.get(d) != "success" and self._record(d)["outcome"] != "success"
               for d in item.get("depends_on", [])):
            return "waiting"
        hold = rec["hold"]
        if hold and hold["held_by"] != self.run_id and hold["hold_until"] > self.clock():
            return "held"
        if rec["outcome"] == "blocked":
            if not self._released(iid, rec):
                return "blocked"
            rec = self._update(iid, outcome="pending", block=None, released=False, attempts=0, reason="")

        try:
            block = self.workflow.precondition(item)
        except Exception as e:  # noqa: BLE001 - fail closed: a human looks
            block = Block(f"precondition check raised {type(e).__name__}", "human", dict(HUMAN_RELEASE))
        if block is not None:
            return self._block(item, block, rec["attempts"], hold=None)

        self._update(iid, hold={"held_by": self.run_id, "hold_until": self.clock() + self.limits.hold_seconds,
                                "pid": os.getpid(), "host": socket.gethostname()})
        try:
            return self._attempts(item)
        finally:
            self._update(iid, hold=None)

    def _released(self, iid: str, rec: dict[str, Any]) -> bool:
        if rec["released"]:
            return True
        block = rec["block"]
        if block["bounces"] >= block["bounce_cap"]:
            return False  # stopped re-checking; only `release` (a human) frees it now
        if _safe_check(self.workflow, block["release_condition"]):
            return True
        self._update(iid, block=dict(block, bounces=block["bounces"] + 1))
        return False

    def _workspace_block(self, item: dict[str, Any]) -> Block | None:
        try:
            return self.workflow.workspace_check(item)
        except Exception as e:  # noqa: BLE001 - fail closed: a human looks
            return Block(f"workspace check raised {type(e).__name__}", "human", dict(HUMAN_RELEASE))

    def _attempts(self, item: dict[str, Any]) -> str:
        iid = item["id"]
        while self._record(iid)["attempts"] < self.limits.max_attempts:
            block = self._workspace_block(item)
            if block is not None:
                return self._block(item, block, self._record(iid)["attempts"])
            attempt = self._record(iid)["attempts"] + 1
            self._update(iid, attempts=attempt)
            outcome = self._attempt(item, attempt)
            if outcome.kind == "unavailable":  # the provider failed: give the attempt back, no lesson
                reason = f"not counted: {outcome.reason}"
                self._update(iid, attempts=attempt - 1, outcome="pending", reason=reason, failed_check=None)
                self.say(f"{iid}: attempt {attempt} {reason}")
                return "unavailable"
            self._update(iid, outcome=outcome.kind, reason=outcome.reason, failed_check=outcome.failed_check)
            where = f" at {outcome.failed_check}" if outcome.kind != "success" and outcome.failed_check else ""
            self.say(f"{iid}: attempt {attempt} {outcome.kind}{where}")
            if outcome.kind in ("success", "denied"):
                return outcome.kind
            self.lessons.add(iid, lesson_from_outcome(iid, attempt, outcome))
        attempts = self._record(iid)["attempts"]
        block = Block(f"attempts exhausted ({attempts} of {self.limits.max_attempts})", "human",
                      dict(HUMAN_RELEASE))
        return self._block(item, block, attempts)

    def _attempt(self, item: dict[str, Any], attempt: int) -> Outcome:
        iid = item["id"]
        tag = f"{iid}-a{attempt}"
        run_dir = os.path.join(self.paths.runs, self.run_id)
        scope = tuple(self.workflow.write_scope(item))
        excl = tuple(self.workflow.exclude_dirs)
        snap = os.path.join(run_dir, f"{tag}-before")
        saved = snapshot_scope(self.workspace, scope, excl, snap)
        self._update(iid, last_run=f"{self.run_id}/{tag}")
        outcome = Outcome("failed", "attempt did not finish", "error")
        try:
            try:
                model = self.router.choose(item["kind"], {"item": iid, "attempt": attempt})
                llm = self.llm_factory(model)
                self.say(f"{iid}: attempt {attempt} of {self.limits.max_attempts} ({model})")
            except Exception as e:  # noqa: BLE001
                outcome = Outcome("failed", f"model selection failed with {type(e).__name__}", "error")
                return outcome
            profile, sink = self._item_profile(scope)
            known = self.findings.known_text()
            task = self.workflow.task_text(item)
            if known:
                task += "\n\n## Known findings (already reported; do not report them again)\n" + known
            log_path = os.path.join(run_dir, f"{tag}.jsonl")
            run = run_task(llm, profile, task, log_path, lessons=self.lessons.for_item(iid),
                           approver=self.approver, on_tool=lambda line: self.say(f"{iid}: {line}", "    "))
            recorded = list(sink.records) if sink is not None else []
            if recorded:
                self.findings.add_run(recorded, run_id=self.run_id, item_id=iid, log=log_path)
            verify_dir = os.path.join(run_dir, f"{tag}-verify")
            outcome = decide_outcome(run, lambda: self.workflow.verify(item, verify_dir, [dict(r) for r in recorded]))
            if outcome.kind == "success":
                try:
                    self.workflow.on_success(item)
                except Exception as e:  # noqa: BLE001
                    outcome = Outcome("failed", f"post-success step raised {type(e).__name__}", run.status)
            elif outcome.kind == "failed" and run.missed_approvals:
                outcome = Outcome("denied", f"{run.missed_approvals} call(s) needed approval that was not "
                                  f"given; {outcome.reason}", run.status, outcome.failed_check, outcome.verify)
            return outcome
        finally:
            if outcome.kind != "success":
                try:  # keep what the attempt wrote, for a human; never read back by the runner
                    snapshot_scope(self.workspace, scope, excl, os.path.join(run_dir, f"{tag}-after"))
                except OSError:
                    pass
                restore_scope(self.workspace, scope, excl, snap, saved)

    def _item_profile(self, scope: tuple[str, ...]) -> tuple[AgentProfile, FindingSink | None]:
        base = self.profile
        policy = dataclasses.replace(base.path_policy, write_allow=scope)  # type: ignore[arg-type]
        tools = {k: v for k, v in base.tools.items() if v.access != "record"}
        sink = None
        if self.workflow.finding_policy is not None:
            sink = FindingSink(self.workflow.finding_policy, self.workspace)
            tools["report_finding"] = report_finding_tool(sink)
        return dataclasses.replace(base, path_policy=policy, tools=tools, allow_record=sink is not None), sink


def run_plan(profile: AgentProfile, llm_factory: Callable[[str], LLM], router: ModelRouter, paths: RunPaths,
             *, approver: Approver | None = None, clock: Callable[[], float] = time.time,
             progress: Callable[[str], None] | None = None) -> PlanResult:
    workflow = _check_paths(profile, paths)
    run = _Run(profile, llm_factory, router, paths, approver, clock, progress)
    outcomes: dict[str, str] = {}
    for item in workflow.items:
        if "unavailable" in outcomes.values():  # the provider is likely down for every item
            outcomes[item["id"]] = "not_started"
            continue
        outcomes[item["id"]] = run.item(item, outcomes)
    codes = [EXIT.get(o, 1) for o in outcomes.values()]
    exit_code = 5 if 5 in codes else 1 if 1 in codes else 4 if 4 in codes else 3 if 3 in codes else 0
    return PlanResult(outcomes, exit_code, run.run_id)
