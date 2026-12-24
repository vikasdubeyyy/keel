"""Maven-specific hooks for the kernel's stuck detector.

normalize: `mvn -o -q test`, `mvn -e -o test` and `<path>\\mvn.cmd -o test` are all the action
           "run_command:mvn test" (flags dropped, goals kept), so varying flags is not progress.
extract:   only the lines that carry the failure count toward the error fingerprint.
"""

from __future__ import annotations

import re
from typing import Any

from agentkit.stuck import StuckPolicy, default_normalize

_EXE_SUFFIXES = (".cmd", ".bat", ".exe")
_ERROR_LINES = re.compile(
    r"^(?:\[ERROR\].*|.*Tests run:.*(?:Failures|Errors).*|exit code: .*|timed out after .*"
    r"|output exceeded .*|denied: .*)$",
    re.MULTILINE,
)
SCRUB_PATTERNS: tuple[str, ...] = (
    r"Total time:[^\n]*",
    r"Finished at:[^\n]*",
    r"Time elapsed:\s*[\d.]+\s*s",
)


def normalize(tool: str, args: Any) -> str:
    argv = args.get("argv") if isinstance(args, dict) else None
    if tool != "run_command" or not isinstance(argv, list) or not argv \
            or not all(isinstance(t, str) for t in argv):
        return default_normalize(tool, args)
    exe = re.split(r"[\\/]", argv[0])[-1].lower()
    for suffix in _EXE_SUFFIXES:
        if exe.endswith(suffix):
            exe = exe[: -len(suffix)]
    goals = [t for t in argv[1:] if not t.startswith("-")]
    return "run_command:" + " ".join([exe, *goals])


def extract(tool: str, text: str) -> str:
    if tool != "run_command":
        return text
    lines = [m.group(0).strip() for m in _ERROR_LINES.finditer(text)]
    return "\n".join(lines) if lines else text


STUCK_POLICY = StuckPolicy(normalize=normalize, extract=extract, scrub_patterns=SCRUB_PATTERNS)


# ---------------------------------------------------------------- build, reports, coverage
# Used by baseline recording and the verifier: OUR code chooses these commands, never the model.

import glob as _glob
import os
import shutil
import xml.etree.ElementTree as ET

from profiles.migration.policy import EMPTY_SETTINGS

JACOCO_VERSION = "0.8.14"
_M2 = os.path.join(os.path.expanduser("~"), ".m2", "repository", "org", "jacoco")
_SAFE_ARG = re.compile(r"^[A-Za-z0-9_.:\\/=+-]+$")  # .cmd files go through cmd.exe
REPORT_MAX_BYTES = 5_000_000


class ToolMissing(Exception):
    """A build tool (mvn, java, JaCoCo) could not be found."""


def resolve_tools(env: dict | None = None) -> dict[str, str]:
    env = os.environ if env is None else env
    mvn = env.get("KEEL_MVN") or shutil.which("mvn")
    java = shutil.which("java")
    agent = env.get("KEEL_JACOCO_AGENT") or os.path.join(
        _M2, "org.jacoco.agent", JACOCO_VERSION, f"org.jacoco.agent-{JACOCO_VERSION}-runtime.jar")
    cli = env.get("KEEL_JACOCO_CLI") or os.path.join(
        _M2, "org.jacoco.cli", JACOCO_VERSION, f"org.jacoco.cli-{JACOCO_VERSION}-nodeps.jar")
    found = {"mvn": mvn, "java": java, "jacoco_agent": agent, "jacoco_cli": cli}
    missing = [k for k, v in found.items() if not v or not os.path.isfile(v)]
    if missing:
        raise ToolMissing(", ".join(missing))
    return {k: os.path.realpath(v) for k, v in found.items()}  # type: ignore[arg-type]


def _safe(args: list[str]) -> list[str]:
    for a in args[1:]:
        if not _SAFE_ARG.match(a):
            raise ValueError("unsafe build argument (spaces or shell metacharacters in a path)")
    return args


def build_argv(tools: dict[str, str], exec_file: str) -> list[str]:
    """Offline, no user/global settings, clean (old reports removed), coverage agent attached."""
    return _safe([tools["mvn"], "-o", "-B", "-s", EMPTY_SETTINGS, "-gs", EMPTY_SETTINGS, "clean", "test",
                  f"-DargLine=-javaagent:{tools['jacoco_agent']}=destfile={exec_file}"])


def coverage_argv(tools: dict[str, str], exec_file: str, classes_dir: str, csv_file: str) -> list[str]:
    return _safe([tools["java"], "-jar", tools["jacoco_cli"], "report", exec_file,
                  "--classfiles", classes_dir, "--csv", csv_file, "--quiet"])


def read_surefire(repo: str) -> dict[str, int]:
    """Sum the fresh surefire reports. Untrusted-ish input: size-capped, attributes only."""
    totals = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0, "suites": 0}
    for path in sorted(_glob.glob(os.path.join(repo, "target", "surefire-reports", "TEST-*.xml"))):
        if os.path.getsize(path) > REPORT_MAX_BYTES:
            raise ValueError("surefire report too large")
        root = ET.parse(path).getroot()
        totals["suites"] += 1
        for key in ("tests", "failures", "errors", "skipped"):
            totals[key] += int(root.get(key, "0"))
    return totals


def read_coverage_csv(csv_file: str) -> dict[str, list[int]]:
    """JaCoCo CSV -> {"pkg.Class": [lines_covered, lines_missed]}."""
    import csv
    out: dict[str, list[int]] = {}
    with open(csv_file, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            out[f"{row['PACKAGE']}.{row['CLASS']}"] = [int(row["LINE_COVERED"]), int(row["LINE_MISSED"])]
    return out


_JAVA_NOISE = re.compile(
    r'"""[\s\S]*?"""'          # text blocks
    r'|"(?:\\.|[^"\\\n])*"'  # string literals
    r"|'(?:\\.|[^'\\\n])+'"  # char literals
    r"|//[^\n]*"               # line comments
    r"|/\*[\s\S]*?\*/"         # block comments
)


def _blank(match: "re.Match[str]") -> str:
    return " " + "\n" * match.group(0).count("\n")


def strip_java(source: str) -> str:
    """Remove comments and string/char literals, so markers are only found in real code.
    Each becomes one space, plus the newlines it spanned, so line numbers stay the same."""
    return _JAVA_NOISE.sub(_blank, source)
