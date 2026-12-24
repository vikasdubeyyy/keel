"""Command line entry point.

    python main.py --profile migration --repo ./sandbox --task-file ./sandbox/PLAN.md [--unattended]
    python main.py --profile triage --repo <repo> --task-file <ci.log> --unattended
    python main.py [--repo ./sandbox] status | findings list|verify|reject | release-check | release
    python main.py [--repo ./sandbox] unhold <item>   (a run that died left its hold)
    python main.py [--repo ./sandbox] reset <item> --note 'why'
    python main.py lock|unlock <characterize item | test path>
    python main.py [--repo ./sandbox] baseline record | lock <test> | status

Exit codes for run: 0 every item succeeded, 1 an item failed, 3 blocked or waiting,
4 denied (an approval was needed), 2 usage or configuration error.
Needs AGENT_MODEL and, for a hosted backend, its API key or KEEL_API_KEY (environment or .env).
Human-only commands (findings verify/reject, release, unhold, reset, baseline lock) have no agent tool.
"""

from __future__ import annotations

import argparse
import dataclasses
import getpass
import os
import re
import sys
from typing import Any, Callable, Mapping

from agentkit.approve import console_approver
from agentkit.findings import FindingStore, render
from agentkit.paths import classify_path, is_inside
from agentkit.router import RouterError, static_router_from_env
from agentkit.runner import close, last_closed, RunPaths, check_release, next_steps, release, reset, run_plan, unhold
from agentkit.state import StateError, StateStore

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_REPO = os.path.join(HERE, "sandbox")
DOTENV = os.path.join(HERE, ".env")  # git-ignored: the API key (adapter only) and SETTINGS below
SETTINGS = ("AGENT_MODEL", "KEEL_LLM", "KEEL_LLM_MIN_INTERVAL", "KEEL_OLLAMA_URL", "KEEL_OLLAMA_CTX", "KEEL_MVN", "KEEL_JACOCO_AGENT", "KEEL_JACOCO_CLI")  # non-secret only


def load_settings(dotenv: str) -> dict[str, str]:
    """Allowlisted, non-secret settings from .env. The API key is never read here: it stays with the
    adapter's own loader and never enters the environment that child processes could inherit."""
    out: dict[str, str] = {}
    if not os.path.isfile(dotenv):
        return out
    with open(dotenv, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line.startswith("export "):
                line = line[len("export "):].strip()
            name, sep, value = line.partition("=")
            if sep and name.strip() in SETTINGS:
                value = value.strip().strip('"').strip("'")
                if value:
                    out[name.strip()] = value
    return out


def approvals_line(interactive: bool) -> str:
    if interactive:
        return ("Approvals: the gate decides almost everything itself; you are asked (y/N) only for "
                "commands outside the allowlist.")
    return "Unattended: anything that would need your approval is denied."


# A builder takes (repo, paths, task_file or None, env, interactive) and returns an AgentProfile.
def _migration(repo: str, paths: RunPaths, task_file: str | None, env: Mapping[str, str], interactive: bool):
    from profiles.migration.workflow import build_profile
    store = paths.store("baseline")
    if task_file is None and os.path.isfile(os.path.join(repo, "PLAN.md")):
        task_file = os.path.join(repo, "PLAN.md")  # the default: the repo's own plan prose
    profile = build_profile(repo, store, env=env, interactive=interactive)
    prose = _task_prose(task_file, profile)  # PLAN.md: must pass the agent's own read policy
    return build_profile(repo, store, task_prose=prose, env=env, interactive=interactive) if prose else profile


def _triage(repo: str, paths: RunPaths, task_file: str | None, env: Mapping[str, str], interactive: bool):
    from profiles.triage.profile import build_profile
    if task_file and not os.path.isfile(task_file):
        raise UsageError("task file (the CI log) not found")
    return build_profile(repo, task_file)  # the CI log; read only by the agent, through the gate


PROFILES: dict[str, Callable[..., Any]] = {"migration": _migration, "triage": _triage}


def with_key_redaction(profile: Any, key: str) -> Any:
    """The key never reaches a child process (env allowlist); redact it anyway if it ever shows up."""
    return dataclasses.replace(profile, redact_patterns=profile.redact_patterns + (re.escape(key),))


class UsageError(Exception):
    pass


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="main.py")
    p.add_argument("--profile", default="migration")
    p.add_argument("--repo", default=DEFAULT_REPO)
    p.add_argument("--runs-root", help="state, findings and logs; default runs/<profile>-<repo name>")
    p.add_argument("--task-file")
    p.add_argument("--unattended", action="store_true", help="every 'ask' becomes 'deny'")
    sub = p.add_subparsers(dest="command")
    sub.add_parser("run")
    sub.add_parser("status")
    sub.add_parser("doctor", help="check the setup and say how to fix each problem")
    sub.add_parser("review", help="list characterization tests waiting for your review and lock")
    so = sub.add_parser("start-over", help="archive runs, reset the repo to the baseline tag, record a new baseline")
    so.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    f = sub.add_parser("findings")
    fs = f.add_subparsers(dest="action", required=True)
    fs.add_parser("list")
    for name in ("verify", "reject"):
        a = fs.add_parser(name)
        a.add_argument("id")
        a.add_argument("--note", default="")
    for name in ("release-check", "release"):
        sub.add_parser(name).add_argument("item")
    sub.add_parser("unhold", help="clear the hold of a run that died (its process must be gone)").add_argument("item")
    sub.add_parser("lock", help="lock a reviewed characterization test (item id or path)").add_argument("target")
    sub.add_parser("unlock", help="take back a lock given in error (item id or path)").add_argument("target")
    c = sub.add_parser("close", help="archive a finished run; Keel stops checking the repo against it")
    c.add_argument("--note", default="")
    r = sub.add_parser("reset", help="put an item's files back to baseline and set it to pending")
    r.add_argument("item")
    r.add_argument("--note", required=True, help="why; the next attempt sees it as a lesson")
    b = sub.add_parser("baseline")
    bs = b.add_subparsers(dest="action", required=True)
    bs.add_parser("record")
    bs.add_parser("status")
    bs.add_parser("lock").add_argument("test")
    return p


