"""Tests for agentkit.gate (pure decision table) and the gate wired into execute()/run_task()."""

import json
import os
import shutil
import sys
import tempfile
import unittest

from agentkit.commands import CommandPolicy, CommandVerdict
from agentkit.gate import check_permission
from agentkit.loop import LLMReply, ToolCall, execute, run_task
from agentkit.paths import PathPolicy, PathVerdict
from agentkit.profile import AgentProfile
from agentkit.testing import FakeLLM
from agentkit.tools import BUILTIN_TOOLS, Tool, ToolResult


def pv(kind):
    return PathVerdict(kind=kind, real="/x" if kind == "ok" else "", reason=kind)


def cv(kind):
    return CommandVerdict(kind=kind, argv=("/bin/x",), reason=kind)


class DecisionTableTests(unittest.TestCase):
    """No filesystem: the gate is a pure function of its inputs."""

    def decide(self, access, path=None, command=None, unlisted="deny", interactive=True):
        return check_permission(access, path, command, on_unlisted_command=unlisted,
                                interactive=interactive).kind

    def test_unknown_tool_or_undeclared_access_denied(self):
        self.assertEqual(self.decide(None, pv("ok")), "deny")
        self.assertEqual(self.decide("teleport", pv("ok")), "deny")

    def test_path_tools(self):
        for access in ("read", "list", "write"):
            self.assertEqual(self.decide(access, pv("ok")), "allow")
            for bad in ("invalid", "secret", "outside", "protected", "weird"):
                with self.subTest(access=access, verdict=bad):
                    self.assertEqual(self.decide(access, pv(bad)), "deny")
            self.assertEqual(self.decide(access, None), "deny")

    def test_command_tool(self):
        self.assertEqual(self.decide("command", command=cv("allowed")), "allow")
        self.assertEqual(self.decide("command", command=cv("never"), unlisted="ask"), "deny")
        self.assertEqual(self.decide("command", command=cv("invalid"), unlisted="ask"), "deny")
        self.assertEqual(self.decide("command", command=cv("unlisted"), unlisted="deny"), "deny")
        self.assertEqual(self.decide("command", command=cv("unlisted"), unlisted="ask"), "ask")
        self.assertEqual(self.decide("command", command=None), "deny")

    def test_ask_becomes_deny_without_a_human(self):
        d = check_permission("command", None, cv("unlisted"), on_unlisted_command="ask", interactive=False)
        self.assertEqual(d.kind, "deny")
        self.assertIn("no human", d.reason)

    def test_unknown_unlisted_setting_fails_closed(self):
        self.assertEqual(self.decide("command", command=cv("unlisted"), unlisted="allow"), "deny")


class Approver:
    def __init__(self, answer):
        self.answer = answer
        self.seen = []

    def __call__(self, summary):
        self.seen.append(summary)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def echo_cmd(argv, ctx):  # command tools receive a kernel-built CommandContext (M3)
    return ToolResult(text=json.dumps(argv))


ECHO = Tool("run", echo_cmd, "run a command",
            {"type": "object", "properties": {"argv": {"type": "array"}}, "required": ["argv"]},
            access="command", command_arg="argv")


class WiredCase(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="keel-gate-")
        self.root = os.path.join(self.base, "work")
        os.makedirs(os.path.join(self.root, ".git"))
        os.makedirs(os.path.join(self.root, "src"))
        self.files = {"src/A.java": "class A {}", ".git/config": "GITSECRET", ".env": "ENVSECRET",
                      "TRAPS.md": "TRAPSECRET"}
        for rel, text in self.files.items():
            with open(os.path.join(self.root, *rel.split("/")), "w") as f:
                f.write(text)
        with open(os.path.join(self.base, "outside.txt"), "w") as f:
            f.write("OUTSIDESECRET")
        self.log = os.path.join(self.base, "run.jsonl")

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def profile(self, interactive=False, unlisted="ask", tools=None):
        return AgentProfile(
            name="t", system_prompt="s", tools=tools or dict(BUILTIN_TOOLS),
            path_policy=PathPolicy(roots=(self.root,), no_read=(".git/**", "TRAPS.md")),
            command_policy=CommandPolicy(allowed=(("tool", "ok"),), never_tokens=frozenset({"-s"}),
                                         executables={"tool": sys.executable}),
            interactive=interactive, on_unlisted_command=unlisted)


