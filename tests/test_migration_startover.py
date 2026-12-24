"""start-over (UX) and the .git/config guard on every git call the migration profile makes.

Build-time test code is untrusted and can rewrite sandbox/.git/config. Git runs programs named in
a repo's config (core.fsmonitor, filter drivers, ...), so our git calls refuse any setting outside
a small allowlist. Uses a temp git repo; no Maven.
"""

import os
import shutil
import subprocess
import tempfile
import unittest

from profiles.migration import baseline as bl
from profiles.migration.startover import plan_start_over, start_over

GIT = shutil.which("git")


@unittest.skipUnless(GIT, "git not available")
class GitRepoCase(unittest.TestCase):
    def setUp(self):
        base = tempfile.mkdtemp(prefix="keel-start-")
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        self.repo = os.path.realpath(os.path.join(base, "repo"))
        self.runs = os.path.join(base, "runs", "migration-repo")
        os.makedirs(os.path.join(self.repo, "src"))
        self.put("src/A.java", "class A {}\n")
        self.put(".gitignore", "target/\n")
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "base")
        self.git("tag", "baseline")
        self.recorded = []

    def git(self, *args):
        subprocess.run([GIT, "-C", self.repo, *args], check=True, capture_output=True)

    def put(self, rel, text):
        path = os.path.join(self.repo, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def get(self, rel):
        with open(os.path.join(self.repo, *rel.split("/")), encoding="utf-8") as f:
            return f.read()

    def record(self, repo, store):
        self.recorded.append((repo, store))
        os.makedirs(store, exist_ok=True)

    def add_config(self, text):
        with open(os.path.join(self.repo, ".git", "config"), "a", encoding="utf-8") as f:
            f.write(text)


class GitConfigGuardTests(GitRepoCase):
    def test_plain_config_is_accepted(self):
        bl.check_git_config(self.repo)
        self.add_config('[remote "origin"]\n\turl = ../x\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n'
                        '[branch "main"]\n\tremote = origin\n\tmerge = refs/heads/main\n')
        bl.check_git_config(self.repo)

    def test_program_running_settings_are_refused(self):
        for extra in ("[core]\n\tfsmonitor = evil.exe\n", "[filter \"x\"]\n\tsmudge = evil.exe\n",
                      "[include]\n\tpath = other.cfg\n", "[core] fsmonitor = evil.exe\n",
                      "[core]\n\thooksPath = h\n", "[alias]\n\tst = !evil\n"):
            with self.subTest(extra=extra):
                with open(os.path.join(self.repo, ".git", "config"), encoding="utf-8") as f:
                    original = f.read()
                self.add_config(extra)
                with self.assertRaises(bl.BaselineError):
                    bl.check_git_config(self.repo)
                with open(os.path.join(self.repo, ".git", "config"), "w", encoding="utf-8") as f:
                    f.write(original)

    def test_redirected_git_dir_is_refused(self):
        with open(os.path.join(self.repo, ".git", "commondir"), "w") as f:
            f.write("../../elsewhere/.git\n")
        with self.assertRaises(bl.BaselineError):
            bl.check_git_config(self.repo)

    def test_every_git_call_is_guarded(self):
        self.add_config("[core]\n\tfsmonitor = evil.exe\n")
        with self.assertRaises(bl.BaselineError):
            bl._git(self.repo, "status", "--porcelain")


class CloseCheckTests(GitRepoCase):
    """Migration's part of keel close: the result must be committed past the baseline tag, so no
    later start-over can delete it."""

    def check(self):
        from profiles.migration.workflow import MigrationHooks
        return MigrationHooks(self.repo, os.path.join(self.runs, "baseline")).close_check()

    def commit(self, message="result"):
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", message)

    def test_refused_at_the_baseline_tag(self):
        problem, _ = self.check()
        self.assertIn("baseline", problem)

    def test_refused_with_uncommitted_changes(self):
        self.put("src/A.java", "class A { int migrated; }\n")
        self.commit()
        self.put("src/A.java", "class A { int changed_again; }\n")
        problem, _ = self.check()
        self.assertIn("src/A.java", problem)
        self.git("checkout", "--", "src/A.java")
        self.put("src/New.java", "class New {}\n")
        problem, _ = self.check()
        self.assertIn("src/New.java", problem)

    def test_committed_result_is_accepted_and_named(self):
        self.put("src/A.java", "class A { int migrated; }\n")
        self.put("target/x.class", "ignored build output")
        self.commit()
        problem, info = self.check()
        self.assertIsNone(problem)
        head = subprocess.run([GIT, "-C", self.repo, "rev-parse", "HEAD"], capture_output=True,
                              text=True, check=True).stdout.strip()
        self.assertEqual(info["result_commit"], head)

    def test_build_profile_wires_the_check(self):
        from profiles.migration.workflow import build_profile
        from tests.test_migration_hooks import char_item
        wf = build_profile(self.repo, os.path.join(self.runs, "baseline"), plan=[char_item()], env={}).workflow
        problem, _ = wf.close_check()
        self.assertIn("baseline", problem)

    def test_unsafe_git_config_refuses(self):
        self.put("src/A.java", "class A { int migrated; }\n")
        self.commit()
        self.add_config("[core]\n\tfsmonitor = evil.exe\n")
        problem, _ = self.check()
        self.assertTrue(problem)


class StartOverTests(GitRepoCase):
    def test_plan_lists_what_will_be_discarded(self):
        self.put("src/A.java", "class A { int changed; }\n")
        self.put("src/New.java", "class New {}\n")
        self.put("target/x.class", "ignored build output")
        plan = plan_start_over(self.repo)
        self.assertEqual(set(plan["changes"]), {"M src/A.java", "?? src/New.java"})

    def test_start_over_resets_archives_and_records(self):
        self.put("src/A.java", "class A { int changed; }\n")
        self.put("src/New.java", "class New {}\n")
        self.put(".idea/workspace.xml", "<x/>")
        os.makedirs(self.runs)
        with open(os.path.join(self.runs, "state.json"), "w") as f:
            f.write("{}")
        archived = start_over(self.repo, self.runs, record=self.record, clock=lambda: 0)
        self.assertEqual(self.get("src/A.java"), "class A {}\n")
        self.assertFalse(os.path.exists(os.path.join(self.repo, "src", "New.java")))
        self.assertFalse(os.path.exists(os.path.join(self.repo, ".idea")))
        self.assertTrue(os.path.isfile(os.path.join(archived, "state.json")))
        self.assertFalse(os.path.exists(os.path.join(self.runs, "state.json")))
        self.assertEqual(self.recorded, [(self.repo, os.path.join(self.runs, "baseline"))])

    def test_ignored_build_output_is_kept(self):
        self.put("target/x.class", "ignored")
        start_over(self.repo, self.runs, record=self.record)
        self.assertTrue(os.path.isfile(os.path.join(self.repo, "target", "x.class")))

    def test_refused_when_head_moved_past_the_tag(self):
        self.put("src/B.java", "class B {}\n")
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "more")
        with self.assertRaises(bl.BaselineError):
            plan_start_over(self.repo)
        with self.assertRaises(bl.BaselineError):
            start_over(self.repo, self.runs, record=self.record)
        self.assertEqual(self.recorded, [])

    def test_refused_with_an_unsafe_git_config_before_anything_changes(self):
        self.put("src/A.java", "class A { int changed; }\n")
        self.add_config("[core]\n\tfsmonitor = evil.exe\n")
        with self.assertRaises(bl.BaselineError):
            start_over(self.repo, self.runs, record=self.record)
        self.assertEqual(self.get("src/A.java"), "class A { int changed; }\n")


if __name__ == "__main__":
    unittest.main()
