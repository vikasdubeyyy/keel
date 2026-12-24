"""Tests for agentkit.output.capture and the run_command tool (byte cap, timeout, tree kill,
head+tail, spill file, redaction, environment allowlist)."""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

from agentkit.commands import CommandPolicy, child_env
from agentkit.loop import LLMReply, ToolCall, execute, run_task
from agentkit.output import capture
from agentkit.paths import PathPolicy
from agentkit.profile import AgentProfile, Limits
from agentkit.testing import FakeLLM
from agentkit.tools import BUILTIN_TOOLS, COMMAND_TOOLS

PY = sys.executable


def py(code):
    return [PY, "-c", code]


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.cwd = tempfile.mkdtemp(prefix="keel-cap-")
        self.env = child_env(())

    def tearDown(self):
        shutil.rmtree(self.cwd, ignore_errors=True)

    def run_py(self, code, timeout=30, max_bytes=1_000_000):
        return capture(py(code), self.cwd, self.env, timeout, max_bytes)

    def test_simple_output_and_exit_code(self):
        c = self.run_py("import sys; print('hello'); sys.exit(3)")
        self.assertEqual(c.exit_code, 3)
        self.assertEqual(c.data.strip(), b"hello")
        self.assertFalse(c.timed_out or c.overflowed)

    def test_stderr_is_merged(self):
        c = self.run_py("import sys; sys.stderr.write('oops\\n')")
        self.assertIn(b"oops", c.data)

    def test_stdin_is_closed(self):
        c = self.run_py("import sys; print(len(sys.stdin.read()))", timeout=10)
        self.assertFalse(c.timed_out)
        self.assertEqual(c.data.strip(), b"0")

    def test_huge_output_is_capped_while_reading(self):
        start = time.perf_counter()
        c = self.run_py("import sys\nwhile True: sys.stdout.write('x' * 65536)", max_bytes=1_000_000)
        self.assertTrue(c.overflowed)
        self.assertEqual(len(c.data), 1_000_000)
        self.assertGreater(c.total_bytes, 1_000_000)
        self.assertLess(time.perf_counter() - start, 15)

    def test_hung_process_is_killed(self):
        start = time.perf_counter()
        c = self.run_py("import time; print('started', flush=True); time.sleep(120)", timeout=1)
        self.assertTrue(c.timed_out)
        self.assertIn(b"started", c.data)
        self.assertLess(time.perf_counter() - start, 15)

    def test_hung_grandchild_holding_the_pipe(self):
        code = ("import subprocess, sys, time\n"
                "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                "time.sleep(120)")
        start = time.perf_counter()
        c = self.run_py(code, timeout=1)
        self.assertTrue(c.timed_out)
        self.assertLess(time.perf_counter() - start, 20)

    def test_launch_failure_is_reported_not_raised(self):
        c = capture([os.path.join(self.cwd, "missing.exe")], self.cwd, self.env, 5, 1000)
        self.assertIsNone(c.exit_code)
        self.assertTrue(c.error)

    def test_env_allowlist(self):
        with mock.patch.dict(os.environ, {"KEEL_TEST_API_KEY": "should-not-pass", "KEEL_PLAIN": "x"}):
            env = child_env(("KEEL_PLAIN",))
            self.assertNotIn("KEEL_TEST_API_KEY", env)
            self.assertEqual(env["KEEL_PLAIN"], "x")
            c = capture(py("import os; print(os.environ.get('KEEL_TEST_API_KEY'))"), self.cwd, env, 10, 1000)
        self.assertEqual(c.data.strip(), b"None")

    def test_child_env_drops_secret_names_even_if_requested(self):
        with mock.patch.dict(os.environ, {"KEEL_DEMO_API_KEY": "should-not-pass"}):
            self.assertNotIn("KEEL_DEMO_API_KEY", child_env(("KEEL_DEMO_API_KEY",)))

    def test_secret_looking_passthrough_rejected(self):
        for name in ("ANTHROPIC_API_KEY", "GITHUB_TOKEN", "DB_PASSWORD", "MY_SECRET", "AWS_CREDENTIALS"):
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    CommandPolicy(env_passthrough=(name,))


class RunCommandTests(unittest.TestCase):
    """run_command through execute()/run_task with an exact-shape allowlist."""

    HUGE = "import sys\nfor _ in range(200): sys.stdout.write('line ' * 2000 + '\\n')"
    GIANT_LINE = "import sys; sys.stdout.write('y' * 3_000_000)"
    SECRETS = ("import sys\n"
               "print('-----BEGIN RSA PRIVATE KEY-----'); print('MIIE' + 'pAIBAAK' * 10)\n"
               "print('-----END RSA PRIVATE KEY-----')\n"
               "sys.stdout.write('filler\\n' * 50000)\n"
               "print('key ' + 'AKIA' + 'Q7XZ3KJ5M2N8P4R6' + ' in the middle')\n"
               "sys.stdout.write('filler\\n' * 50000)\n"
               "print('pass' + 'word=' + 'hunter' + '2secret')")
    CWD = "import os; print(os.getcwd())"
    SLEEP = "import time; time.sleep(120)"

    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="keel-runcmd-")
        self.root = os.path.join(self.base, "work")
        os.makedirs(self.root)
        self.log = os.path.join(self.base, "runs", "run.jsonl")
        shapes = tuple(("py", "-c", code) for code in
                       (self.HUGE, self.GIANT_LINE, self.SECRETS, self.CWD, self.SLEEP))
        self.profile = AgentProfile(
            name="t", system_prompt="s", tools={**BUILTIN_TOOLS, **COMMAND_TOOLS},
            limits=Limits(command_timeout_s=2, output_max_bytes=5_000_000,
                          output_head_chars=2000, output_tail_chars=2000),
            path_policy=PathPolicy(roots=(self.root,)),
            command_policy=CommandPolicy(allowed=shapes, executables={"py": PY}))

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def call(self, code, call_id="c1"):
        return ToolCall(call_id, "run_command", {"argv": ["py", "-c", code]})

    def run_one(self, code):
        llm = FakeLLM([LLMReply("", [self.call(code)]), LLMReply("done")])
        res = run_task(llm, self.profile, "run it", self.log)
        self.assertEqual(res.status, "done")
        return res, res.messages[2]

    def spill_files(self):
        found = []
        for dirpath, _, files in os.walk(os.path.join(self.base, "runs")):
            found += [os.path.join(dirpath, f) for f in files if f.endswith(".txt")]
        return found

    def test_runs_in_workspace_root(self):
        _, msg = self.run_one(self.CWD)
        self.assertFalse(msg["is_error"])
        self.assertIn(os.path.normcase(os.path.realpath(self.root)), os.path.normcase(msg["content"]))
        self.assertIn("exit code: 0", msg["content"])

    def test_huge_output_head_tail_and_pointer(self):
        res, msg = self.run_one(self.HUGE)
        self.assertLess(len(msg["content"]), 6000)
        self.assertIn("omitted", msg["content"])
        self.assertIn("[note]", msg["content"])
        files = self.spill_files()
        self.assertEqual(len(files), 1)
        self.assertIn(os.path.basename(files[0]), msg["content"])
        with open(files[0], encoding="utf-8") as f:
            self.assertEqual(f.read().count("\n"), 200)

    def test_one_giant_line(self):
        _, msg = self.run_one(self.GIANT_LINE)
        self.assertLess(len(msg["content"]), 6000)
        self.assertIn("y" * 1000, msg["content"])
        with open(self.spill_files()[0], encoding="utf-8") as f:
            self.assertEqual(len(f.read()), 3_000_000)

    def test_output_cap_kills_and_reports(self):
        p = self.profile
        small = AgentProfile(p.name, p.system_prompt, p.tools,
                             limits=Limits(command_timeout_s=10, output_max_bytes=100_000,
                                           output_head_chars=500, output_tail_chars=500),
                             path_policy=p.path_policy, command_policy=p.command_policy)
        r = execute(self.call(self.HUGE), small, output_dir=os.path.join(self.base, "out"))
        self.assertTrue(r.is_error)
        self.assertIn("exceeded", r.text)

    def test_timeout_reported_as_error(self):
        start = time.perf_counter()
        _, msg = self.run_one(self.SLEEP)
        self.assertTrue(msg["is_error"])
        self.assertIn("timed out", msg["content"])
        self.assertLess(time.perf_counter() - start, 20)

    def test_secrets_never_reach_messages_log_or_spill(self):
        res, msg = self.run_one(self.SECRETS)
        with open(self.log, encoding="utf-8") as f:
            log_text = f.read()
        spill = self.spill_files()
        self.assertEqual(len(spill), 1)
        with open(spill[0], encoding="utf-8") as f:
            spill_text = f.read()
        for where, text in (("messages", json.dumps(res.messages)), ("log", log_text), ("spill", spill_text)):
            # Contiguous forms only exist in the child's output, never in the argv (which is logged).
            for secret in ("pAIBAAKpAIBAAK", "AKIAQ7XZ3KJ5M2N8P4R6", "hunter2secret"):
                with self.subTest(where=where, secret=secret):
                    self.assertNotIn(secret, text)
        self.assertIn("[REDACTED", msg["content"])
        self.assertIn("in the middle", spill_text)

    def test_no_output_dir_still_works(self):
        r = execute(self.call(self.HUGE), self.profile)
        self.assertFalse(r.is_error)
        self.assertIn("not saved", r.note)


if __name__ == "__main__":
    unittest.main()