def _paths(args: argparse.Namespace, repo: str) -> RunPaths:
    root = args.runs_root or os.path.join(HERE, "runs", f"{args.profile}-{os.path.basename(repo)}")
    root = os.path.realpath(root)
    if is_inside(os.path.normcase(root), (os.path.normcase(repo),)) or os.path.normcase(root) == os.path.normcase(repo):
        raise UsageError("runs root must be outside the repo")
    return RunPaths(root)


def _task_prose(task_file: str | None, profile: Any) -> str:
    if not task_file:
        return ""
    # A path typed by a human is relative to their current folder, not to the workspace root.
    verdict = classify_path(os.path.abspath(task_file), profile.path_policy, "read")
    if verdict.kind != "ok":
        raise UsageError(f"task file is not readable by the agent's policy ({verdict.reason})")
    if not os.path.isfile(verdict.real):
        raise UsageError(f"task file not found: {task_file}")
    with open(verdict.real, encoding="utf-8") as f:
        return f.read()


def setup_checks(profile: Any, env: Mapping[str, str], dotenv: str) -> list[tuple[str, bool, str]]:
    """Everything a run needs, checked at once. The key's value is never returned."""
    from agentkit import llm
    try:
        model = static_router_from_env(env).choose("doctor", {})
        out = [("model", True, model)]
    except RouterError:
        out = [("model", False, "set AGENT_MODEL to the model name (see README), in this terminal or in .env")]
    try:
        backend = llm.backend_from_env(env)
        out.append(("LLM backend", True, backend.name))
        out += list(backend.checks(env, dotenv))
    except Exception as e:  # noqa: BLE001 - a broken backend is a setup problem, not a crash
        detail = str(e) if isinstance(e, llm.LLMConfigError) else f"raised {type(e).__name__}"
        out.append(("LLM backend", False, detail))
    try:
        out += list(profile.workflow.checks())
    except Exception as e:  # noqa: BLE001
        out.append(("profile checks", False, f"raised {type(e).__name__}"))
    return out


def _print_checks(checks: list[tuple[str, bool, str]]) -> None:
    for name, ok, detail in checks:
        print(f"  {'OK ' if ok else 'FIX'}  {name:<14} {detail}")


