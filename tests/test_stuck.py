"""Tests for agentkit.stuck (detector rules) and its integration in run_task."""

import json
import os
import shutil
import sys
import tempfile
import unittest

from agentkit.commands import CommandPolicy
from agentkit.loop import LLMReply, ToolCall, run_task
from agentkit.paths import PathPolicy
from agentkit.profile import AgentProfile, Limits
from agentkit.stuck import StuckDetector, StuckPolicy, default_normalize, fingerprint
from agentkit.testing import FakeLLM
from agentkit.tools import BUILTIN_TOOLS, Tool, ToolResult


def det(**limits):
    return StuckDetector(StuckPolicy(), Limits(**limits))


def fail(d, action="a", text="boom"):
    return d.observe("tool", {"x": action}, text, True)


def ok(d, action="a", text="fine"):
    return d.observe("tool", {"x": action}, text, False)


class FingerprintTests(unittest.TestCase):
    def test_volatile_bits_scrubbed(self):
        a = "failed at 2026-11-22T10:15:03Z after 1.234 s (12 ms) id 3f2a9c1e-1111-2222-3333-444455556666"
        b = "failed at 2025-01-01T23:59:59Z after 99.9 s (7 ms) id 00000000-aaaa-bbbb-cccc-dddddddddddd"
        self.assertEqual(fingerprint(a, ()), fingerprint(b, ()))

    def test_meaningful_numbers_kept(self):
        self.assertNotEqual(fingerprint("expected 12345678 but was 12345679", ()),
                            fingerprint("expected 12345678 but was 12345670", ()))
        self.assertNotEqual(fingerprint("line 41", ()), fingerprint("line 42", ()))

    def test_hex_scrubbed_only_with_letters(self):
        self.assertEqual(fingerprint("obj@1a2b3c4d5e", ()), fingerprint("obj@9f8e7d6c5b", ()))

    def test_extra_scrub_patterns(self):
        self.assertEqual(fingerprint("run 17 done", (r"run \d+",)), fingerprint("run 99 done", (r"run \d+",)))

    def test_default_normalize_is_order_independent(self):
        self.assertEqual(default_normalize("t", {"a": 1, "b": 2}), default_normalize("t", {"b": 2, "a": 1}))
        self.assertNotEqual(default_normalize("t", {"a": 1}), default_normalize("u", {"a": 1}))


class RuleATests(unittest.TestCase):
    def test_same_action_same_error_three_times(self):
        d = det()
        self.assertIsNone(fail(d)[0])
        self.assertIsNone(fail(d)[0])
        sig = fail(d)[0]
        self.assertEqual((sig.rule, sig.count), ("repeat", 3))

    def test_new_error_resets(self):
        d = det()
        for kind in "ABCDE":
            self.assertIsNone(fail(d, text=f"error kind {kind}")[0])
        self.assertIsNone(fail(d, text="error kind E")[0])  # E twice: count 2 of 3
        self.assertEqual(fail(d, text="error kind E")[0].rule, "repeat")

    def test_success_of_same_action_resets(self):
        d = det()
        fail(d), fail(d), ok(d)
        self.assertIsNone(fail(d)[0])
        self.assertIsNone(fail(d)[0])

    def test_other_successes_do_not_reset(self):
        d = det()
        fail(d), ok(d, "read1")
        fail(d), ok(d, "read2")
        self.assertEqual(fail(d)[0].rule, "repeat")

    def test_interleaved_actions(self):
        d = det()
        for _ in range(2):
            self.assertIsNone(fail(d, "A")[0])
            self.assertIsNone(fail(d, "B")[0])
        self.assertEqual(fail(d, "A")[0].rule, "repeat")

    def test_warning_at_threshold_minus_one(self):
        d = det()
        self.assertEqual(fail(d)[1], "")
        warn = fail(d)[1]
        self.assertIn("2nd", warn)
        self.assertIn("stops at 3", warn)


class BackstopTests(unittest.TestCase):
    def test_consecutive_errors(self):
        d = det()
        signals = [fail(d, action=f"act{i}", text=f"err {chr(65 + i)}")[0] for i in range(8)]
        self.assertTrue(all(s is None for s in signals[:7]))
        self.assertEqual(signals[7].rule, "consecutive_errors")

    def test_total_errors_with_successes_between(self):
        d = det()
        sig = None
        for i in range(15):
            sig = fail(d, action=f"act{i}", text=f"err {chr(65 + i)}")[0]
            if i < 14:
                self.assertIsNone(sig)
            ok(d, action=f"other{i}")
        self.assertEqual(sig.rule, "total_errors")

    def test_identical_success(self):
        d = det()
        results = [ok(d, "same-file", "same text") for _ in range(4)]
        self.assertTrue(all(r[0] is None for r in results[:3]))
        self.assertIn("stops at 4", results[2][1])
        self.assertEqual(results[3][0].rule, "identical_success")

    def test_same_file_different_offsets_is_not_identical(self):
        d = det()
        for i in range(10):
            self.assertIsNone(d.observe("read_file", {"path": "f", "offset": i * 100}, "text", False)[0])

    def test_thresholds_come_from_limits(self):
        d = det(stuck_repeat=2)
        fail(d)
        self.assertEqual(fail(d)[0].rule, "repeat")


# ------------------------------------------------------------------ loop integration

