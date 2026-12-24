"""Tests for agentkit.loop: registry, validation, execute(), run_task(), and the JSONL log."""

import dataclasses
import json
import os
import re
import shutil
import tempfile
import unittest

from agentkit.loop import (
    LLMReply,
    RunResult,
    Tool,
    ToolCall,
    execute,
    run_task,
    schemas,
    validate_args,
)
from agentkit.paths import PathPolicy
from agentkit.profile import AgentProfile, Limits
from agentkit.testing import FakeLLM
from agentkit.tools import BUILTIN_TOOLS, ToolResult


def call(name, call_id="c1", **args):
    return ToolCall(id=call_id, name=name, args=args)


def reply(text="", *calls):
    return LLMReply(text=text, tool_calls=list(calls), input_tokens=10, output_tokens=5)


def assert_paired(test, messages):
    """Every assistant tool call is followed by exactly one tool result with its id, in order."""
    i = 0
    while i < len(messages):
        m = messages[i]
        if m["role"] == "assistant" and m["tool_calls"]:
            ids = [c["id"] for c in m["tool_calls"]]
            results = messages[i + 1 : i + 1 + len(ids)]
            test.assertEqual([r["role"] for r in results], ["tool"] * len(ids))
            test.assertEqual([r["tool_call_id"] for r in results], ids)
            i += 1 + len(ids)
        else:
            test.assertNotEqual(m["role"], "tool", f"orphan tool result at index {i}")
            i += 1


def read_log(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f]


class RunCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="keel-loop-")
        self.log = os.path.join(self.dir, "logs", "run.jsonl")
        self.profile = AgentProfile(name="test", system_prompt="You are a test agent.", tools=dict(BUILTIN_TOOLS),
                                    path_policy=PathPolicy(roots=(self.dir,)))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def with_tools(self, tools):
        return AgentProfile(self.profile.name, self.profile.system_prompt, tools,
                            path_policy=self.profile.path_policy)

    def path(self, name):
        return os.path.join(self.dir, name)


class ValidateArgsTests(unittest.TestCase):
    SCHEMA = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "offset": {"type": "integer"},
            "ratio": {"type": "number"},
            "flag": {"type": "boolean"},
            "items": {"type": "array"},
            "opts": {"type": "object"},
        },
        "required": ["path"],
    }

    def test_valid(self):
        self.assertIsNone(validate_args({"path": "a", "offset": 3, "ratio": 1, "flag": True,
                                         "items": [], "opts": {}}, self.SCHEMA))
        self.assertIsNone(validate_args({"path": "a", "ratio": 0.5}, self.SCHEMA))

    def test_every_kind_of_bad_argument(self):
        cases = {
            "not an object": (["a"], "object"),
            "missing required": ({}, "missing required"),
            "unknown argument": ({"path": "a", "evil": 1}, "unknown"),
            "string as integer": ({"path": "a", "offset": "3"}, "offset"),
            "bool as integer": ({"path": "a", "offset": True}, "offset"),
            "float as integer": ({"path": "a", "offset": 1.5}, "offset"),
            "bool as number": ({"path": "a", "ratio": False}, "ratio"),
            "int as string": ({"path": 7}, "path"),
            "null value": ({"path": None}, "path"),
            "int as boolean": ({"path": "a", "flag": 1}, "flag"),
            "dict as array": ({"path": "a", "items": {}}, "items"),
            "list as object": ({"path": "a", "opts": []}, "opts"),
        }
        for label, (args, expected) in cases.items():
            with self.subTest(label):
                err = validate_args(args, self.SCHEMA)
                self.assertIsNotNone(err)
                self.assertIn(expected, err)