def _cmd_start_over(args, repo, paths) -> int:
    """Human-only. Shows what will be discarded and asks; the default answer is no."""
    if args.profile != "migration":
        raise UsageError("start-over belongs to the migration profile")
    from profiles.migration import baseline as bl
    from profiles.migration import startover
    try:
        plan = startover.plan_start_over(repo)
    except bl.BaselineError as e:
        raise UsageError(str(e)) from None
    print(f"This will:\n  1. move {paths.root} to an archive folder (state, lessons, findings, logs kept there)")
    print(f"  2. reset {repo} to the baseline tag, discarding {len(plan['changes'])} change(s):")
    for line in plan["changes"][:15]:
        print(f"       {line}")
    if len(plan["changes"]) > 15:
        print(f"       ... and {len(plan['changes']) - 15} more")
    print("  3. record a new baseline (runs the build once)")
    if not args.yes:
        try:
            answer = input("Type y to continue: ")
        except EOFError:
            answer = ""
        if answer.strip().lower() != "y":
            print("Cancelled; nothing changed.")
            return 1
    try:
        archived = startover.start_over(repo, paths.root)
    except bl.BaselineError as e:
        raise UsageError(str(e)) from None
    print(f"Done. Old runs: {archived or 'none'}. Next: {command_prefix(args)}")
    return 0


def _cmd_review(args, repo, paths, env) -> int:
    if args.profile != "migration":
        raise UsageError("review belongs to the migration profile")
    from profiles.migration.workflow import MigrationHooks, load_plan
    hooks = MigrationHooks(repo, paths.store("baseline"), items=load_plan())
    entries = hooks.review(StateStore(paths.state).load()["items"])
    if not entries:
        print("Nothing to review: no characterization test is waiting for a lock.")
        return 0
    print("Read each test. Lock it if it pins real behaviour; otherwise reset it with your reason.\n")
    for e in entries:
        print(f"{e['file']} ({e['tests']} tests)")
        print(f"   test shape: {'OK' if e['shape_ok'] else 'PROBLEM'} - {e['shape']}")
        print(f"   lock:  {command_prefix(args)} lock {e['item']}")
        print(f"   reset: {command_prefix(args)} reset {e['item']} --note 'why'\n")
    return 0


def _cmd_doctor(args, repo, paths, env, dotenv) -> int:
    checks = setup_checks(PROFILES[args.profile](repo, paths, args.task_file, env, False), env, dotenv)
    print("Setup:")
    _print_checks(checks)
    return 0 if all(ok for _, ok, _ in checks) else 1


def _cmd_run(args, repo, paths, env, dotenv) -> int:
    from agentkit import llm
    interactive = not args.unattended
    profile = PROFILES[args.profile](repo, paths, args.task_file, env, interactive)
    checks = setup_checks(profile, env, dotenv)
    if not all(ok for _, ok, _ in checks):
        print("Not started; fix these first (no model call was made):")
        _print_checks([c for c in checks if not c[1]])
        print(f"Check again with: {command_prefix(args)} doctor")
        return 2
    router = static_router_from_env(env)
    try:
        factory, secrets = llm.backend_from_env(env).connect(env, dotenv)
    except llm.LLMConfigError as e:
        raise UsageError(str(e)) from None
    for secret in secrets:
        profile = with_key_redaction(profile, secret)
    print(approvals_line(interactive))
    result = run_plan(profile, factory, router, paths, approver=console_approver if interactive else None,
                      progress=lambda line: print(line, flush=True))
    print("--- summary")
    for iid, outcome in result.outcomes.items():
        print(f"{iid}: {outcome}")
    _print_next_steps(profile, paths, command_prefix(args))
    return result.exit_code


def _print_next_steps(profile: Any, paths: RunPaths, prefix: str) -> None:
    print("\nNext steps:")
    for n, step in enumerate(next_steps(profile, paths), 1):
        print(f"  {n}. {_with_prefix(step, prefix)}")


_PLAIN = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-./:\\")


def _quote(value: str) -> str:
    """PowerShell-safe: single quotes (a quote inside is doubled) unless the value is plain."""
    return value if value and set(value) <= _PLAIN else "'" + value.replace("'", "''") + "'"


def command_prefix(args: Any) -> str:
    """`python main.py` plus the flags of this invocation, so every printed command acts on the
    same profile, repo, task file and runs folder."""
    parts = ["python main.py"]
    if args.profile != "migration":
        parts += ["--profile", _quote(args.profile)]
    if os.path.realpath(args.repo) != os.path.realpath(DEFAULT_REPO):
        parts += ["--repo", _quote(args.repo)]
    if args.task_file:
        parts += ["--task-file", _quote(args.task_file)]
    if args.runs_root:
        parts += ["--runs-root", _quote(args.runs_root)]
    return " ".join(parts)


