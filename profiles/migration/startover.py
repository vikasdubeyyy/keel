"""start-over: human-only. Archive the runs folder, put the repo back to the baseline tag, and
record a new baseline. Every git call goes through baseline._git, which first checks .git/config
against an allowlist (the repo's .git is untrusted).

Refused when HEAD is not the baseline tag: then there are commits a reset would hide, and that
is a decision for a human with git, not for this command.
"""

from __future__ import annotations

import os
import time
from typing import Any, Callable

from profiles.migration import baseline as bl


def plan_start_over(repo: str) -> dict[str, Any]:
    """What start_over would discard. Read-only; raises BaselineError if it would be refused."""
    head = bl._git(repo, "rev-parse", "HEAD").strip()
    tagged = bl._git(repo, "rev-parse", "baseline^{commit}").strip()
    if head != tagged:
        raise bl.BaselineError("HEAD is not the baseline tag (there are commits after it); "
                               "move back by hand with git if that is what you want")
    status = bl._git(repo, "status", "--porcelain", "--untracked-files=all")
    return {"changes": [line.strip() for line in status.splitlines() if line.strip()]}


def start_over(repo: str, runs_root: str, *, record: Callable[[str, str], Any] = bl.record_baseline,
               clock: Callable[[], float] = time.time) -> str | None:
    """Returns the archive folder of the old runs (None if there was none)."""
    plan_start_over(repo)  # all refusals happen before anything changes
    archived = None
    if os.path.isdir(runs_root):
        stamp = time.strftime("%Y%m%dT%H%M%S", time.localtime(clock()))
        archived = f"{runs_root}-{stamp}"
        n = 1
        while os.path.exists(archived):
            n += 1
            archived = f"{runs_root}-{stamp}-{n}"
        os.rename(runs_root, archived)
    bl._git(repo, "restore", "--source=baseline", "--staged", "--worktree", "--", ".")
    bl._git(repo, "clean", "-fd")  # untracked files (e.g. an IDE folder); ignored build output stays
    record(repo, os.path.join(runs_root, "baseline"))
    return archived