class ExecuteTests(RunCase):
    def test_unknown_tool_lists_available(self):
        r = execute(call("rm_rf", path="/"), self.profile)
        self.assertTrue(r.is_error)
        self.assertIn("unknown tool 'rm_rf'", r.text)
        self.assertIn("list_dir", r.text)
        self.assertIn("read_file", r.text)

    def test_bad_args_is_error_result(self):
        r = execute(call("read_file", path=3), self.profile)
        self.assertTrue(r.is_error)
        self.assertIn("path", r.text)

    def test_tool_that_raises_names_only_the_type(self):
        def boom(path):
            raise ValueError("internal detail /home/me/.secret")

        tools = {"boom": Tool("boom", boom, "explodes", {"type": "object",
                 "properties": {"path": {"type": "string"}}, "required": ["path"]}, access="read")}
        r = execute(call("boom", path="x"), self.with_tools(tools))
        self.assertTrue(r.is_error)
        self.assertIn("ValueError", r.text)
        self.assertNotIn("secret", r.text)

    def test_tool_returning_wrong_type(self):
        tools = {"bad": Tool("bad", lambda path: "plain string", "bad", {"type": "object",
                 "properties": {"path": {"type": "string"}}, "required": ["path"]}, access="read")}
        r = execute(call("bad", path="x"), self.with_tools(tools))
        self.assertTrue(r.is_error)

    def test_schemas_shape(self):
        s = schemas(self.profile.tools)
        self.assertEqual(sorted(x["name"] for x in s), ["list_dir", "read_file"])
        for x in s:
            self.assertEqual(set(x), {"name", "description", "parameters"})


