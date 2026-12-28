"""M8: a second profile, a read-only CI-failure triager, on the unchanged runner and gate.

The triager reads a CI log and the repo, and reports where the failure comes from as findings.
It has no write tools and no commands. Code checks the findings point at real lines.
"""

import json
import os
import shutil
import tempfile
import unittest

from agentkit.loop import LLMReply, ToolCall
from agentkit.paths import PathPolicy
from agentkit.runner import RunPaths, run_plan
from agentkit.state import StateStore
from agentkit.testing import FakeLLM
from profiles.triage.profile import CATEGORIES, build_profile, item_id_for

LOG = """\
============================= test session starts ==============================
collected 3 items
tests/test_calc.py ..F
=================================== FAILURES ===================================
___________________________________ test_add ___________________________________
    def test_add():
>       assert add(2, 2) == 4
E       assert 5 == 4
src/calc.py:2: AssertionError
token=ghp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
"""


class Router:
    def choose(self, kind, ctx):
        return "fake-model"


class TriageCase(unittest.TestCase):
    def setUp(self):
        base = tempfile.mkdtemp(prefix="keel-triage-")
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        self.repo = os.path.realpath(os.path.join(base, "repo"))
        os.makedirs(os.path.join(self.repo, "src"))
        os.makedirs(os.path.join(self.repo, "tests"))
        self.files = {"src/calc.py": "def add(a, b):\n    return a + b + 1\n",
                      "tests/test_calc.py": "from calc import add\n\ndef test_add():\n    assert add(2, 2) == 4\n"}
        for rel, text in self.files.items():
            with open(os.path.join(self.repo, *rel.split("/")), "w", encoding="utf-8") as f:
                f.write(text)
        self.logs = os.path.realpath(os.path.join(base, "ci"))
        os.makedirs(self.logs)
        self.log = os.path.join(self.logs, "build-123.log")
        with open(self.log, "w", encoding="utf-8") as f:
            f.write(LOG)
        self.paths = RunPaths(os.path.join(base, "runs"))
        self.llms = []
        self.scripts = []

    def factory(self, model):
        self.llms.append(FakeLLM(self.scripts.pop(0)))
        return self.llms[-1]

    def run_triage(self, log=None):
        profile = build_profile(self.repo, log or self.log)
        return run_plan(profile, self.factory, Router(), self.paths)

    def report(self, file="src/calc.py", line=2, category="test_failure", cid="f"):
        return LLMReply("", [ToolCall(cid, "report_finding", {
            "file": file, "line": line, "category": category, "description": "add() adds 1 extra"})])

    def read(self, path, cid="r"):
        return LLMReply("", [ToolCall(cid, "read_file", {"path": path})])

    def findings(self):
        if not os.path.exists(self.paths.findings):
            return []
        with open(self.paths.findings, encoding="utf-8") as f:
            return json.load(f)["findings"]

    def reasons(self):
        return {k: v["reason"] for k, v in StateStore(self.paths.state).load()["items"].items()}

    def repo_unchanged(self):
        for rel, text in self.files.items():
            with open(os.path.join(self.repo, *rel.split("/")), encoding="utf-8") as f:
                self.assertEqual(f.read(), text)


class ProfileShapeTests(TriageCase):
    def test_profile_is_read_only(self):
        p = build_profile(self.repo, self.log)
        self.assertEqual(sorted(p.tools), ["list_dir", "read_file", "search_text"])
        self.assertIsNone(p.command_policy)
        self.assertIsNone(p.path_policy.write_allow)
        self.assertEqual(p.path_policy.roots, PathPolicy(roots=(self.repo, self.logs)).roots)
        self.assertFalse(p.interactive)
        self.assertEqual(p.workflow.finding_policy.categories, CATEGORIES)

    def test_setup_check_needs_the_log(self):
        self.assertEqual(build_profile(self.repo, self.log).workflow.checks(), [("CI log", True, self.log)])
        missing = os.path.join(self.logs, "nope.log")
        [(name, ok, detail)] = build_profile(self.repo, missing).workflow.checks()
        self.assertFalse(ok)
        self.assertIn("--task-file", detail)

    def test_item_id_follows_log_content(self):
        same = os.path.join(self.logs, "copy.log")
        shutil.copy(self.log, same)
        self.assertEqual(item_id_for(self.log), item_id_for(same))
        with open(same, "a", encoding="utf-8") as f:
            f.write("more\n")
        self.assertNotEqual(item_id_for(self.log), item_id_for(same))


