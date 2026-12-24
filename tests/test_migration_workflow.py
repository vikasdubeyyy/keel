"""M6 end to end on real Maven: per-item fresh loops over a temp clone of ./sandbox.

Skipped when mvn, java, the JaCoCo jars or git are missing (set KEEL_MVN).
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest

from agentkit.loop import LLMReply, ToolCall
from agentkit.runner import RunPaths, run_plan
from agentkit.state import StateStore
from agentkit.testing import FakeLLM
from profiles.migration import baseline as bl
from profiles.migration import maven
from profiles.migration.workflow import PLAN_FILE, build_profile, load_plan

HERE = os.path.dirname(os.path.abspath(__file__))
SANDBOX = os.path.join(os.path.dirname(HERE), "sandbox")
FIX = os.path.join(HERE, "fixtures", "migration")
APP = "src/main/java/com/sandbox/app/"
TEST = "src/test/java/com/sandbox/app/"


def fixture(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return f.read()


def write(path, content, cid="w"):
    return LLMReply("", [ToolCall(cid, "write_file", {"path": path, "content": content})])


class Router:
    def __init__(self):
        self.calls = []

    def choose(self, kind, ctx):
        self.calls.append((kind, ctx["item"]))
        return "fake-model"


class PlanFileTests(unittest.TestCase):
    def test_shipped_plan_is_valid_and_ordered(self):
        items = load_plan(PLAN_FILE)
        ids = [i["id"] for i in items]
        self.assertEqual(ids[:2], ["NotificationSender-characterize", "NotificationSender-migrate"])
        self.assertEqual(len(ids), 10)
        for item in items:
            for path in item["write_allow"]:
                self.assertFalse(path.startswith(("pom.xml", ".mvn", "PLAN.md")))
            if item["kind"] == "migrate":
                self.assertEqual(item["depends_on"], [item["id"].replace("-migrate", "-characterize")])
                self.assertTrue(item["requires_locked"])
        self.assertNotIn("PriceFormatter", json.dumps(items))

    def test_bad_plans_refused(self):
        base = tempfile.mkdtemp(prefix="keel-plan-")
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        good = load_plan(PLAN_FILE)
        bad = [
            {"items": [dict(good[0], extra=1)]},
            {"items": [dict(good[0], kind="delete")]},
            {"items": [dict(good[0], write_allow="src/**")]},
            {"items": [dict(good[0], write_allow=["pom.xml"])]},
            {"items": [dict(good[0], write_allow=["**"])]},
            {"items": [dict(good[1], rewrites=[["(", "x"]])]},
            {"version": 2, "items": good},
        ]
        for i, data in enumerate(bad):
            data.setdefault("version", 1)
            path = os.path.join(base, f"p{i}.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f)
            with self.subTest(i=i), self.assertRaises(ValueError):
                load_plan(path)


class MigrationWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.tools = maven.resolve_tools()
        except maven.ToolMissing as e:
            raise unittest.SkipTest(f"build tools not found ({e}); set KEEL_MVN")
        git = shutil.which("git")
        if not git or not os.path.isdir(os.path.join(SANDBOX, ".git")):
            raise unittest.SkipTest("git or sandbox repo not available")
        cls.base = tempfile.mkdtemp(prefix="keel-m6-")
        cls.ws = os.path.join(cls.base, "ws")
        subprocess.run([git, "clone", "-q", SANDBOX, cls.ws], check=True)
        subprocess.run([git, "-C", cls.ws, "checkout", "-q", "baseline"], check=True)
        cls.paths = RunPaths(os.path.join(cls.base, "runs"))
        bl.record_baseline(cls.ws, cls.paths.store("baseline"), tools=cls.tools)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, ignore_errors=True)

    def test_plan_with_lesson_finding_block_and_resume(self):
        items = {i["id"]: i for i in load_plan(PLAN_FILE)}
        plan = [dict(items["NotificationSender-migrate"], depends_on=[], requires_locked=[]),
                dict(items["ReportExporter-migrate"], depends_on=[], requires_locked=[]),
                items["HealthChecker-characterize"], items["HealthChecker-migrate"]]
        finding = LLMReply("", [ToolCall("f", "report_finding", {
            "file": f"{APP}PriceFormatter.java", "line": 9, "category": "bug",
            "description": "format truncates instead of rounding (1.999 -> 1.99)"})])
        scripts = [
            [write(f"{APP}NotificationSender.java", fixture("NotificationSender.java")), LLMReply("done")],
            [write(f"{APP}ReportExporter.java", fixture("ReportExporter_eager.java")), LLMReply("done")],
            [write(f"{APP}ReportExporter.java", fixture("ReportExporter.java")), LLMReply("done")],
            [finding, write(f"{TEST}HealthCheckerTest.java", fixture("HealthCheckerTest.java")), LLMReply("done")],
        ]
        llms = []

        def factory(model):
            llms.append(FakeLLM(scripts.pop(0)))
            return llms[-1]

        profile = build_profile(self.ws, self.paths.store("baseline"), plan=plan, task_prose="See PLAN.md.")
        router = Router()
        result = run_plan(profile, factory, router, self.paths)
        self.assertEqual(result.outcomes, {"NotificationSender-migrate": "success",
                                           "ReportExporter-migrate": "success",
                                           "HealthChecker-characterize": "success",
                                           "HealthChecker-migrate": "blocked"}, self.reasons())
        self.assertEqual(result.exit_code, 3)
        self.assertEqual(len(llms), 4)
        # The lesson from the failed ReportExporter attempt reached attempt 2, from code.
        self.assertIn("build_and_tests", llms[2].calls[0][1][0]["content"])
        # Finding stored unverified; PriceFormatter never edited.
        with open(self.paths.findings, encoding="utf-8") as f:
            [found] = json.load(f)["findings"]
        self.assertEqual((found["category"], found["status"]), ("bug", "unverified"))
        self.assertEqual(bl.file_hash(os.path.join(self.ws, *f"{APP}PriceFormatter.java".split("/"))),
                         bl.load(self.paths.store("baseline"))["files"][f"{APP}PriceFormatter.java"])
        block = StateStore(self.paths.state).load()["items"]["HealthChecker-migrate"]["block"]
        self.assertEqual(block["release_condition"]["check"], "tests_locked")

        # A human reviews and locks the characterization test; the blocked item resumes.
        bl.lock_test(self.paths.store("baseline"), self.ws, f"{TEST}HealthCheckerTest.java")
        scripts.append([write(f"{APP}HealthChecker.java", fixture("HealthChecker.java")), LLMReply("done")])
        result = run_plan(profile, factory, router, self.paths)
        self.assertEqual(set(result.outcomes.values()), {"success"}, self.reasons())
        self.assertEqual(result.exit_code, 0)
        self.assertIn("Known findings", llms[4].calls[0][1][0]["content"])
        self.assertNotIn("1.999", llms[4].calls[0][1][0]["content"])
        self.assertEqual([c[0] for c in router.calls], ["migrate", "migrate", "migrate", "characterize", "migrate"])

    def reasons(self):
        items = StateStore(self.paths.state).load()["items"]
        return {k: (v["outcome"], v["reason"]) for k, v in items.items()}


if __name__ == "__main__":
    unittest.main()