class RunTaskTests(RunCase):
    def test_happy_path(self):
        with open(self.path("a.txt"), "w", encoding="utf-8") as f:
            f.write("alpha")
        llm = FakeLLM([
            reply("look", call("list_dir", "c1", path=self.dir)),
            reply("read", call("read_file", "c2", path=self.path("a.txt"))),
            reply("The file says alpha."),
        ])
        res = run_task(llm, self.profile, "What is in a.txt?", self.log)
        self.assertIsInstance(res, RunResult)
        self.assertEqual(res.status, "done")
        self.assertEqual(res.text, "The file says alpha.")
        self.assertEqual((res.iterations, res.tool_calls), (3, 2))
        roles = [m["role"] for m in res.messages]
        self.assertEqual(roles, ["user", "assistant", "tool", "assistant", "tool", "assistant"])
        assert_paired(self, res.messages)
        self.assertIn("a.txt", res.messages[2]["content"])
        self.assertEqual(res.messages[4]["content"], "alpha")
        # FakeLLM saw the system prompt and tool schemas
        system, _, tool_schemas = llm.calls[0]
        self.assertEqual(system, "You are a test agent.")
        self.assertEqual(len(tool_schemas), 2)
        log = read_log(self.log)
        self.assertEqual([e["event"] for e in log], ["iteration"] * 3 + ["run_end"])
        self.assertEqual(log[-1]["status"], "done")
        self.assertTrue(all(e["run_id"] == res.run_id for e in log))

    def test_lessons_reach_first_message(self):
        llm = FakeLLM([reply("ok")])
        res = run_task(llm, self.profile, "task", self.log, lessons="avoid X")
        self.assertIn("avoid X", res.messages[0]["content"])
        self.assertIn("task", res.messages[0]["content"])

    def test_hallucinated_tool_then_recovery(self):
        with open(self.path("a.txt"), "w", encoding="utf-8") as f:
            f.write("alpha")
        llm = FakeLLM([
            reply("", call("open_file", "c1", path=self.path("a.txt"))),
            lambda msgs: (self.assertIn("unknown tool", msgs[-1]["content"]) or
                          reply("", call("read_file", "c2", path=self.path("a.txt")))),
            reply("alpha"),
        ])
        res = run_task(llm, self.profile, "read a.txt", self.log)
        self.assertEqual(res.status, "done")
        self.assertTrue(res.messages[2]["is_error"])
        self.assertFalse(res.messages[4]["is_error"])
        assert_paired(self, res.messages)

    def test_bad_arguments_are_returned_not_raised(self):
        llm = FakeLLM([
            reply("", call("read_file", "c1"), call("read_file", "c2", path=1),
                  call("read_file", "c3", path="x", offset=True), call("list_dir", "c4", path="x", deep=1)),
            reply("gave up"),
        ])
        res = run_task(llm, self.profile, "t", self.log)
        self.assertEqual(res.status, "done")
        tool_msgs = [m for m in res.messages if m["role"] == "tool"]
        self.assertEqual(len(tool_msgs), 4)
        self.assertTrue(all(m["is_error"] for m in tool_msgs))
        assert_paired(self, res.messages)

    def test_iteration_cap(self):
        profile = AgentProfile("t", "s", dict(BUILTIN_TOOLS), Limits(max_iterations=3, max_tool_calls=100),
                               path_policy=PathPolicy(roots=(self.dir,)))
        llm = FakeLLM([reply("", call("list_dir", f"c{i}", path=self.dir)) for i in range(3)])
        res = run_task(llm, profile, "loop forever", self.log)
        self.assertEqual(res.status, "stopped_iterations")
        self.assertEqual(res.iterations, 3)
        self.assertEqual(len(llm.calls), 3)  # no extra LLM call after the cap
        assert_paired(self, res.messages)
        self.assertEqual(read_log(self.log)[-1]["status"], "stopped_iterations")

    def test_default_limits_are_25(self):
        self.assertEqual((Limits().max_iterations, Limits().max_tool_calls), (25, 25))

    def test_tool_call_cap_with_ten_calls_per_reply(self):
        def ten(k):
            return reply("", *[call("list_dir", f"r{k}c{i}", path=self.dir) for i in range(10)])

        # Identical calls would trip the stuck detector's identical-success rule first (M4);
        # raise that threshold here so this test isolates the tool-call cap.
        profile = AgentProfile("t", "s", dict(BUILTIN_TOOLS), Limits(stuck_identical_success=1000),
                               path_policy=PathPolicy(roots=(self.dir,)))
        llm = FakeLLM([ten(1), ten(2), ten(3)])
        res = run_task(llm, profile, "spam", self.log)
        self.assertEqual(res.status, "stopped_tool_calls")
        self.assertEqual(res.tool_calls, 25)
        self.assertEqual(len(llm.calls), 3)
        assert_paired(self, res.messages)
        tool_msgs = [m for m in res.messages if m["role"] == "tool"]
        self.assertEqual(len(tool_msgs), 30)
        self.assertEqual(sum(m["is_error"] for m in tool_msgs), 5)
        self.assertIn("not executed", tool_msgs[-1]["content"])

    def test_log_stays_small_for_large_file(self):
        with open(self.path("big.txt"), "w", encoding="utf-8") as f:
            f.write("y" * 50_000)
        llm = FakeLLM([reply("", call("read_file", "c1", path=self.path("big.txt"))), reply("done")])
        res = run_task(llm, self.profile, "read big", self.log)
        self.assertEqual(res.status, "done")
        self.assertLess(os.path.getsize(self.log), 4_000)
        entry = read_log(self.log)[0]
        tool = entry["tools"][0]
        self.assertEqual(tool["text_len"], 20_000)
        self.assertLessEqual(len(tool["preview"]), 300)
        self.assertEqual(set(entry["input_ref"]), {"count", "sha1"})

    def test_llm_raising_still_ends_run(self):
        def explode(msgs):
            raise ConnectionError("api key sk-should-not-leak")

        llm = FakeLLM([reply("", call("list_dir", "c1", path=self.dir)), explode])
        res = run_task(llm, self.profile, "t", self.log)
        self.assertEqual(res.status, "error")
        self.assertIn("ConnectionError", res.text)
        self.assertNotIn("sk-should-not-leak", res.text)
        assert_paired(self, res.messages)
        log = read_log(self.log)
        self.assertEqual(log[-1]["event"], "run_end")
        self.assertEqual(log[-1]["status"], "error")
        with open(self.log, encoding="utf-8") as f:
            self.assertNotIn("sk-should-not-leak", f.read())

    def test_adapter_error_reason_is_shown_redacted_and_capped(self):
        # An adapter's own LLMCallError is worded on purpose, so its reason is shown: in the result,
        # the run log, and the heartbeat. Still redacted and capped, like everything else shown.
        from agentkit.loop import LLMCallError

        def refuse(msgs):
            raise LLMCallError("provider answered HTTP 404: model gone; key sk-test-secret " + "z" * 900)

        profile = dataclasses.replace(self.profile, redact_patterns=(re.escape("sk-test-secret"),))
        lines = []
        res = run_task(FakeLLM([refuse]), profile, "t", self.log, on_tool=lines.append)
        self.assertEqual(res.status, "error")
        self.assertIn("HTTP 404: model gone", res.text)
        self.assertLessEqual(len(res.text), 400)
        self.assertEqual(len(lines), 1)
        self.assertIn("model gone", lines[0])
        with open(self.log, encoding="utf-8") as f:
            logged = f.read()
        self.assertIn("model gone", logged)
        self.assertIn("model gone", read_log(self.log)[0]["reply"]["message"])
        for shown in (res.text, lines[0], logged):
            self.assertNotIn("sk-test-secret", shown)

    def test_redaction_failing_falls_back_to_the_type_name(self):
        from unittest import mock

        from agentkit import loop
        from agentkit.loop import LLMCallError

        def refuse(msgs):
            raise LLMCallError("raw reason sk-raw-secret")

        real = loop.redact
        calls = []

        def flaky(text, extra=()):
            calls.append(text)
            if len(calls) == 1:
                raise ValueError("redactor broke")
            return real(text, extra)

        with mock.patch.object(loop, "redact", flaky):
            res = run_task(FakeLLM([refuse]), self.profile, "t", self.log)
        self.assertEqual(res.text, "LLM call failed with LLMCallError")
        with open(self.log, encoding="utf-8") as f:
            self.assertNotIn("sk-raw-secret", f.read())

    def test_provider_unavailable_ends_with_its_own_status(self):
        from agentkit.loop import LLMCallError, LLMUnavailable

        def down(msgs):
            raise LLMUnavailable("provider answered HTTP 503")

        def bad_reply(msgs):
            raise LLMCallError("model stopped with 'length'")

        res = run_task(FakeLLM([reply("", call("list_dir", "c1", path=self.dir)), down]), self.profile, "t",
                       self.log)
        self.assertEqual(res.status, "unavailable")
        self.assertIn("HTTP 503", res.text)
        assert_paired(self, res.messages)
        self.assertEqual(read_log(self.log)[-1]["status"], "unavailable")
        self.assertEqual(run_task(FakeLLM([bad_reply]), self.profile, "t", self.log).status, "error")

    def test_heartbeat_failure_does_not_break_an_error_run(self):
        from agentkit.loop import LLMCallError

        def refuse(msgs):
            raise LLMCallError("nope")

        def broken(line):
            raise OSError("console gone")

        res = run_task(FakeLLM([refuse]), self.profile, "t", self.log, on_tool=broken)
        self.assertEqual(res.status, "error")

    def test_every_adapter_error_is_an_llm_call_error(self):
        from agentkit import llm_anthropic, llm_ollama, llm_openai_compat
        from agentkit.loop import LLMCallError
        for module in (llm_anthropic, llm_ollama, llm_openai_compat):
            with self.subTest(module=module.__name__):
                self.assertTrue(issubclass(module.LLMError, LLMCallError))

    def test_fake_llm_exhausted_raises_assertion(self):
        llm = FakeLLM([])
        with self.assertRaises(AssertionError):
            llm("s", [], [])



