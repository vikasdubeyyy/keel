"""classify_path: the ONE place every file tool's path is checked. Policy is data (PathPolicy).

Order: reject malformed input -> realpath -> secret patterns -> workspace check -> protected globs.
Runs in the preflight step (it touches the filesystem via realpath); the gate itself stays pure.
"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field

DEFAULT_SECRET_NAMES: tuple[str, ...] = (
    ".env", ".env.*", "id_rsa*", "*.pem", "*.jks", "*.key", "*.p12", "*.pfx",
    ".netrc", ".git-credentials", ".npmrc", ".pypirc",
)
DEFAULT_SECRET_HOME: tuple[str, ...] = (
    "~/.ssh/**", "~/.aws/**", "~/.m2/settings.xml", "~/.gnupg/**",
    "~/.docker/config.json", "~/.kube/config",
)

MODES = ("read", "list", "write")
_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
             *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")


@dataclass(frozen=True)
class PathVerdict:
    kind: str  # ok | secret | outside | protected | invalid
    real: str  # resolved real path (only meaningful when kind == "ok")
    reason: str


def _segments(path: str) -> list[str]:
    """Split a normcased path into non-empty segments (drive letter stays as 'c:')."""
    return [s for s in os.path.normcase(path).replace("/", os.sep).split(os.sep) if s]


def _glob(pattern: list[str], segs: list[str]) -> bool:
    """Segment glob, case-insensitive. '**' matches zero or more whole segments."""
    if not pattern:
        return not segs
    if pattern[0] == "**":
        return any(_glob(pattern[1:], segs[i:]) for i in range(len(segs) + 1))
    return (bool(segs) and fnmatch.fnmatchcase(segs[0].lower(), pattern[0].lower())
            and _glob(pattern[1:], segs[1:]))


def glob_match(pattern: str, rel_path: str) -> bool:
    """Public form of the segment glob: does a root-relative path match a policy glob?"""
    return _glob(_segments(pattern), _segments(rel_path))


def _norm_root(root: str) -> str:
    return os.path.normcase(os.path.realpath(root))


def is_inside(norm_real: str, norm_roots: tuple[str, ...]) -> str | None:
    """Return the root containing norm_real, or None. Prefix check WITH a trailing separator."""
    for root in norm_roots:
        prefix = root if root.endswith(os.sep) else root + os.sep
        if norm_real == root or norm_real.startswith(prefix):
            return root
    return None


@dataclass(frozen=True)
class PathPolicy:
    roots: tuple[str, ...]
    no_read: tuple[str, ...] = ()
    no_write: tuple[str, ...] = ()
    extra_secrets: tuple[str, ...] = ()
    write_allow: tuple[str, ...] | None = None  # writes must match one; None = no writes at all
    # Derived at construction; not part of the policy data.
    _secret_names: tuple[str, ...] = field(init=False, repr=False, compare=False)
    _secret_paths: tuple[tuple[str, ...], ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        if not self.roots:
            raise ValueError("PathPolicy needs at least one root")
        object.__setattr__(self, "roots", tuple(_norm_root(r) for r in self.roots))
        home = os.path.realpath(os.path.expanduser("~"))  # our own constant, never model input
        names, paths = list(DEFAULT_SECRET_NAMES), []
        for pattern in DEFAULT_SECRET_HOME + tuple(self.extra_secrets):
            if pattern.startswith("~/"):
                paths.append(tuple(_segments(os.path.join(home, pattern[2:]))))
            elif os.path.isabs(pattern):
                paths.append(tuple(_segments(pattern)))
            elif "/" in pattern or "\\" in pattern:
                raise ValueError(f"ambiguous secret pattern {pattern!r}: use a bare name glob, "
                                 "'~/...' or an absolute path")
            else:
                names.append(pattern)
        object.__setattr__(self, "_secret_names", tuple(names))
        object.__setattr__(self, "_secret_paths", tuple(paths))


def _malformed(path: object) -> str | None:
    if not isinstance(path, str) or not path:
        return "path must be a non-empty string"
    if "\x00" in path:
        return "path contains a NUL character"
    if path.startswith(("\\\\", "//")):
        return "UNC and device paths are not allowed"
    if ":" in path:
        if not _DRIVE.match(path) or ":" in path[2:]:
            return "':' is only allowed after a drive letter (no streams or drive-relative paths)"
    for seg in re.split(r"[\\/]", path):
        if seg in ("", ".", ".."):
            continue
        if seg != seg.rstrip(". "):
            return "path segments may not end with '.' or ' '"
        if seg.split(".")[0].rstrip(" ").upper() in _RESERVED:
            return "reserved device name"
    return None


def classify_path(path: object, policy: PathPolicy, mode: str) -> PathVerdict:
    if mode not in MODES:
        return PathVerdict("invalid", "", f"unknown access mode {mode!r}")
    problem = _malformed(path)
    if problem:
        return PathVerdict("invalid", "", problem)
    assert isinstance(path, str)
    try:
        real = os.path.realpath(os.path.join(policy.roots[0], path))
    except (OSError, ValueError):
        return PathVerdict("invalid", "", "path cannot be resolved")
    norm = os.path.normcase(real)
    segs = _segments(norm)

    if any(fnmatch.fnmatchcase(s.lower(), p.lower()) for s in segs for p in policy._secret_names) \
            or any(_glob(list(p), segs) for p in policy._secret_paths):
        return PathVerdict("secret", "", "path matches a secret pattern")

    root = is_inside(norm, policy.roots)
    if root is None:
        return PathVerdict("outside", "", "path is outside the workspace")

    rel = _segments(norm[len(root):])
    globs = policy.no_read + (policy.no_write if mode == "write" else ())
    if any(_glob(_segments(g), rel) for g in globs):
        return PathVerdict("protected", "", "path is protected")
    if mode == "write":
        if policy.write_allow is None:
            return PathVerdict("protected", "", "no write scope is configured")
        if not any(_glob(_segments(g), rel) for g in policy.write_allow):
            return PathVerdict("protected", "", "path is outside this task's write scope")
    return PathVerdict("ok", real, "")
