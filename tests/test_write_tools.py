"""Tests for write_file / edit_file, the per-item write allowlist, and forced command args."""

import dataclasses
import os
import shutil
import sys
import tempfile
import unittest

from agentkit.commands import CommandPolicy, resolve
from agentkit.loop import ToolCall, execute
from agentkit.paths import PathPolicy, classify_path
from agentkit.profile import AgentProfile, Limits
from agentkit.tools import BUILTIN_TOOLS, WRITE_TOOLS, edit_file, write_file


class WriteFileTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="keel-write-")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def p(self, *parts):
        return os.path.join(self.dir, *parts)

    def read(self, path):
        with open(path, "rb") as f:
            return f.read()

    def test_creates_file_and_parents(self):
        r = write_file(self.p("a", "b", "New.java"), "class New {}\n", max_bytes=1000)
        self.assertFalse(r.is_error, r.text)
        self.assertEqual(self.read(self.p("a", "b", "New.java")), b"class New {}\n")

    def test_replaces_and_keeps_line_endings_verbatim(self):
        path = self.p("x.txt")
        write_file(path, "one\n", max_bytes=1000)
        write_file(path, "a\r\nb\n", max_bytes=1000)
        self.assertEqual(self.read(path), b"a\r\nb\n")

    def test_size_cap(self):
        r = write_file(self.p("big.txt"), "x" * 1001, max_bytes=1000)
        self.assertTrue(r.is_error)
        self.assertFalse(os.path.exists(self.p("big.txt")))

    def test_nul_rejected(self):
        r = write_file(self.p("bin.txt"), "a\x00b", max_bytes=1000)
        self.assertTrue(r.is_error)

    def test_no_temp_files_left(self):
        write_file(self.p("x.txt"), "hello", max_bytes=1000)
        self.assertEqual(os.listdir(self.dir), ["x.txt"])

    def test_target_is_directory(self):
        os.mkdir(self.p("d"))
        self.assertTrue(write_file(self.p("d"), "x", max_bytes=1000).is_error)


class EditFileTests(WriteFileTests):
    def test_exact_unique_replacement(self):
        path = self.p("A.java")
        write_file(path, "a = old();\nb = other();\n", max_bytes=1000)
        r = edit_file(path, "old()", "fresh()", max_bytes=1000)
        self.assertFalse(r.is_error, r.text)
        self.assertEqual(self.read(path), b"a = fresh();\nb = other();\n")

    def test_not_found_and_ambiguous(self):
        path = self.p("A.java")
        write_file(path, "x x\n", max_bytes=1000)
        self.assertIn("not found", edit_file(path, "y", "z", max_bytes=1000).text)
        r = edit_file(path, "x", "z", max_bytes=1000)
        self.assertTrue(r.is_error)
        self.assertIn("2 times", r.text)
        self.assertEqual(self.read(path), b"x x\n")

    def test_empty_old_rejected(self):
        path = self.p("A.java")
        write_file(path, "x\n", max_bytes=1000)
        self.assertTrue(edit_file(path, "", "z", max_bytes=1000).is_error)

    def test_missing_file_and_binary(self):
        self.assertIn("not found", edit_file(self.p("nope"), "a", "b", max_bytes=1000).text)
        with open(self.p("bin"), "wb") as f:
            f.write(b"\xff\xfe\x00")
        self.assertTrue(edit_file(self.p("bin"), "a", "b", max_bytes=1000).is_error)

    def test_result_size_cap(self):
        path = self.p("A.java")
        write_file(path, "x\n", max_bytes=1000)
        self.assertTrue(edit_file(path, "x", "y" * 2000, max_bytes=1000).is_error)
        self.assertEqual(self.read(path), b"x\n")


class WriteAllowTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="keel-allow-")
        self.base = PathPolicy(roots=(self.root,), no_write=("pom.xml",))

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def kind(self, path, policy):
        return classify_path(path, policy, "write").kind

    def test_none_denies_every_write(self):
        self.assertEqual(self.kind("src/A.java", self.base), "protected")
        self.assertEqual(classify_path("src/A.java", self.base, "read").kind, "ok")

    def test_allowlist(self):
        p = dataclasses.replace(self.base, write_allow=("src/main/**/OrderService.java",))
        self.assertEqual(self.kind("src/main/java/com/OrderService.java", p), "ok")
        self.assertEqual(self.kind("src/main/java/com/PriceFormatter.java", p), "protected")

    def test_no_write_beats_write_allow(self):
        p = dataclasses.replace(self.base, write_allow=("**",))
        self.assertEqual(self.kind("pom.xml", p), "protected")
        self.assertEqual(self.kind("anything.txt", p), "ok")

    def test_replace_keeps_normalized_roots(self):
        p = dataclasses.replace(self.base, write_allow=("**",))
        self.assertEqual(p.roots, self.base.roots)


class WriteThroughGateTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="keel-wgate-")
        with open(os.path.join(self.root, "pom.xml"), "w") as f:
            f.write("<project/>")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def profile(self, write_allow):
        return AgentProfile("t", "s", {**BUILTIN_TOOLS, **WRITE_TOOLS}, Limits(write_max_bytes=1000),
                            path_policy=PathPolicy(roots=(self.root,), no_write=("pom.xml",),
                                                   write_allow=write_allow))

    def test_allowed_write_and_edit(self):
        p = self.profile(("src/**",))
        r = execute(ToolCall("c", "write_file", {"path": "src/A.java", "content": "class A {}"}), p)
        self.assertFalse(r.is_error, r.text)
        r = execute(ToolCall("c", "edit_file", {"path": "src/A.java", "old": "A", "new": "B"}), p)
        self.assertFalse(r.is_error, r.text)
        with open(os.path.join(self.root, "src", "A.java")) as f:
            self.assertEqual(f.read(), "class B {}")

    def test_denied_writes(self):
        p = self.profile(("src/**",))
        for path in ("pom.xml", "other/A.java", "../escape.txt", ".env"):
            with self.subTest(path):
                r = execute(ToolCall("c", "write_file", {"path": path, "content": "x"}), p)
                self.assertTrue(r.is_error)
                self.assertIn("denied", r.text)
        with open(os.path.join(self.root, "pom.xml")) as f:
            self.assertEqual(f.read(), "<project/>")

    def test_no_write_scope_denies(self):
        r = execute(ToolCall("c", "write_file", {"path": "src/A.java", "content": "x"}), self.profile(None))
        self.assertTrue(r.is_error)

    def test_size_limit_from_limits(self):
        r = execute(ToolCall("c", "write_file", {"path": "src/A.java", "content": "x" * 1001}),
                    self.profile(("src/**",)))
        self.assertTrue(r.is_error)


class ForcedArgsTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="keel-forced-")
        self.roots = PathPolicy(roots=(self.root,)).roots

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_forced_args_appended_after_match(self):
        p = CommandPolicy(allowed=(("tool", "test"),), never_tokens=frozenset({"-s"}),
                          executables={"tool": sys.executable}, forced_args={"tool": ("-s", r"C:\cfg\empty.xml")})
        v = resolve(["tool", "test"], p, self.roots)
        self.assertEqual(v.kind, "allowed")
        self.assertEqual(v.argv[1:], ("test", "-s", r"C:\cfg\empty.xml"))

    def test_model_still_cannot_pass_never_tokens(self):
        p = CommandPolicy(allowed=(("tool", "test"),), never_tokens=frozenset({"-s"}),
                          executables={"tool": sys.executable}, forced_args={"tool": ("-s", "x")})
        self.assertEqual(resolve(["tool", "test", "-s", "y"], p, self.roots).kind, "never")

    def test_unsafe_forced_args_rejected(self):
        for bad in ("has space", "a&b", "a|b", 'q"uote', "100%", "a^b", "<x>", ""):
            with self.subTest(bad):
                with self.assertRaises(ValueError):
                    CommandPolicy(forced_args={"tool": (bad,)})


if __name__ == "__main__":
    unittest.main()
