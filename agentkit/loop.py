"""The agent loop: ask the model, execute its tool calls, repeat until it answers or a cap hits.

Invariants:
- execute() never raises; every tool call gets exactly one tool result, in order.
- After a cap is reached, no further LLM call is made.
- If the LLM raises, the run still ends with a run_end log line and a RunResult (status "error").
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from agentkit.commands import CommandVerdict, child_env
from agentkit.commands import resolve as resolve_command
from agentkit.gate import PATH_ACCESS, Decision, check_permission
from agentkit.log import RunLog, input_ref, preview
from agentkit.paths import PathVerdict, classify_path
from agentkit.profile import AgentProfile
from agentkit.redact import redact
from agentkit.stuck import StuckDetector, StuckSignal
from agentkit.tools import CommandContext, Tool, ToolResult, error

__all__ = ["ToolCall", "LLMReply", "RunResult", "Tool", "LLM", "schemas", "validate_args",
           "execute", "run_task"]


class LLMCallError(RuntimeError):
    """An adapter's own, deliberately worded failure (each adapter's LLMError subclasses it). Its
    message is shown, redacted and capped; any other exception is shown by type name only, because
    library text can carry anything."""


class LLMUnavailable(LLMCallError):
    """The provider could not be reached or refused the request (network, auth, unknown model, rate
    limit or server fault after retries): not the model's doing. The run ends "unavailable" and
    the runner does not count the attempt. Adapters raise it only for failures they recognise;
    anything unrecognised stays an ordinary error and counts (fail closed)."""


@dataclass
class ToolCall:
    id: str
    name: str
    args: Any  # whatever the model sent; validated before use


@dataclass
class LLMReply:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    raw: Any = None  # provider content to replay unchanged next turn (e.g. thinking blocks); never logged


@dataclass
class RunResult:
    status: str  # done | stopped_iterations | stopped_tool_calls | stopped_stuck | stopped_budget | error
    #             | unavailable (the LLM provider failed; see LLMUnavailable)
    text: str
    iterations: int
    tool_calls: int
    run_id: str
    messages: list[dict[str, Any]] = field(default_factory=list, repr=False)
    stuck: StuckSignal | None = None  # set when status == "stopped_stuck"
    missed_approvals: int = 0         # calls denied only because no human approved them
    tokens_used: int = 0              # input (incl. cache) + output tokens reported by the model


class LLM(Protocol):
    def __call__(self, system_prompt: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]]) -> LLMReply: ...


# ---------------------------------------------------------------- registry and validation

def schemas(tools: dict[str, Tool]) -> list[dict[str, Any]]:
    return [{"name": t.name, "description": t.description, "parameters": t.parameters}
            for t in tools.values()]


_TYPE_CHECKS: dict[str, Callable[[Any], bool]] = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
}


def validate_args(args: Any, schema: dict[str, Any]) -> str | None:
    """Return None if args fit the schema, else a short message for the model.

    Supports the subset we use: required, no unknown keys, and the basic JSON types.
    """
    if not isinstance(args, dict):
        return "arguments must be a JSON object"
    props = schema.get("properties", {})
    missing = [k for k in schema.get("required", []) if k not in args]
    if missing:
        return f"missing required argument(s): {', '.join(missing)}"
    unknown = sorted(k for k in args if k not in props)
    if unknown:
        return f"unknown argument(s): {', '.join(map(str, unknown))}; allowed: {', '.join(props)}"
    for key, value in args.items():
        expected = props[key].get("type")
        check = _TYPE_CHECKS.get(expected)
        if check is None:
            return f"argument '{key}' has an unsupported schema type"
        if not check(value):
            return f"argument '{key}' must be of type {expected}, got {type(value).__name__}"
    return None


Approver = Callable[[str], bool]


def _preflight(tool: Tool, args: dict[str, Any], profile: AgentProfile
               ) -> tuple[PathVerdict | None, CommandVerdict | None]:
    """Resolve what the call would touch. May read the filesystem; never decides anything."""
    if tool.access in PATH_ACCESS or tool.access == "record":
        if profile.path_policy is None:
            return PathVerdict("invalid", "", "no path policy configured"), None
        mode = "read" if tool.access == "record" else tool.access  # a record names a file it read
        return classify_path(args.get(tool.path_arg), profile.path_policy, mode), None
    if tool.access == "command":
        if profile.command_policy is None or profile.path_policy is None:
            return None, CommandVerdict("invalid", (), "no command policy configured")
        return None, resolve_command(args.get(tool.command_arg), profile.command_policy,
                                     profile.path_policy.roots)
    return None, None


def _approved(approver: Approver | None, summary: str) -> bool:
    if approver is None:
        return False
    try:
        return approver(summary) is True  # exactly True; "y", 1, None all mean no
    except Exception:  # noqa: BLE001 - EOF, broken console, anything: deny
        return False


def _command_context(profile: AgentProfile, output_dir: str | None) -> CommandContext:
    assert profile.path_policy is not None and profile.command_policy is not None
    limits = profile.limits
    return CommandContext(
        cwd=profile.path_policy.roots[0],  # always the workspace root, never model-chosen
        env=child_env(profile.command_policy.env_passthrough),
        timeout_s=limits.command_timeout_s, max_bytes=limits.output_max_bytes,
        head_chars=limits.output_head_chars, tail_chars=limits.output_tail_chars,
        output_dir=output_dir, redact=lambda t: redact(t, profile.redact_patterns))


# Denials that are the model's mistake or a tool crash, not the gate saying no. Display only.
BAD_ARGUMENTS = "bad arguments"
TOOL_FAILED = "tool failed"
HEARTBEAT_WORDS = {BAD_ARGUMENTS: "bad arguments", TOOL_FAILED: "error"}


def execute_with_decision(call: ToolCall, profile: AgentProfile, approver: Approver | None = None,
                          output_dir: str | None = None) -> tuple[ToolResult, Decision]:
    """Run one tool call through validate -> preflight -> gate -> approve -> tool. Never raises.

    Every result, including errors that echo model input, is redacted here: one exit point.
    """
    try:
        result, decision = _execute(call, profile, approver, output_dir)
        extra = profile.redact_patterns
        return ToolResult(text=redact(result.text, extra), is_error=result.is_error,
                          note=redact(result.note, extra)), decision
    except Exception as e:  # noqa: BLE001 - even redaction failing must not escape
        return error(f"tool failed with {type(e).__name__}"), Decision("deny", TOOL_FAILED)


def _execute(call: ToolCall, profile: AgentProfile, approver: Approver | None,
             output_dir: str | None) -> tuple[ToolResult, Decision]:
    try:
        tools = profile.tools
        tool = tools.get(call.name) if isinstance(call.name, str) else None
        if tool is None:
            decision = check_permission(None, None, None)
            available = ", ".join(sorted(tools))
            return error(f"unknown tool '{call.name}'; available tools: {available}"), decision
        problem = validate_args(call.args, tool.parameters)
        if problem:
            return error(f"bad arguments for {tool.name}: {problem}"), Decision("deny", BAD_ARGUMENTS)

        path_v, command_v = _preflight(tool, call.args, profile)
        decision = check_permission(tool.access, path_v, command_v,
                                    on_unlisted_command=profile.on_unlisted_command,
                                    interactive=profile.interactive,
                                    allow_record=profile.allow_record)
        if decision.kind == "ask":
            summary = redact(f"{tool.name} {json.dumps(call.args, default=str)} ({decision.reason})",
                             profile.redact_patterns)
            if _approved(approver, summary):
                decision = Decision("allow", "approved by human")
            else:
                decision = Decision("deny", "not approved by human", missed_approval=True)
        if decision.kind != "allow":
            return error(f"denied: {decision.reason}; {tool.name} was not run"), decision

        args = dict(call.args)
        if path_v is not None:
            args[tool.path_arg] = path_v.real  # run on what was checked, not on the model's string
            if tool.access == "write":
                args["max_bytes"] = profile.limits.write_max_bytes
            if tool.access == "list":
                policy = profile.path_policy
                args["mark"] = lambda p: classify_path(p, policy, "read").kind != "ok"
        if tool.needs_redact:
            args["redact"] = lambda t: redact(t, profile.redact_patterns)
        if command_v is not None:
            args[tool.command_arg] = list(command_v.argv)
            args["ctx"] = _command_context(profile, output_dir)
        result = tool.fn(**args)
        if not isinstance(result, ToolResult):
            return error(f"tool {tool.name} returned an invalid result"), decision
        return result, decision
    except Exception as e:  # noqa: BLE001 - the whole point is that nothing escapes
        return error(f"tool failed with {type(e).__name__}"), Decision("deny", TOOL_FAILED)


def execute(call: ToolCall, profile: AgentProfile, approver: Approver | None = None,
            output_dir: str | None = None) -> ToolResult:
    return execute_with_decision(call, profile, approver, output_dir)[0]


# ---------------------------------------------------------------- loop

def _tool_message(call: ToolCall, result: ToolResult) -> dict[str, Any]:
    content = result.text
    if result.is_error:
        content = f"ERROR: {content}"
    if result.note:
        content = f"{content}\n\n[note] {result.note}" if content else f"[note] {result.note}"
    return {"role": "tool", "tool_call_id": call.id, "name": call.name,
            "content": content, "is_error": result.is_error}


def _assistant_message(reply: LLMReply) -> dict[str, Any]:
    message = {"role": "assistant", "content": reply.text,
               "tool_calls": [{"id": c.id, "name": c.name, "args": c.args} for c in reply.tool_calls]}
    if reply.raw is not None:
        message["raw"] = reply.raw
    return message


def _llm_failure(e: Exception, extra: tuple[str, ...]) -> str:
    if not isinstance(e, LLMCallError):
        return f"LLM call failed with {type(e).__name__}"
    try:
        reason = " ".join(redact(str(e), extra).split())
    except Exception:  # noqa: BLE001 - redaction failing must not show the raw text
        return f"LLM call failed with {type(e).__name__}"
    return "LLM call failed: " + preview(reason)


def _token_count(reply: LLMReply) -> int | None:
    counts = (reply.input_tokens, reply.output_tokens)
    if all(type(n) is int and n >= 0 for n in counts):
        return sum(counts)
    return None  # unreadable usage: treated as an exhausted budget (fail closed)


def _first_message(task: str, lessons: str) -> dict[str, Any]:
    content = task if not lessons else f"{task}\n\n## Lessons from earlier runs\n{lessons}"
    return {"role": "user", "content": content}


def _log_reply(reply: LLMReply, extra: tuple[str, ...]) -> dict[str, Any]:
    return {
        "text": preview(redact(reply.text, extra)),
        "tool_calls": [{"id": c.id, "name": c.name,
                        "args": preview(redact(json.dumps(c.args, default=str), extra))}
                       for c in reply.tool_calls],
        "input_tokens": reply.input_tokens,
        "output_tokens": reply.output_tokens,
    }


def new_run_id() -> str:
    return f"{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"


def _short_path(path: str, profile: AgentProfile) -> str:
    """Display only: an absolute path inside a root is shown relative to it. String work, no I/O."""
    roots = profile.path_policy.roots if profile.path_policy is not None else ()
    if not os.path.isabs(path):
        return path
    norm = os.path.normpath(path)
    for root in roots:
        base = os.path.normpath(root).rstrip(os.sep)
        if os.path.normcase(norm) == os.path.normcase(base):
            return "."
        if os.path.normcase(norm).startswith(os.path.normcase(base) + os.sep):
            return norm[len(base) + 1:].replace(os.sep, "/")
    return path


def _tool_line(call: ToolCall, profile: AgentProfile, decision: Decision, result: ToolResult) -> str:
    """One heartbeat line: tool name, its path or argv, and ok | error | bad arguments | denied. The caller cleans it."""
    tool = profile.tools.get(call.name)
    target: Any = None
    if tool is not None and isinstance(call.args, dict):
        target = call.args.get(tool.command_arg if tool.access == "command" else tool.path_arg)
    if isinstance(target, list):
        target = " ".join(str(a) for a in target)
    elif isinstance(target, str):
        target = _short_path(target, profile)
    if decision.kind == "allow":
        outcome = "error" if result.is_error else "ok"
    else:  # the decision stays a deny; only the human-facing word differs
        outcome = HEARTBEAT_WORDS.get(decision.reason, "denied")
    return f"{call.name} {str(target)[:120]} -> {outcome}" if target is not None else f"{call.name} -> {outcome}"


def run_task(llm: LLM, profile: AgentProfile, task: str, log_path: str,
             lessons: str = "", approver: Approver | None = None,
             on_tool: Callable[[str], None] | None = None) -> RunResult:
    run_id = new_run_id()
    log = RunLog(log_path, run_id)
    limits = profile.limits
    tool_schemas = schemas(profile.tools)
    messages: list[dict[str, Any]] = [_first_message(task, lessons)]
    output_dir = os.path.join(os.path.dirname(os.path.abspath(log_path)), run_id, "outputs")
    iterations = 0
    executed = 0
    status, text = "stopped_iterations", ""
    detector = StuckDetector(profile.stuck, limits)
    stuck: StuckSignal | None = None
    detector_error = ""
    missed_approvals = 0
    tokens_used = 0
    over_budget = False

    while iterations < limits.max_iterations:
        iterations += 1
        ref = input_ref(messages)
        try:
            reply = llm(profile.system_prompt, messages, tool_schemas)
        except Exception as e:  # noqa: BLE001 - adapter errors end the run cleanly
            status = "unavailable" if isinstance(e, LLMUnavailable) else "error"
            text = _llm_failure(e, profile.redact_patterns)
            log.iteration(iterations, ref, {"error": type(e).__name__, "message": text}, [])
            if on_tool is not None:
                try:
                    on_tool(text)
                except Exception:  # noqa: BLE001 - progress must never break a run
                    pass
            break

        messages.append(_assistant_message(reply))
        text = reply.text
        used = _token_count(reply)
        tokens_used += used or 0
        if used is None or tokens_used >= limits.token_budget:
            over_budget = True
        if not reply.tool_calls:
            log.iteration(iterations, ref, _log_reply(reply, profile.redact_patterns), [])
            status = "done"
            break

        tool_log = []
        capped = False
        halt = ""  # once set, the rest of this reply is answered "not executed"
        for call in reply.tool_calls:
            started = time.perf_counter()
            if halt:
                result = error(f"not executed: run stopped ({halt})")
                decision = Decision("deny", f"run stopped ({halt})")
            elif executed >= limits.max_tool_calls:
                capped = True
                result = error(f"not executed: tool-call cap of {limits.max_tool_calls} reached")
                decision = Decision("deny", "tool-call cap reached")
            else:
                executed += 1
                result, decision = execute_with_decision(call, profile, approver, output_dir)
                missed_approvals += decision.missed_approval is True
                try:
                    signal, warning = detector.observe(call.name, call.args, result.text, result.is_error)
                except Exception as e:  # noqa: BLE001 - a broken detector fails closed
                    detector_error, halt = type(e).__name__, "internal error"
                else:
                    if warning:
                        note = "; ".join(n for n in (result.note, warning) if n)
                        result = ToolResult(text=result.text, is_error=result.is_error, note=note)
                    if signal is not None:
                        stuck, halt = signal, f"stuck: {signal.rule}"
            messages.append(_tool_message(call, result))
            if on_tool is not None:
                try:
                    on_tool(_tool_line(call, profile, decision, result))
                except Exception:  # noqa: BLE001 - progress must never break a run
                    pass
            tool_log.append({"name": call.name, "decision": decision.kind, "reason": decision.reason,
                             "is_error": result.is_error, "note": result.note,
                             "text_len": len(result.text), "preview": preview(result.text),
                             "ms": round((time.perf_counter() - started) * 1000, 2)})
        log.iteration(iterations, ref, _log_reply(reply, profile.redact_patterns), tool_log)
        if detector_error:
            status, text = "error", f"stuck detector failed with {detector_error}"
            break
        if stuck is not None:
            status, text = "stopped_stuck", f"stopped: stuck ({stuck.rule}, {stuck.count} times)"
            break
        if capped or executed >= limits.max_tool_calls:
            status, text = "stopped_tool_calls", f"stopped: tool-call cap of {limits.max_tool_calls} reached"
            break
        if over_budget:  # this reply's calls were answered; no further model call
            status, text = "stopped_budget", f"stopped: token budget of {limits.token_budget} reached"
            break
    else:
        text = f"stopped: iteration cap of {limits.max_iterations} reached"

    stuck_log = None
    if stuck is not None:
        stuck_log = {"rule": stuck.rule, "count": stuck.count, "fingerprint": stuck.fingerprint,
                     "action": preview(redact(stuck.action, profile.redact_patterns))}
    log.run_end(status, iterations, executed, redact(text, profile.redact_patterns), stuck_log)
    return RunResult(status=status, text=text, iterations=iterations, tool_calls=executed,
                     run_id=run_id, messages=messages, stuck=stuck, missed_approvals=missed_approvals,
                     tokens_used=tokens_used)
