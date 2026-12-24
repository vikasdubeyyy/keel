"""Baseline snapshot, recorded ONCE by a human before any agent run, stored outside the workspace.

After recording, the verifier trusts only this manifest, never the repo's .git or the tag: untrusted
test code runs during builds and could rewrite .git. Line endings are normalised (CRLF -> LF) for
hashing and comparison, so "unchanged" means unchanged modulo line endings.

Store layout (store_dir, outside the workspace):
  manifest.json      commit, file hashes, test count, coverage, locked tests, accepted files
  tests/<path>       copies of the baseline test sources
  locked/<path>      copies of human-locked characterization tests
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from typing import Any, Callable

from agentkit.commands import child_env
from agentkit.output import capture
from profiles.migration import maven

EXCLUDED_TOP = {"target", ".git"}
TEST_ROOT = "src/test/"
MANIFEST = "manifest.json"
BUILD_TIMEOUT_S = 600
BUILD_MAX_BYTES = 5_000_000


class BaselineError(Exception):
    pass


def normalized(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def file_hash(path: str) -> str:
    if os.path.islink(path):
        return "symlink:" + os.readlink(path)
    with open(path, "rb") as f:
        return hashlib.sha256(normalized(f.read())).hexdigest()


def snapshot(repo: str) -> dict[str, str]:
    """{relative posix path: hash} for every file, excluding top-level target/ and .git/ only."""
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(repo):
        rel_dir = os.path.relpath(dirpath, repo)
        if rel_dir == ".":
            dirnames[:] = [d for d in dirnames if d not in EXCLUDED_TOP]
        dirnames.sort()
        for name in sorted(filenames) + [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]:
            full = os.path.join(dirpath, name)
            rel = os.path.normpath(os.path.join(rel_dir, name)).replace(os.sep, "/")
            out[rel] = file_hash(full)
    return out


def count_tests(source: str) -> tuple[int, int]:
    """(@Test count, @Disabled count) in real code, ignoring comments and strings."""
    import re
    code = maven.strip_java(source)
    return len(re.findall(r"@Test\b", code)), len(re.findall(r"@Disabled\b", code))


def _atomic_json(path: str, data: Any) -> None:
    tmp = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
    with open(tmp, "x", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _copy_normalized(src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    with open(src, "rb") as f:
        data = normalized(f.read())
    with open(dst, "wb") as f:
        f.write(data)


def load(store_dir: str) -> dict[str, Any]:
    with open(os.path.join(store_dir, MANIFEST), encoding="utf-8") as f:
        return json.load(f)


def stored_copy(store_dir: str, rel: str, manifest: dict[str, Any]) -> str:
    kind = "locked" if rel in manifest["locked"] else "tests"
    return os.path.join(store_dir, kind, *rel.split("/"))


def run_build(repo: str, out_dir: str, tools: dict[str, str],
              run: Callable[[list[str]], Any] | None = None) -> dict[str, Any]:
    """Offline clean build + tests + coverage in `repo`. Returns exit code, report totals, coverage."""
    run = run or (lambda argv: capture(argv, repo, child_env(()), BUILD_TIMEOUT_S, BUILD_MAX_BYTES))
    os.makedirs(out_dir, exist_ok=True)
    exec_file = os.path.join(out_dir, f"jacoco-{uuid.uuid4().hex[:8]}.exec")
    built = run(maven.build_argv(tools, exec_file))
    result: dict[str, Any] = {"exit_code": built.exit_code, "timed_out": built.timed_out,
                              "log": built.data.decode("utf-8", errors="replace"), "exec_file": exec_file}
    result["reports"] = maven.read_surefire(repo)
    result["coverage"] = {}
    if built.exit_code == 0 and os.path.isfile(exec_file):
        csv_file = os.path.join(out_dir, f"coverage-{uuid.uuid4().hex[:8]}.csv")
        cov = run(maven.coverage_argv(tools, exec_file, os.path.join(repo, "target", "classes"), csv_file))
        if cov.exit_code == 0 and os.path.isfile(csv_file):
            result["coverage"] = maven.read_coverage_csv(csv_file)
    return result


# The repo's .git is untrusted (build-time test code can rewrite it), and git runs programs named
# in a repo's own config (core.fsmonitor, filter drivers, aliases, includes, ...). Every git call
# first checks that .git/config holds only these settings. Allowlist: anything else is refused.
_SAFE_GIT = {"core.repositoryformatversion", "core.filemode", "core.bare", "core.logallrefupdates",
             "core.symlinks", "core.ignorecase", "core.autocrlf", "core.precomposeunicode"}
_SAFE_GIT_SUB = {("remote", "url"), ("remote", "fetch"), ("branch", "remote"), ("branch", "merge")}
_GIT_HEADER = re.compile(r'^\[\s*([A-Za-z0-9-]+)(?:\s+"([^"\\]*)")?\s*\]$')
_GIT_KEY = re.compile(r"^([A-Za-z][A-Za-z0-9-]*)\s*(=.*)?$")


def check_git_config(repo: str) -> None:
    git_dir = os.path.join(repo, ".git")
    if not os.path.isdir(git_dir) or os.path.islink(git_dir):
        raise BaselineError("refusing to run git: .git must be a plain folder")
    for redirect in ("commondir", "config.worktree"):
        if os.path.lexists(os.path.join(git_dir, redirect)):
            raise BaselineError(f"refusing to run git: unexpected .git/{redirect}")
    bad: list[str] = []
    section, sub = "", None
    with open(os.path.join(git_dir, "config"), encoding="utf-8", errors="replace") as f:
        for raw in f:
            line = raw.strip()
            if not line or line[0] in "#;":
                continue
            header = _GIT_HEADER.match(line)
            if header:
                section, sub = header.group(1).lower(), header.group(2)
                continue
            key = _GIT_KEY.match(line)
            if key is None:
                bad.append(line[:40])
                continue
            name = key.group(1).lower()
            ok = (f"{section}.{name}" in _SAFE_GIT) if sub is None else ((section, name) in _SAFE_GIT_SUB)
            if not ok:
                bad.append(f"{section}{'.' + sub if sub is not None else ''}.{name}")
    if bad:
        raise BaselineError("refusing to run git: unexpected settings in .git/config: " + ", ".join(bad[:5]))


def _git(repo: str, *args: str) -> str:
    check_git_config(repo)
    git = shutil.which("git")
    if not git:
        raise BaselineError("git not found")
    c = capture([git, "-C", repo, *args], repo, child_env(()), 60, 5_000_000)
    if c.exit_code != 0:
        raise BaselineError(f"git {args[0]} failed")
    return c.data.decode("utf-8", errors="replace")


def record_baseline(repo: str, store_dir: str, tag: str = "baseline",
                    tools: dict[str, str] | None = None) -> dict[str, Any]:
    """Human-run, trusted step. Refuses unless the tree is clean and HEAD is the tag."""
    tools = tools or maven.resolve_tools()
    repo = os.path.realpath(repo)
    head = _git(repo, "rev-parse", "HEAD").strip()
    tagged = _git(repo, "rev-parse", f"{tag}^{{commit}}").strip()
    if head != tagged:
        raise BaselineError(f"HEAD is not the {tag!r} tag")
    if _git(repo, "status", "--porcelain", "--untracked-files=all").strip():
        raise BaselineError("working tree is not clean")
    tracked = [p for p in _git(repo, "ls-files", "-z").split("\0") if p]

    if os.path.exists(os.path.join(store_dir, MANIFEST)):
        raise BaselineError("a baseline is already recorded in this store; refusing to overwrite")
    os.makedirs(store_dir, exist_ok=True)
    files, test_files = {}, []
    for rel in tracked:
        src = os.path.join(repo, *rel.split("/"))
        files[rel] = file_hash(src)
        if rel.startswith(TEST_ROOT):
            test_files.append(rel)
            _copy_normalized(src, os.path.join(store_dir, "tests", *rel.split("/")))

    # Build on a private copy of the tracked files, never in the user's checkout.
    with tempfile.TemporaryDirectory(prefix="keel-baseline-") as tmp:
        for rel in tracked:
            dst = os.path.join(tmp, *rel.split("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(os.path.join(repo, *rel.split("/")), dst)
        build = run_build(tmp, os.path.join(store_dir, "build"), tools)
    reports = build["reports"]
    if build["exit_code"] != 0 or reports["failures"] or reports["errors"] or reports["skipped"]:
        raise BaselineError("baseline build is not green")
    if not build["coverage"]:
        raise BaselineError("baseline coverage could not be measured")

    manifest = {"version": 1, "commit": head, "files": files, "test_files": sorted(test_files),
                "test_count": reports["tests"], "coverage": build["coverage"],
                "locked": {}, "accepted": {}}
    _atomic_json(os.path.join(store_dir, MANIFEST), manifest)
    return manifest


def lock_test(store_dir: str, repo: str, rel: str) -> dict[str, Any]:
    """Human action after reviewing a characterization test: it becomes locked and counted."""
    manifest = load(store_dir)
    if not rel.startswith(TEST_ROOT) or not rel.endswith(".java") or ".." in rel.split("/"):
        raise BaselineError("only Java files under src/test/ can be locked")
    if rel in manifest["test_files"]:
        raise BaselineError("baseline tests are already locked")
    src = os.path.join(os.path.realpath(repo), *rel.split("/"))
    with open(src, encoding="utf-8") as f:
        tests, disabled = count_tests(f.read())
    if tests == 0 or disabled:
        raise BaselineError("a locked test file needs at least one @Test and no @Disabled")
    _copy_normalized(src, os.path.join(store_dir, "locked", *rel.split("/")))
    manifest["locked"][rel] = {"sha256": file_hash(src), "tests": tests}
    _atomic_json(os.path.join(store_dir, MANIFEST), manifest)
    return manifest


def unlock_test(store_dir: str, rel: str) -> dict[str, Any]:
    """Human action: take back a lock given in error. The workspace file is not touched."""
    manifest = load(store_dir)
    if rel not in manifest["locked"]:
        raise BaselineError(f"{rel} is not locked")
    del manifest["locked"][rel]
    _atomic_json(os.path.join(store_dir, MANIFEST), manifest)
    copy = os.path.join(store_dir, "locked", *rel.split("/"))
    if os.path.isfile(copy):
        os.unlink(copy)
    return manifest


def accept_files(store_dir: str, repo: str, rels: list[str]) -> dict[str, Any]:
    """Code-only, after a successful verification: these contents become the new reference."""
    manifest = load(store_dir)
    for rel in rels:
        path = os.path.join(os.path.realpath(repo), *rel.split("/"))
        manifest["accepted"][rel] = file_hash(path) if os.path.exists(path) else None
    _atomic_json(os.path.join(store_dir, MANIFEST), manifest)
    return manifest


def unaccept_files(store_dir: str, rels: list[str]) -> dict[str, Any]:
    """Human reset: these files stop being a reference; the baseline (or locked copy) counts again."""
    manifest = load(store_dir)
    for rel in rels:
        manifest["accepted"].pop(rel, None)
    _atomic_json(os.path.join(store_dir, MANIFEST), manifest)
    return manifest


def reference(manifest: dict[str, Any]) -> dict[str, str | None]:
    """What the workspace should look like before this item: baseline, then locked, then accepted.
    None means "deleted on purpose"."""
    ref: dict[str, str | None] = dict(manifest["files"])
    ref.update({rel: info["sha256"] for rel, info in manifest["locked"].items()})
    ref.update(manifest["accepted"])
    return ref


def required_test_count(manifest: dict[str, Any]) -> int:
    return manifest["test_count"] + sum(info["tests"] for info in manifest["locked"].values())
