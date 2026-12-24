"""Tests for the migration profile's stuck-detection hooks (profiles/migration/maven.py)."""

import unittest

from agentkit.stuck import fingerprint
from profiles.migration.maven import SCRUB_PATTERNS, STUCK_POLICY, extract, normalize

FAIL_1 = """exit code: 1
[INFO] Scanning for projects...
[INFO] Building sandbox 1.0.0-SNAPSHOT
[INFO] Tests run: 2, Failures: 0, Errors: 0, Skipped: 0, Time elapsed: 0.045 s -- in com.sandbox.app.PriceFeedTest
[ERROR] Tests run: 3, Failures: 1, Errors: 0, Skipped: 0, Time elapsed: 0.012 s <<< FAILURE! -- in com.sandbox.app.OrderServiceTest
[ERROR] com.sandbox.app.OrderServiceTest.placesOrder -- Time elapsed: 0.004 s <<< FAILURE!
[ERROR] Tests run: 11, Failures: 1, Errors: 0, Skipped: 0
[INFO] BUILD FAILURE
[INFO] Total time:  6.812 s
[INFO] Finished at: 2026-11-22T10:15:03+05:30
"""


def variant(text, **subs):
    for old, new in subs.items():
        text = text.replace(old, new)
    return text


class NormalizeTests(unittest.TestCase):
    def test_flags_dropped_goals_kept(self):
        base = normalize("run_command", {"argv": ["mvn", "-o", "test"]})
        for argv in (["mvn", "-o", "-q", "test"], ["mvn", "-e", "-o", "test"], ["mvn", "test", "-X"],
                     [r"C:\Program Files\maven\bin\mvn.cmd", "-o", "test"], ["MVN.CMD", "-o", "test"]):
            with self.subTest(argv=argv):
                self.assertEqual(normalize("run_command", {"argv": argv}), base)
        self.assertNotEqual(normalize("run_command", {"argv": ["mvn", "-o", "compile"]}), base)

    def test_other_tools_use_default(self):
        self.assertEqual(normalize("read_file", {"path": "a"}), normalize("read_file", {"path": "a"}))
        self.assertNotEqual(normalize("read_file", {"path": "a"}), normalize("read_file", {"path": "b"}))

    def test_malformed_argv_falls_back(self):
        for args in ({"argv": "mvn -o test"}, {"argv": []}, {"argv": [1]}, {}):
            with self.subTest(args=args):
                self.assertIsInstance(normalize("run_command", args), str)


class ExtractTests(unittest.TestCase):
    def fp(self, text):
        return fingerprint(extract("run_command", text), SCRUB_PATTERNS)

    def test_keeps_error_lines_only(self):
        out = extract("run_command", FAIL_1)
        self.assertIn("exit code: 1", out)
        self.assertIn("OrderServiceTest.placesOrder", out)
        self.assertNotIn("Scanning for projects", out)
        self.assertNotIn("BUILD FAILURE", out)

    def test_same_failure_different_timings_same_fingerprint(self):
        other = variant(FAIL_1, **{"0.045 s": "0.101 s", "0.012 s": "0.300 s", "0.004 s": "0.090 s",
                                   "6.812 s": "9.001 s", "2026-11-22T10:15:03+05:30": "2026-11-23T01:02:03Z",
                                   "Scanning for projects...": "Downloading nothing"})
        self.assertEqual(self.fp(FAIL_1), self.fp(other))

    def test_different_failing_test_different_fingerprint(self):
        other = variant(FAIL_1, placesOrder="zeroQuantityThrows")
        self.assertNotEqual(self.fp(FAIL_1), self.fp(other))

    def test_no_error_lines_falls_back_to_whole_text(self):
        self.assertEqual(extract("run_command", "denied: command is not on the allowlist"),
                         "denied: command is not on the allowlist")

    def test_other_tools_untouched(self):
        self.assertEqual(extract("read_file", FAIL_1), FAIL_1)

    def test_policy_wires_hooks(self):
        self.assertIs(STUCK_POLICY.normalize, normalize)
        self.assertIs(STUCK_POLICY.extract, extract)
        self.assertEqual(STUCK_POLICY.scrub_patterns, SCRUB_PATTERNS)


if __name__ == "__main__":
    unittest.main()
