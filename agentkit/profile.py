"""The one object that describes an agent. A new agent is a new AgentProfile, not kernel changes.

Fields arrive with the milestones that use them: M2 added path_policy, command_policy,
interactive and on_unlisted_command. M6 added allow_record and workflow (plan items, verify, preconditions).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agentkit.commands import CommandPolicy
from agentkit.paths import PathPolicy
from agentkit.stuck import StuckPolicy
from agentkit.tools import Tool

MAX_ITERATIONS = 25
MAX_TOOL_CALLS = 25


@dataclass(frozen=True)
class Limits:
    max_iterations: int = MAX_ITERATIONS  # model turns
    max_tool_calls: int = MAX_TOOL_CALLS  # tool executions (one reply may hold several calls)
    command_timeout_s: float = 300.0      # wall clock per command, then the process tree is killed
    output_max_bytes: int = 5_000_000     # bytes kept per command; beyond this the tree is killed
    output_head_chars: int = 4000         # shown to the model from the start of the output
    output_tail_chars: int = 4000         # shown to the model from the end of the output
    write_max_bytes: int = 200_000        # largest file write_file / edit_file may produce
    stuck_repeat: int = 3                 # same action, same error fingerprint
    stuck_consecutive_errors: int = 8     # failures in a row, any kind
    stuck_total_errors: int = 15          # failures in the whole run
    stuck_identical_success: int = 4      # same action, same result
    max_attempts: int = 2                 # fresh loops per plan item before it is blocked for a human
    bounce_cap: int = 3                   # failed release re-checks before only a human can release
    hold_seconds: float = 7200.0          # how long a runner owns an item it is working on
    token_budget: int = 1_000_000         # per run (one attempt): input incl. cache + output tokens


@dataclass
class AgentProfile:
    name: str
    system_prompt: str
    tools: dict[str, Tool]
    limits: Limits = field(default_factory=Limits)
    path_policy: PathPolicy | None = None        # None: every path tool is denied
    command_policy: CommandPolicy | None = None  # None: every command tool is denied
    interactive: bool = False                    # False: every "ask" becomes "deny"
    on_unlisted_command: str = "deny"            # "deny" | "ask"; anything else acts as deny
    redact_patterns: tuple[str, ...] = ()        # extra regexes, on top of the kernel defaults
    stuck: StuckPolicy = field(default_factory=StuckPolicy)  # normalize / extract / scrub hooks
    allow_record: bool = False                   # True: "record" tools (report_finding) may run
    workflow: Any = None                         # agentkit.workflow.Workflow for multi-item runs