class TriageRunTests(TriageCase):
    def test_good_triage(self):
        self.scripts = [[self.read(self.log), self.read("src/calc.py", "r2"), self.report(),
                         LLMReply("Root cause: add() adds 1.")]]
        result = self.run_triage()
        self.assertEqual(list(result.outcomes.values()), ["success"], self.reasons())
        [f] = self.findings()
        self.assertEqual((f["file"], f["line"], f["category"], f["status"]), ("src/calc.py", 2, "test_failure", "unverified"))
        self.repo_unchanged()
        tool_text = " ".join(m["content"] for m in self.llms[0].calls[1][1] if m["role"] == "tool")
        self.assertIn("assert 5 == 4", tool_text)
        self.assertNotIn("ghp_aaaa", tool_text)  # secrets in CI logs are redacted before the model sees them

    def test_no_finding_is_not_done(self):
        self.scripts = [[self.read(self.log), LLMReply("It is probably flaky.")]] * 2
        result = self.run_triage()
        self.assertEqual(list(result.outcomes.values()), ["blocked"])
        self.assertIn("no finding", self.llms[1].calls[0][1][0]["content"])

    def test_finding_must_point_at_a_real_line(self):
        self.scripts = [[self.report(line=40), LLMReply("done")], [self.report(line=2), LLMReply("done")]]
        result = self.run_triage()
        self.assertEqual(list(result.outcomes.values()), ["success"])
        self.assertIn("line 40", self.llms[1].calls[0][1][0]["content"])

    def test_finding_must_name_a_file_not_a_folder(self):
        self.scripts = [[self.report(file="src", line=1), LLMReply("done")], [self.report(), LLMReply("done")]]
        result = self.run_triage()
        self.assertEqual(list(result.outcomes.values()), ["success"])
        self.assertIn("not a file in the repository", self.llms[1].calls[0][1][0]["content"])

    def test_writes_and_commands_do_not_exist(self):
        attempt = [LLMReply("", [
            ToolCall("w", "write_file", {"path": "src/calc.py", "content": "x"}),
            ToolCall("e", "edit_file", {"path": "src/calc.py", "old": "+ 1", "new": ""}),
            ToolCall("c", "run_command", {"argv": ["git", "status"]})]),
            self.report(), LLMReply("done")]
        self.scripts = [attempt]
        self.run_triage()
        msgs = [m for m in self.llms[0].calls[1][1] if m["role"] == "tool"]
        self.assertTrue(all("unknown tool" in m["content"] for m in msgs))
        self.repo_unchanged()

    def test_cannot_read_outside_repo_and_log_folder(self):
        outside = os.path.join(os.path.dirname(self.repo), "secret.txt")
        with open(outside, "w") as f:
            f.write("x")
        self.scripts = [[self.read(outside), self.report(), LLMReply("done")]]
        self.run_triage()
        first_tool = [m for m in self.llms[0].calls[1][1] if m["role"] == "tool"][0]
        self.assertIn("denied", first_tool["content"])

    def test_findings_only_in_the_primary_root(self):
        # Kernel limitation found in M8: the sink stores paths relative to the first root, so a
        # finding that points into the log folder is refused. Triage wants repo locations anyway.
        self.scripts = [[self.report(file=self.log, line=8, cid="f1"), self.report(), LLMReply("done")]]
        self.run_triage()
        first_tool = [m for m in self.llms[0].calls[1][1] if m["role"] == "tool"][0]
        self.assertIn("inside the workspace", first_tool["content"])
        self.assertEqual([f["file"] for f in self.findings()], ["src/calc.py"])

    def test_missing_log_blocks_without_calling_the_model(self):
        result = self.run_triage(log=os.path.join(self.logs, "nope.log"))
        self.assertEqual(list(result.outcomes.values()), ["blocked"])
        self.assertEqual(self.llms, [])
        [rec] = StateStore(self.paths.state).load()["items"].values()
        self.assertEqual(rec["block"]["release_condition"]["check"], "log_present")
        self.assertEqual(rec["attempts"], 0)

    def test_same_log_is_not_triaged_twice(self):
        self.scripts = [[self.report(), LLMReply("done")]]
        self.run_triage()
        self.assertEqual(list(self.run_triage().outcomes.values()), ["success"])
        self.assertEqual(len(self.llms), 1)


SUREFIRE_LOG = """\
[INFO] Running a.FooTest
[ERROR] a.FooTest.total -- Time elapsed: 0.01 s <<< FAILURE!
org.opentest4j.AssertionFailedError: expected: <207> but was: <199>
\tat a.FooTest.total(FooTest.java:5)
\tat a.Flight.setDistance(Flight.java:3)
[INFO] Results:
[ERROR] Failures:
[ERROR]   FooTest.total:5 expected: <207> but was: <199>
[ERROR]   BarTest$Inner.avg:4 expected: <560.666> but was: <547.6666666666666>
[ERROR] Errors:
[ERROR]   BarTest.flaky
[ERROR]   Run 1: BarTest.flaky:6 NullPointer
[ERROR] Tests run: 3, Failures: 2, Errors: 1, Skipped: 0
[ERROR] /home/runner/work/a/src/main/java/a/Flight.java:[3,9] cannot find symbol
"""


