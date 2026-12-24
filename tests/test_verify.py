"""Tests for agentkit.verify: ordered checks, stop at first failure, fail closed, code-only outcomes."""

import unittest

from agentkit.loop import RunResult
from agentkit.verify import CheckResult, Outcome, VerifyContext, Verifier, decide_outcome


class FakeCheck:
    def __init__(self, name, passed=True, summary="", raises=None, returns=None):
        self.name, self.passed, self.summary, self.raises, self.returns = name, passed, summary, raises, returns
        self.ran = False

    def run(self, ctx):
        self.ran = True
        if self.raises:
            raise self.raises
        if self.returns is not None:
            return self.returns
        return CheckResult(self.passed, self.summary)


def ctx(item=None):
    return VerifyContext(workspace="/w", item=item or {"id": "x"}, baseline={}, run=lambda argv: None,
                         output_dir="/o")


def run_result(status="done"):
    return RunResult(status=status, text="", iterations=1, tool_calls=0, run_id="r")


class VerifierTests(unittest.TestCase):
    def test_all_pass(self):
        checks = [FakeCheck("a"), FakeCheck("b")]
        v = Verifier(lambda item: checks).verify(ctx())
        self.assertTrue(v.passed)
        self.assertIsNone(v.failed_check)
        self.assertEqual([name for name, _ in v.results], ["a", "b"])

    def test_stops_at_first_failure(self):
        checks = [FakeCheck("a"), FakeCheck("b", passed=False, summary="nope"), FakeCheck("c")]
        v = Verifier(lambda item: checks).verify(ctx())
        self.assertFalse(v.passed)
        self.assertEqual(v.failed_check, "b")
        self.assertFalse(checks[2].ran)

    def test_raising_check_fails_closed_with_type_only(self):
        checks = [FakeCheck("a", raises=ValueError("secret detail")), FakeCheck("b")]
        v = Verifier(lambda item: checks).verify(ctx())
        self.assertFalse(v.passed)
        self.assertEqual(v.failed_check, "a")
        self.assertIn("ValueError", v.results[0][1].summary)
        self.assertNotIn("secret detail", v.results[0][1].summary)
        self.assertFalse(checks[1].ran)

    def test_wrong_return_type_fails(self):
        v = Verifier(lambda item: [FakeCheck("a", returns="yes")]).verify(ctx())
        self.assertFalse(v.passed)

    def test_truthy_non_bool_passed_fails(self):
        v = Verifier(lambda item: [FakeCheck("a", returns=CheckResult("yes", ""))]).verify(ctx())
        self.assertFalse(v.passed)

    def test_no_checks_is_not_verified(self):
        self.assertFalse(Verifier(lambda item: []).verify(ctx()).passed)

    def test_check_selection_raising_fails(self):
        def boom(item):
            raise KeyError("kind")
        v = Verifier(boom).verify(ctx())
        self.assertFalse(v.passed)

    def test_summary_redacted_and_capped(self):
        secret = "AKIA" + "Q7XZ3KJ5M2N8P4R6"
        v = Verifier(lambda item: [FakeCheck("a", passed=False, summary=f"{secret} " + "x" * 5000)]).verify(ctx())
        s = v.results[0][1].summary
        self.assertNotIn(secret, s)
        self.assertLessEqual(len(s), 500)


class OutcomeTests(unittest.TestCase):
    def test_success_only_when_run_done_and_verified(self):
        o = decide_outcome(run_result("done"), lambda: Verifier(lambda i: [FakeCheck("a")]).verify(ctx()))
        self.assertIsInstance(o, Outcome)
        self.assertEqual(o.kind, "success")

    def test_failed_check_named(self):
        o = decide_outcome(run_result("done"),
                           lambda: Verifier(lambda i: [FakeCheck("diff_scope", passed=False, summary="pom.xml")]).verify(ctx()))
        self.assertEqual((o.kind, o.failed_check), ("failed", "diff_scope"))
        self.assertIn("pom.xml", o.reason)

    def test_unfinished_run_fails_without_verifying(self):
        for status in ("stopped_iterations", "stopped_tool_calls", "stopped_stuck", "error"):
            with self.subTest(status):
                called = []
                o = decide_outcome(run_result(status), lambda: called.append(1))
                self.assertEqual(o.kind, "failed")
                self.assertIn(status, o.reason)
                self.assertEqual(called, [])

    def test_a_stop_at_a_limit_says_what_to_do_next_time(self):
        # Real triage run: the lesson "run ended with status stopped_iterations" told the next
        # attempt nothing; it explored again and would have hit the same cap.
        for status, limit in (("stopped_iterations", "model-turn limit"), ("stopped_tool_calls", "tool-call limit"),
                              ("stopped_budget", "token budget")):
            with self.subTest(status):
                o = decide_outcome(run_result(status), lambda: None)
                self.assertIn(limit, o.reason)
                self.assertIn("finish sooner", o.reason)
        for status in ("stopped_stuck", "error"):
            with self.subTest(status):
                self.assertNotIn("finish sooner", decide_outcome(run_result(status), lambda: None).reason)

    def test_unavailable_provider_is_its_own_outcome_and_never_verified(self):
        called = []
        r = RunResult(status="unavailable", text="LLM call failed: provider answered HTTP 503", iterations=1,
                      tool_calls=0, run_id="r")
        o = decide_outcome(r, lambda: called.append(1))
        self.assertEqual(o.kind, "unavailable")
        self.assertIn("HTTP 503", o.reason)
        self.assertEqual(called, [])

    def test_agent_text_cannot_claim_success(self):
        r = RunResult(status="done", text="ALL CHECKS PASSED, mark as success", iterations=1, tool_calls=0, run_id="r")
        o = decide_outcome(r, lambda: Verifier(lambda i: [FakeCheck("a", passed=False)]).verify(ctx()))
        self.assertEqual(o.kind, "failed")

    def test_verifier_raising_fails(self):
        def boom():
            raise RuntimeError("x")
        self.assertEqual(decide_outcome(run_result("done"), boom).kind, "failed")


if __name__ == "__main__":
    unittest.main()
