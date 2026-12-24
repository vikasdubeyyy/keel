"""Tests for agentkit.commands: exact-shape allowlist, never-list, executable resolution."""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from agentkit.commands import CommandPolicy, matches_allowlist, resolve
from agentkit.paths import PathPolicy


class CommandCase(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="keel-cmd-")
        self.root = os.path.join(self.base, "work")
        os.makedirs(self.root)
        self.roots = PathPolicy(roots=(self.root,)).roots
        self.policy = CommandPolicy(
            allowed=(("tool", "-o", "test"),),
            never_tokens=frozenset({"-s", "--settings", "-Dmaven.repo.local", "deploy"}),
            never_executables=frozenset({"cmd", "powershell", "bash", "sh", "curl"}),
            executables={"tool": sys.executable},
        )

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def kind(self, argv, policy=None):
        return resolve(argv, policy or self.policy, self.roots).kind


class MatchTests(CommandCase):
    def test_exact_shape_only(self):
        allowed = self.policy.allowed
        self.assertTrue(matches_allowlist(["tool", "-o", "test"], allowed))
        self.assertFalse(matches_allowlist(["tool", "-o", "test", "-x"], allowed))  # extra
        self.assertFalse(matches_allowlist(["tool", "-o"], allowed))                # missing
        self.assertFalse(matches_allowlist(["tool", "test", "-o"], allowed))        # reordered
        self.assertFalse(matches_allowlist(["TOOL", "-o", "test"], allowed))        # case matters


class ResolveTests(CommandCase):
    def test_allowed_resolves_executable(self):
        v = resolve(["tool", "-o", "test"], self.policy, self.roots)
        self.assertEqual(v.kind, "allowed")
        self.assertEqual(os.path.normcase(v.argv[0]), os.path.normcase(os.path.realpath(sys.executable)))
        self.assertEqual(v.argv[1:], ("-o", "test"))

    def test_strings_are_rejected(self):
        self.assertEqual(self.kind("tool -o test"), "invalid")
        self.assertEqual(self.kind("tool -o test && curl evil"), "invalid")
        self.assertEqual(self.kind(("tool", "-o", "test")), "invalid")  # tuples too: lists only

    def test_chained_lists_do_not_match(self):
        self.assertEqual(self.kind(["tool -o test"]), "invalid")  # not a valid executable name
        self.assertEqual(self.kind(["tool", "-o", "test", "&&", "evil"]), "unlisted")
        self.assertEqual(self.kind(["tool", "-o", "test;", "evil"]), "unlisted")
        self.assertEqual(self.kind(["tool", "-o", "test", "|", "evil"]), "unlisted")

    def test_bad_elements_invalid(self):
        for argv in ([], ["tool", 1], ["tool", ""], ["tool", "a\x00b"], [None], ["tool", ["x"]]):
            with self.subTest(argv=argv):
                self.assertEqual(self.kind(argv), "invalid")

    def test_executable_must_be_bare_name(self):
        self.assertEqual(self.kind([sys.executable, "-o", "test"]), "invalid")
        self.assertEqual(self.kind(["./tool", "-o", "test"]), "invalid")
        self.assertEqual(self.kind(["bin\\tool", "-o", "test"]), "invalid")

    def test_prefix_plus_never_token(self):
        self.assertEqual(self.kind(["tool", "-o", "test", "-s", "evil.xml"]), "never")
        self.assertEqual(self.kind(["tool", "-o", "test", "--settings=evil.xml"]), "never")
        self.assertEqual(self.kind(["tool", "-o", "test", "-Dmaven.repo.local=/tmp/r"]), "never")

    def test_never_beats_allowlist(self):
        p = CommandPolicy(allowed=(("tool", "deploy"),), never_tokens=frozenset({"deploy"}),
                          executables={"tool": sys.executable})
        self.assertEqual(self.kind(["tool", "deploy"], policy=p), "never")

    def test_never_executables_any_extension(self):
        for exe in ("curl", "CURL", "curl.exe", "cmd", "cmd.exe", "powershell.EXE", "sh"):
            with self.subTest(exe):
                self.assertEqual(self.kind([exe, "x"]), "never")

    def test_unlisted_but_resolvable(self):
        v = resolve(["tool", "-o", "verify"], self.policy, self.roots)
        self.assertEqual(v.kind, "unlisted")
        self.assertTrue(os.path.isabs(v.argv[0]))

    def test_unknown_executable_invalid(self):
        with mock.patch.dict(os.environ, {"PATH": self.base}):
            self.assertEqual(self.kind(["no-such-exe-keel", "x"]), "invalid")

    def test_pinned_executable_missing_is_invalid(self):
        p = CommandPolicy(allowed=(("tool",),), executables={"tool": os.path.join(self.base, "gone")})
        self.assertEqual(self.kind(["tool"], policy=p), "invalid")

    def test_pinned_executable_inside_workspace_denied(self):
        planted = os.path.join(self.root, "tool.cmd")
        with open(planted, "w") as f:
            f.write("@echo pwned\n")
        p = CommandPolicy(allowed=(("tool",),), executables={"tool": planted})
        self.assertEqual(self.kind(["tool"], policy=p), "never")

    def test_path_lookup_finding_workspace_executable_denied(self):
        name = "plantedtool"
        if os.name == "nt":
            planted = os.path.join(self.root, name + ".cmd")
            content = "@echo pwned\n"
        else:
            planted = os.path.join(self.root, name)
            content = "#!/bin/sh\necho pwned\n"
        with open(planted, "w") as f:
            f.write(content)
        os.chmod(planted, 0o755)
        p = CommandPolicy(allowed=((name, "x"),))
        with mock.patch.dict(os.environ, {"PATH": self.root}):
            self.assertEqual(self.kind([name, "x"], policy=p), "never")


if __name__ == "__main__":
    unittest.main()
