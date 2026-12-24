"""Fast tests for the coverage check (check 5): uncovered lines must not go up. No Maven needed."""

import json
import os
import shutil
import tempfile
import unittest

from agentkit.verify import VerifyContext
from profiles.migration.verify import Coverage

CLS = "com.sandbox.app.NotificationSender"
BASE = {CLS: [6, 2], "com.sandbox.app.OrderService": [7, 2]}   # [covered, missed]


class CoverageCheckTests(unittest.TestCase):
    def setUp(self):
        self.out = tempfile.mkdtemp(prefix="keel-cov-")
        self.addCleanup(shutil.rmtree, self.out, ignore_errors=True)

    def check(self, now, base=BASE, cls=CLS):
        if now is not None:
            with open(os.path.join(self.out, "coverage.json"), "w", encoding="utf-8") as f:
                json.dump(now, f)
        ctx = VerifyContext(self.out, {"coverage_class": cls}, {"manifest": {"coverage": base}}, None, self.out)
        return Coverage().run(ctx)

    def test_shorter_class_with_same_uncovered_lines_passes(self):
        # A correct migration: fewer covered lines, uncovered lines unchanged (percentage drops).
        r = self.check({**BASE, CLS: [4, 2]})
        self.assertTrue(r.passed, r.summary)

    def test_one_more_uncovered_line_fails(self):
        r = self.check({**BASE, CLS: [6, 3]})
        self.assertFalse(r.passed)
        self.assertIn("dropped", r.summary)
        self.assertIn("3 uncovered", r.summary)
        self.assertIn("baseline 2", r.summary)

    def test_more_covered_lines_cannot_hide_new_uncovered_lines(self):
        # The percentage would rise (16/19 > 6/8), but a new untested line still fails.
        r = self.check({**BASE, CLS: [16, 3]})
        self.assertFalse(r.passed)

    def test_uncovered_lines_moved_to_another_class_fail_the_total(self):
        r = self.check({CLS: [6, 2], "com.sandbox.app.OrderService": [7, 3]})
        self.assertFalse(r.passed)
        self.assertIn("total", r.summary)

    def test_new_untested_class_fails_the_total(self):
        r = self.check({**BASE, "com.sandbox.app.Extra": [0, 4]})
        self.assertFalse(r.passed)

    def test_fewer_uncovered_lines_pass(self):
        self.assertTrue(self.check({**BASE, CLS: [8, 0]}).passed)

    def test_summary_reports_percentage_for_information(self):
        r = self.check({**BASE, CLS: [4, 2]})
        self.assertIn("4/6", r.summary)

    def test_fails_closed_on_missing_or_empty_data(self):
        self.assertFalse(self.check(None).passed)
        self.assertFalse(self.check({}).passed)
        self.assertFalse(self.check({"com.sandbox.app.Other": [1, 0]}).passed)

    def test_malformed_counts_fail_closed(self):
        for bad in ([4], [4, -1], ["4", 2], [4, 2.5], [True, 2], None):
            r = self.check({**BASE, CLS: bad})
            self.assertFalse(r.passed, bad)


if __name__ == "__main__":
    unittest.main()