def _with_prefix(text: str, prefix: str) -> str:
    return text.replace("python main.py", prefix)


def _attempts(n: int) -> str:
    return f"{n} attempt" + ("" if n == 1 else "s")


def _cmd_status(args, repo, paths, env) -> int:
    from agentkit.findings import sanitize
    profile = PROFILES[args.profile](repo, paths, args.task_file, env, False)
    state = StateStore(paths.state).load()["items"]
    groups: dict[str, list[str]] = {"Done": [], "Needs you": [], "Runs next": [], "Waiting": []}
    width = max(len(i["id"]) for i in profile.workflow.items)
    for item in profile.workflow.items:
        iid, rec = item["id"], state.get(item["id"])
        deps = [d for d in item.get("depends_on", []) if state.get(d, {}).get("outcome") != "success"]
        if rec is not None and rec["outcome"] == "success":
            groups["Done"].append(f"{iid:<{width}}  success  {_attempts(rec['attempts'])}")
        elif rec is not None and rec["outcome"] == "blocked" and not rec["released"]:
            reason = sanitize(rec["block"]["reason"], 90)
            groups["Needs you"].append(f"{iid:<{width}}  blocked  {_attempts(rec['attempts'])}  {reason}")
        elif deps:
            groups["Waiting"].append(f"{iid:<{width}}  waiting for {', '.join(deps)}")
        else:
            note = "released" if rec is not None and rec["released"] else rec["outcome"] if rec else "not started"
            groups["Runs next"].append(f"{iid:<{width}}  {note}")
    for title, rows in groups.items():
        if rows:
            print(f"{title} ({len(rows)}):")
            for row in rows:
                print(f"  {row}")
    _print_next_steps(profile, paths, command_prefix(args))
    return 0


def _cmd_findings(args, paths) -> int:
    store = FindingStore(paths.findings)
    if args.action == "list":
        text = render(store.load()["findings"])
        print(text or "no findings")
        return 0
    status = "verified" if args.action == "verify" else "rejected"
    try:
        store.decide(args.id, status, args.note, getpass.getuser())
    except KeyError:
        print(f"no finding {args.id}", file=sys.stderr)
        return 1
    print(f"{args.id}: {status}")
    return 0


def _test_files(paths: RunPaths, target: str) -> tuple[list[str], str | None]:
    """(test paths, characterize item id or None) for a characterize item id or a test path."""
    from profiles.migration import baseline as bl
    from profiles.migration.workflow import load_plan
    if not os.path.isfile(os.path.join(paths.store("baseline"), bl.MANIFEST)):
        raise UsageError("baseline not recorded: python main.py baseline record")
    items = {i["id"]: i for i in load_plan()}
    if target in items:
        item = items[target]
        if item["kind"] != "characterize":
            raise UsageError(f"{target} is not a characterize item; name its characterize item instead")
        return [p for p in item["write_allow"] if p.startswith(bl.TEST_ROOT) and p.endswith(".java")], target
    rel = target.replace(os.sep, "/")
    writer = next((i["id"] for i in items.values() if i["kind"] == "characterize" and rel in i["write_allow"]), None)
    return [rel], writer


def _unlock(repo: str, paths: RunPaths, target: str, prefix: str = "python main.py") -> None:
    """Human-only: take back a lock. Refused once a migrate item that relied on it succeeded."""
    from profiles.migration import baseline as bl
    from profiles.migration.workflow import load_plan
    rels, writer = _test_files(paths, target)
    state = StateStore(paths.state).load()["items"]
    for item in load_plan():
        if set(rels) & set(item["requires_locked"]) and state.get(item["id"], {}).get("outcome") == "success":
            raise UsageError(f"{item['id']} already succeeded relying on this lock; reset it first")
    for rel in rels:
        try:
            bl.unlock_test(paths.store("baseline"), rel)
        except bl.BaselineError as e:
            raise UsageError(str(e)) from None
        print(f"unlocked {rel}")
    if writer:
        print(f"next: {prefix} reset {writer} --note 'why'")