class ToolHeartbeatTests(unittest.TestCase):
    def test_on_tool_reports_and_a_broken_callback_is_ignored(self):
        import tempfile
        from agentkit.loop import run_task
        from agentkit.profile import AgentProfile
        from agentkit.testing import FakeLLM
        from agentkit.tools import BUILTIN_TOOLS
        seen = []
        base = tempfile.mkdtemp(prefix="keel-beat-")
        llm = FakeLLM([LLMReply("", [ToolCall("a", "list_dir", {"path": "."}), ToolCall("b", "nope", {})]),
                       LLMReply("done")])
        prof = AgentProfile("t", "s", dict(BUILTIN_TOOLS), path_policy=PathPolicy(roots=(os.path.realpath(base),)))
        run_task(llm, prof, "task", os.path.join(base, "log.jsonl"), on_tool=seen.append)
        self.assertEqual(seen, ["list_dir . -> ok", "nope -> denied"])

        def broken(line):
            raise RuntimeError("x")
        llm = FakeLLM([LLMReply("", [ToolCall("a", "list_dir", {"path": "."})]), LLMReply("done")])
        self.assertEqual(run_task(llm, prof, "task", os.path.join(base, "log2.jsonl"), on_tool=broken).status, "done")

    def test_paths_inside_a_root_are_shown_relative(self):
        # Real triage run: the model passes absolute paths, and full paths made every line long.
        import tempfile
        from agentkit.loop import run_task
        from agentkit.profile import AgentProfile
        from agentkit.testing import FakeLLM
        from agentkit.tools import BUILTIN_TOOLS
        base = os.path.realpath(tempfile.mkdtemp(prefix="keel-beat-"))
        os.makedirs(os.path.join(base, "a"))
        with open(os.path.join(base, "a", "b.txt"), "w") as f:
            f.write("x")
        outside = os.path.join(os.path.dirname(base), "elsewhere.txt")
        seen = []
        llm = FakeLLM([LLMReply("", [ToolCall("1", "read_file", {"path": os.path.join(base, "a", "b.txt")}),
                                     ToolCall("2", "list_dir", {"path": base}),
                                     ToolCall("3", "read_file", {"path": outside})]),
                       LLMReply("done")])
        prof = AgentProfile("t", "s", dict(BUILTIN_TOOLS), path_policy=PathPolicy(roots=(base,)))
        run_task(llm, prof, "task", os.path.join(base, "log.jsonl"), on_tool=seen.append)
        self.assertEqual(seen, ["read_file a/b.txt -> ok", "list_dir . -> ok",
                                f"read_file {outside} -> denied"])

    def test_bad_arguments_and_a_crashed_tool_are_not_shown_as_denied(self):
        # Real run: "list_dir ... -> denied" for a malformed call read like a security event.
        # "denied" now means only that the gate (or a human) said no; the decision is unchanged.
        import tempfile
        from agentkit.loop import execute_with_decision, run_task
        from agentkit.profile import AgentProfile
        from agentkit.testing import FakeLLM
        from agentkit.tools import BUILTIN_TOOLS, Tool

        def boom(path):
            raise RuntimeError("x")
        base = os.path.realpath(tempfile.mkdtemp(prefix="keel-beat-"))
        tools = dict(BUILTIN_TOOLS, crash=Tool("crash", boom, "d", {"type": "object", "properties": {
            "path": {"type": "string"}}, "required": ["path"]}, access="read"))
        prof = AgentProfile("t", "s", tools, path_policy=PathPolicy(roots=(base,)))
        calls = [ToolCall("1", "list_dir", {"path": 5}), ToolCall("2", "list_dir", {}),
                 ToolCall("3", "crash", {"path": "."}), ToolCall("4", "nope", {}),
                 ToolCall("5", "read_file", {"path": os.path.join(os.path.dirname(base), "x")})]
        seen = []
        run_task(FakeLLM([LLMReply("", calls), LLMReply("done")]), prof, "task",
                 os.path.join(base, "log.jsonl"), on_tool=seen.append)
        self.assertEqual(seen[:4], ["list_dir 5 -> bad arguments", "list_dir -> bad arguments",
                                    "crash . -> error", "nope -> denied"])
        self.assertTrue(seen[4].endswith(" -> denied"))
        for call in calls[:3]:  # the gate's answer for these is still deny
            self.assertEqual(execute_with_decision(call, prof)[1].kind, "deny")


if __name__ == "__main__":
    unittest.main()