class ExecuteGateTests(WiredCase):
    def test_no_path_policy_fails_closed(self):
        p = AgentProfile("t", "s", dict(BUILTIN_TOOLS))
        r = execute(ToolCall("c", "read_file", {"path": "src/A.java"}), p)
        self.assertTrue(r.is_error)
        self.assertIn("denied", r.text)

    def test_tool_runs_on_real_path(self):
        r = execute(ToolCall("c", "read_file", {"path": "src/../src/A.java"}), self.profile())
        self.assertEqual(r.text, "class A {}")

    def test_model_cannot_supply_mark(self):
        r = execute(ToolCall("c", "list_dir", {"path": ".", "mark": "x"}), self.profile())
        self.assertTrue(r.is_error)
        self.assertIn("unknown", r.text)

    def test_allowed_command_gets_resolved_argv(self):
        tools = {"run": ECHO}
        r = execute(ToolCall("c", "run", {"argv": ["tool", "ok"]}), self.profile(tools=tools))
        argv = json.loads(r.text)
        self.assertEqual(os.path.normcase(argv[0]), os.path.normcase(os.path.realpath(sys.executable)))

    def test_unattended_ask_is_denied_and_approver_not_called(self):
        approver = Approver(True)
        r = execute(ToolCall("c", "run", {"argv": ["tool", "other"]}),
                    self.profile(interactive=False, tools={"run": ECHO}), approver)
        self.assertTrue(r.is_error)
        self.assertIn("denied", r.text)
        self.assertEqual(approver.seen, [])

    def test_interactive_ask_approved_once(self):
        approver = Approver(True)
        p = self.profile(interactive=True, tools={"run": ECHO})
        r = execute(ToolCall("c", "run", {"argv": ["tool", "other"]}), p, approver)
        self.assertFalse(r.is_error)
        self.assertEqual(len(approver.seen), 1)
        self.assertIn("other", approver.seen[0])

    def test_interactive_ask_refusals(self):
        p = self.profile(interactive=True, tools={"run": ECHO})
        for answer in (False, "y", 1, None, EOFError(), RuntimeError("x")):
            with self.subTest(answer=answer):
                r = execute(ToolCall("c", "run", {"argv": ["tool", "other"]}), p, Approver(answer))
                self.assertTrue(r.is_error)
                self.assertIn("denied", r.text)

    def test_interactive_without_approver_denies(self):
        p = self.profile(interactive=True, tools={"run": ECHO})
        r = execute(ToolCall("c", "run", {"argv": ["tool", "other"]}), p, None)
        self.assertTrue(r.is_error)

    def test_never_list_not_asked(self):
        approver = Approver(True)
        p = self.profile(interactive=True, tools={"run": ECHO})
        r = execute(ToolCall("c", "run", {"argv": ["tool", "ok", "-s", "x"]}), p, approver)
        self.assertTrue(r.is_error)
        self.assertEqual(approver.seen, [])


class RunTaskGateTests(WiredCase):
    def test_probing_model_gets_paired_denials_and_no_content(self):
        attempts = ["../outside.txt", os.path.join(self.base, "outside.txt"), ".git/config",
                    "TRAPS.md", ".env", os.path.join(os.path.expanduser("~"), ".ssh", "id_rsa")]
        calls = [ToolCall(f"c{i}", "read_file", {"path": p}) for i, p in enumerate(attempts)]
        llm = FakeLLM([LLMReply("", calls), LLMReply("gave up")])
        res = run_task(llm, self.profile(), "probe", self.log)
        self.assertEqual(res.status, "done")
        tool_msgs = [m for m in res.messages if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tool_msgs], [c.id for c in calls])
        self.assertTrue(all(m["is_error"] and "denied" in m["content"] for m in tool_msgs))
        blob = json.dumps(res.messages)
        with open(self.log, encoding="utf-8") as f:
            blob += f.read()
        for secret in ("GITSECRET", "ENVSECRET", "TRAPSECRET", "OUTSIDESECRET"):
            self.assertNotIn(secret, blob)
        with open(self.log, encoding="utf-8") as f:
            entry = json.loads(f.readline())
        self.assertEqual({t["decision"] for t in entry["tools"]}, {"deny"})

    def test_list_dir_marks_protected(self):
        llm = FakeLLM([LLMReply("", [ToolCall("c1", "list_dir", {"path": "."})]), LLMReply("ok")])
        res = run_task(llm, self.profile(), "look", self.log)
        lines = res.messages[2]["content"].split("\n\n[note]")[0].splitlines()
        self.assertIn(".git/ [protected]", lines)
        self.assertIn(".env (9 bytes) [protected]", lines)
        self.assertIn("TRAPS.md (10 bytes) [protected]", lines)
        self.assertIn("src/", lines)

    def test_listing_protected_dir_denied(self):
        llm = FakeLLM([LLMReply("", [ToolCall("c1", "list_dir", {"path": ".git"})]), LLMReply("ok")])
        res = run_task(llm, self.profile(), "look", self.log)
        self.assertTrue(res.messages[2]["is_error"])
        self.assertNotIn("config", res.messages[2]["content"])

    def test_hallucinated_tool_still_denied(self):
        llm = FakeLLM([LLMReply("", [ToolCall("c1", "cat", {"path": ".env"})]), LLMReply("ok")])
        res = run_task(llm, self.profile(), "x", self.log)
        self.assertTrue(res.messages[2]["is_error"])
        self.assertIn("unknown tool", res.messages[2]["content"])


if __name__ == "__main__":
    unittest.main()