def _lock(repo: str, paths: RunPaths, target: str) -> None:
    """Human-only: lock a reviewed characterization test, named by its characterize item or path."""
    from profiles.migration import baseline as bl
    rels, _ = _test_files(paths, target)
    for rel in rels:
        try:
            bl.lock_test(paths.store("baseline"), repo, rel)
        except bl.BaselineError as e:
            raise UsageError(str(e)) from None
        except FileNotFoundError:
            raise UsageError(f"{rel} does not exist (has its characterize item succeeded?)") from None
        print(f"locked {rel}")


def _cmd_baseline(args, repo, paths) -> int:
    if args.profile != "migration":
        raise UsageError("baseline commands belong to the migration profile")
    from profiles.migration import baseline as bl
    if args.action == "record":
        manifest = bl.record_baseline(repo, paths.store("baseline"))
        print(f"baseline recorded: {manifest['test_count']} tests at {manifest['commit'][:12]}")
    elif args.action == "lock":
        _lock(repo, paths, args.test)
    else:
        m = bl.load(paths.store("baseline"))
        print(f"commit {m['commit'][:12]}, {m['test_count']} tests, locked: {sorted(m['locked']) or 'none'}")
    return 0


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None, dotenv: str = DOTENV) -> int:
    settings = load_settings(dotenv)
    if env is None:  # a real run: the build check reads KEEL_* from os.environ
        for name, value in settings.items():
            os.environ.setdefault(name, value)
        env = os.environ
    else:
        env = {**settings, **env}
    args = _parser().parse_args(argv)
    try:
        if args.profile not in PROFILES:
            raise UsageError(f"unknown profile {args.profile!r}; known: {', '.join(PROFILES)}")
        repo = os.path.realpath(args.repo)
        paths = _paths(args, repo)
        command = args.command or "run"
        if command == "run":
            return _cmd_run(args, repo, paths, env, dotenv)
        if command == "start-over":
            return _cmd_start_over(args, repo, paths)
        if command == "review":
            return _cmd_review(args, repo, paths, env)
        if command == "doctor":
            return _cmd_doctor(args, repo, paths, env, dotenv)
        if command == "status":
            return _cmd_status(args, repo, paths, env)
        if command == "findings":
            return _cmd_findings(args, paths)
        if command in ("lock", "unlock"):
            if args.profile != "migration":
                raise UsageError(f"{command} belongs to the migration profile")
            closed = last_closed(paths) if not os.path.isdir(paths.root) else None
            if closed:
                raise UsageError(f"no active run (the last one was closed: {closed}); nothing to {command}")
            if command == "lock":
                _lock(repo, paths, args.target)
            else:
                _unlock(repo, paths, args.target, command_prefix(args))
            return 0
        if command == "baseline":
            return _cmd_baseline(args, repo, paths)
        if command == "release":
            try:
                release(paths, args.item)
            except KeyError:
                print(f"{args.item} is not blocked", file=sys.stderr)
                return 1
            print(f"{args.item} released; it resumes on the next run")
            return 0
        if command == "unhold":
            try:
                unhold(paths, args.item)
            except KeyError:
                print(f"{args.item} has no record in this run", file=sys.stderr)
                return 1
            except ValueError as e:
                print(f"error: {e}", file=sys.stderr)
                return 1
            print(f"{args.item}: hold cleared; it resumes on the next run")
            return 0
        if command == "reset":
            profile = PROFILES[args.profile](repo, paths, args.task_file, env, False)
            try:
                reset(profile, paths, args.item, args.note)
            except KeyError:
                print(f"{args.item} is not in the plan", file=sys.stderr)
                return 1
            print(f"{args.item} reset to pending; your note is a lesson for its next attempt")
            return 0
        if command == "close":
            profile = PROFILES[args.profile](repo, paths, args.task_file, env, False)
            archive = close(profile, paths, args.note)
            print(f"Run closed and archived: {archive}")
            print("Keel no longer checks the repo against that run; later changes are ordinary commits.")
            args.runs_root = archive
            print(f"Its findings stay readable: {command_prefix(args)} findings list")
            return 0
        if command == "release-check":
            profile = PROFILES[args.profile](repo, paths, None, env, False)
            ok = check_release(profile, paths, args.item)
            print(f"{args.item}: {'released' if ok else 'still blocked'}")
            return 0 if ok else 1
        raise UsageError(f"unknown command {command}")
    except UsageError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except (StateError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
