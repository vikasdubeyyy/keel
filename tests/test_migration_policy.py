"""Tests for the migration profile's policy data (profiles/migration/policy.json + loader)."""

import dataclasses
import json
import os
import shutil
import sys
import tempfile
import unittest

from profiles.migration.policy import EMPTY_SETTINGS, POLICY_FILE, load_policies


class MigrationPolicyTests(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix="keel-mig-")
        self.env = {"KEEL_MVN": sys.executable}

    def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)

    def test_loads_expected_policy(self):
        paths, commands, unlisted = load_policies(self.repo, env=self.env)
        self.assertEqual(paths.no_read, (".git/**", ".mvn/**", "TRAPS.md"))
        self.assertEqual(paths.no_write, ("pom.xml", "PLAN.md", ".gitignore", ".mvn/**"))
        self.assertIsNone(paths.write_allow)  # set per plan item by the loop (M5)
        self.assertEqual(commands.forced_args, {"mvn": ("-s", EMPTY_SETTINGS, "-gs", EMPTY_SETTINGS)})
        self.assertTrue(os.path.isabs(EMPTY_SETTINGS) and os.path.isfile(EMPTY_SETTINGS))
        self.assertEqual(commands.allowed, (("mvn", "-o", "test"),))
        self.assertIn("-s", commands.never_tokens)
        self.assertIn("git", commands.never_executables)
        self.assertEqual(commands.executables, {"mvn": sys.executable})
        self.assertEqual(unlisted, "ask")
        self.assertEqual(len(paths.roots), 1)

    def test_task_file_and_gitignore_not_writable(self):
        from agentkit.paths import classify_path
        paths, _, _ = load_policies(self.repo, env=self.env)
        paths = dataclasses.replace(paths, write_allow=("**",))  # M5: writes need a scope
        for p in ("PLAN.md", ".gitignore", "plan.md"):
            with self.subTest(p):
                self.assertEqual(classify_path(p, paths, "write").kind, "protected")
                self.assertEqual(classify_path(p, paths, "read").kind, "ok")
        self.assertEqual(classify_path("src/main/.gitignore", paths, "write").kind, "ok")

    def test_mvn_not_pinned_when_env_unset(self):
        _, commands, _ = load_policies(self.repo, env={})
        self.assertEqual(commands.executables, {})

    def test_relative_pin_rejected(self):
        with self.assertRaises(ValueError):
            load_policies(self.repo, env={"KEEL_MVN": "mvn.cmd"})

    def test_unknown_keys_rejected(self):
        with open(POLICY_FILE, encoding="utf-8") as f:
            data = json.load(f)
        data["commands"]["allow_everything"] = True
        bad = os.path.join(self.repo, "bad.json")
        with open(bad, "w", encoding="utf-8") as f:
            json.dump(data, f)
        with self.assertRaises(ValueError):
            load_policies(self.repo, env=self.env, policy_file=bad)

    def test_kernel_never_mentions_maven(self):
        kernel = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agentkit")
        for name in os.listdir(kernel):
            if name.endswith(".py"):
                with open(os.path.join(kernel, name), encoding="utf-8") as f:
                    text = f.read().lower()
                for word in ("mvn", "maven", "java", "migration"):
                    with self.subTest(file=name, word=word):
                        self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()