class LoopCase(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="keel-stuck-")
        self.root = os.path.join(self.base, "work")
        os.makedirs(self.root)
        with open(os.path.join(self.root, "a.txt"), "w") as f:
            f.write("alpha")
        self.log = os.path.join(self.base, "run.jsonl")
        self.outputs = []

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def fake_command(self, argv, ctx):
        text, is_error = self.outputs.pop(0)
        return ToolResult(text=text, is_error=is_error)

    def profile(self, stuck=None, shapes=(("build", "go"),)):
        tool = Tool("run_command", self.fake_command, "fake build",
                    {"type": "object", "properties": {"argv": {"type": "array"}}, "required": ["argv"]},
                    access="command", command_arg="argv")
        kwargs = {"stuck": stuck} if stuck else {}
        return AgentProfile("t", "s", {**BUILTIN_TOOLS, "run_command": tool},
                            path_policy=PathPolicy(roots=(self.root,)),
                            command_policy=CommandPolicy(allowed=tuple(shapes), executables={"build": sys.executable}),
                            **kwargs)

    def build(self, call_id, argv=("build", "go")):
        return ToolCall(call_id, "run_command", {"argv": list(argv)})


class LoopTests(LoopCase):
    def test_stops_after_three_identical_failures(self):
        self.outputs = [("exit code: 1\nBUILD FAILED in 1.2 s", True),
                        ("exit code: 1\nBUILD FAILED in 3.4 s", True),
                        ("exit code: 1\nBUILD FAILED in 0.9 s", True)]
        llm = FakeLLM([LLMReply("", [self.build(f"c{i}")]) for i in range(3)])
        res = run_task(llm, self.profile(), "build it", self.log)
        self.assertEqual(res.status, "stopped_stuck")
        self.assertEqual(len(llm.calls), 3)
        self.assertEqual(res.stuck.rule, "repeat")
        self.assertIn("stops at 3", res.messages[4]["content"])  # warning on the 2nd failure
        with open(self.log, encoding="utf-8") as f:
            end = [json.loads(line) for line in f][-1]
        self.assertEqual(end["status"], "stopped_stuck")
        self.assertEqual(end["stuck"]["rule"], "repeat")

    def test_new_error_each_time_keeps_going(self):
        self.outputs = [(f"exit code: 1\nerror in test{n}", True) for n in "ABC"]
        llm = FakeLLM([LLMReply("", [self.build(f"c{i}")]) for i in range(3)] + [LLMReply("giving up")])
        res = run_task(llm, self.profile(), "build it", self.log)
        self.assertEqual(res.status, "done")
        self.assertIsNone(res.stuck)

    def test_remaining_calls_in_reply_not_executed(self):
        self.outputs = [("exit code: 1\nsame", True)] * 3
        calls = [self.build(f"c{i}") for i in range(3)] + [ToolCall("r", "read_file", {"path": "a.txt"})]
        llm = FakeLLM([LLMReply("", calls)])
        res = run_task(llm, self.profile(), "x", self.log)
        self.assertEqual(res.status, "stopped_stuck")
        last = res.messages[-1]
        self.assertEqual(last["tool_call_id"], "r")
        self.assertIn("not executed", last["content"])
        self.assertNotIn("alpha", last["content"])
        self.assertEqual(res.tool_calls, 3)

    def test_repeated_denial_is_stuck(self):
        calls = [self.build(f"c{i}", ("build", "other")) for i in range(3)]
        llm = FakeLLM([LLMReply("", [c]) for c in calls])
        res = run_task(llm, self.profile(), "x", self.log)
        self.assertEqual(res.status, "stopped_stuck")

    def test_repeated_unknown_tool_is_stuck(self):
        llm = FakeLLM([LLMReply("", [ToolCall(f"c{i}", "nope", {})]) for i in range(3)])
        res = run_task(llm, self.profile(), "x", self.log)
        self.assertEqual(res.status, "stopped_stuck")

    def test_repeated_bad_args_is_stuck(self):
        llm = FakeLLM([LLMReply("", [ToolCall(f"c{i}", "read_file", {"path": 1})]) for i in range(3)])
        res = run_task(llm, self.profile(), "x", self.log)
        self.assertEqual(res.status, "stopped_stuck")

    def test_rereading_same_file_is_stuck(self):
        llm = FakeLLM([LLMReply("", [ToolCall(f"c{i}", "read_file", {"path": "a.txt"})]) for i in range(4)])
        res = run_task(llm, self.profile(), "x", self.log)
        self.assertEqual(res.status, "stopped_stuck")
        self.assertEqual(res.stuck.rule, "identical_success")

    def test_detector_failure_fails_closed(self):
        def broken(tool, args):
            raise RuntimeError("bug")

        llm = FakeLLM([LLMReply("", [ToolCall("c1", "read_file", {"path": "a.txt"}),
                                     ToolCall("c2", "read_file", {"path": "a.txt"})])])
        res = run_task(llm, self.profile(stuck=StuckPolicy(normalize=broken)), "x", self.log)
        self.assertEqual(res.status, "error")
        self.assertEqual([m["tool_call_id"] for m in res.messages if m["role"] == "tool"], ["c1", "c2"])
        self.assertIn("not executed", res.messages[-1]["content"])
        self.assertNotIn("bug", json.dumps(res.messages))


if __name__ == "__main__":
    unittest.main()