class SymptomLineTests(TriageCase):
    """Two real runs on labs/airport: the model reported the failing assertions' own lines, which
    the log's Surefire summary already names, and code called it done. Findings that only restate
    those lines now fail with a lesson; one finding beyond them is enough. Stack frames do not
    count (a frame can be the cause), and a log without a Surefire summary changes nothing."""

    def setUp(self):
        super().setUp()
        java = {"src/test/java/a/FooTest.java": "package a;\nclass FooTest {\n  @Test\n  void total() {\n"
                                                 "    assertEquals(207, points());\n  }\n}\n",
                "src/test/java/a/BarTest.java": "package a;\nclass BarTest {\n  class Inner {\n"
                                                 "    void avg() { assertEquals(1, 2); }\n  }\n"
                                                 "  void flaky() { x(); }\n}\n",
                "src/main/java/a/Flight.java": "package a;\nclass Flight {\n  int d; void setDistance(int x) "
                                                "{ d = Math.min(x, 900); }\n}\n"}
        for rel, text in java.items():
            os.makedirs(os.path.dirname(os.path.join(self.repo, *rel.split("/"))), exist_ok=True)
            with open(os.path.join(self.repo, *rel.split("/")), "w", encoding="utf-8") as f:
                f.write(text)
        self.log = os.path.join(self.logs, "surefire.log")
        with open(self.log, "w", encoding="utf-8") as f:
            f.write(SUREFIRE_LOG)

    def test_summary_lines_are_read_and_frames_are_not(self):
        from profiles.triage.profile import symptom_lines
        self.assertEqual(symptom_lines(SUREFIRE_LOG), {("FooTest.java", 5), ("BarTest.java", 4), ("BarTest.java", 6)})
        self.assertEqual(symptom_lines("[INFO] printed: [ERROR]   FooTest.total:9 x\n"), set())  # not at line start
        self.assertEqual(symptom_lines(LOG), set())  # pytest output: not a Surefire summary

    def test_only_restated_symptoms_fail_with_a_lesson_then_the_cause_passes(self):
        restate = [self.report("src/test/java/a/FooTest.java", 5, cid="f1"),
                   self.report("src/test/java/a/BarTest.java", 4, cid="f2"), LLMReply("done")]
        cause = [self.report("src/main/java/a/Flight.java", 3), LLMReply("done")]
        self.scripts = [restate, cause]
        result = self.run_triage()
        self.assertEqual(list(result.outcomes.values()), ["success"], self.reasons())
        lesson = self.llms[1].calls[0][1][0]["content"]
        self.assertIn("FooTest.java:5", lesson)
        self.assertIn("Read the code those tests call", lesson)

    def test_restating_twice_blocks(self):
        restate = [self.report("src/test/java/a/FooTest.java", 5), LLMReply("done")]
        self.scripts = [restate, restate]
        self.assertEqual(list(self.run_triage().outcomes.values()), ["blocked"])

    def test_one_finding_beyond_the_summary_is_enough(self):
        self.scripts = [[self.report("src/test/java/a/FooTest.java", 5, cid="f1"),
                         self.report("src/main/java/a/Flight.java", 3, cid="f2"), LLMReply("done")]]
        self.assertEqual(list(self.run_triage().outcomes.values()), ["success"], self.reasons())

    def test_same_file_other_line_and_compile_error_location_pass(self):
        for file, line in (("src/test/java/a/FooTest.java", 4), ("src/main/java/a/Flight.java", 3)):
            with self.subTest(file=file, line=line):
                self.paths = RunPaths(tempfile.mkdtemp(prefix="keel-triage-runs-"))
                self.addCleanup(shutil.rmtree, self.paths.root, ignore_errors=True)
                self.scripts = [[self.report(file, line), LLMReply("done")]]
                self.assertEqual(list(self.run_triage().outcomes.values()), ["success"], self.reasons())

    def test_the_log_is_read_only_up_to_the_cap(self):
        from unittest import mock
        from profiles.triage.profile import TriageHooks
        hooks = TriageHooks(self.repo, build_profile(self.repo, self.log).path_policy)
        finding = {"file": "src/test/java/a/FooTest.java", "line": 5}
        self.assertFalse(hooks.verify({"log": self.log}, "", [finding]).passed)
        with mock.patch("profiles.triage.profile.LOG_READ_MAX_BYTES", 100):  # the summary is further in
            self.assertTrue(hooks.verify({"log": self.log}, "", [finding]).passed)

    def test_an_unreadable_log_changes_nothing(self):
        from profiles.triage.profile import TriageHooks
        hooks = TriageHooks(self.repo, build_profile(self.repo, self.log).path_policy)
        finding = {"file": "src/test/java/a/FooTest.java", "line": 5}
        item = {"log": os.path.join(self.logs, "gone.log")}
        self.assertTrue(hooks.verify(item, "", [finding]).passed)


if __name__ == "__main__":
    unittest.main()


class TriageLimitTests(unittest.TestCase):
    def test_room_for_a_careful_read(self):
        # Real run on labs/airport (gemini-3.5-flash): the model read Flight.java on call 7 and hit the
        # old cap of 15 turns before reporting. Same caps as the migration profile now.
        base = tempfile.mkdtemp(prefix="keel-triage-")
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        limits = build_profile(base, None).limits
        self.assertEqual((limits.max_iterations, limits.max_tool_calls), (25, 25))
