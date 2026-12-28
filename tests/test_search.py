"""Tests for search_text: the tool alone, then through execute() with the real gate and policy."""

import os
import shutil
import tempfile
import unittest
from unittest import mock

from agentkit import tools
from agentkit.loop import ToolCall, execute, schemas
from agentkit.paths import PathPolicy
from agentkit.profile import AgentProfile
from agentkit.tools import SEARCH_TOOLS, Tool, ToolResult, search_text

GH = "ghp_" + "a" * 36
PEM = "-----BEGIN PRIVATE KEY-----\nMIIabcNEEDLE\n-----END PRIVATE KEY-----\n"


class SearchCase(unittest.TestCase):
    def setUp(self):
        base = os.path.realpath(tempfile.mkdtemp(prefix="keel-search-"))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        self.base, self.repo = base, os.path.join(base, "repo")
        os.makedirs(self.repo)

    def write(self, rel, data):
        path = os.path.join(self.repo, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        return path

    def search(self, query, path=None, mark=lambda p: False, redact=lambda t: t, **kw):
        return search_text(path or self.repo, query, mark=mark, redact=redact, **kw)

    def run_tool(self, query, path=".", patterns=(), **policy):
        profile = AgentProfile("t", "s", dict(SEARCH_TOOLS), redact_patterns=patterns,
                               path_policy=PathPolicy(roots=(self.repo,), **policy))
        return execute(ToolCall("c", "search_text", {"path": path, "query": query}), profile)


class MatchingTests(SearchCase):
    def test_reports_file_line_and_offset_in_order(self):
        b = self.write("b/B.txt", "x\r\nfind me\r\n")
        a = self.write("a/A.txt", "find me\nno\nfind me too\n")
        r = self.search("find me")
        self.assertFalse(r.is_error)
        self.assertEqual(r.text, f"{a}\n  1 (offset 0): find me\n  3 (offset 11): find me too\n"
                                 f"{b}\n  2 (offset 3): find me")
        self.assertEqual(r.note, "")

    def test_offset_works_in_read_file(self):
        p = self.write("a.txt", "é\nneedle\n")
        self.assertIn("2 (offset 3)", self.search("needle").text)
        self.assertTrue(tools.read_file(p, offset=3).text.startswith("needle"))

    def test_query_is_literal_and_case_sensitive(self):
        self.write("a.txt", "a.c\nabc\nA.C\n")
        r = self.search("a.c")
        self.assertIn("1 (offset 0): a.c", r.text)
        self.assertNotIn("abc", r.text)
        self.assertNotIn("A.C", r.text)

    def test_one_file(self):
        p = self.write("a.txt", "needle\n")
        self.write("b.txt", "needle\n")
        self.assertEqual(self.search("needle", p).text, f"{p}\n  1 (offset 0): needle")

    def test_no_match_is_not_an_error(self):
        self.write("a.txt", "x\n")
        r = self.search("needle")
        self.assertEqual((r.text, r.is_error), ("", False))
        self.assertIn("no match in 1 file(s)", r.note)

    def test_bad_queries(self):
        for bad in ("", "  ", "a\nb", "a\rb", "a\x00b", "x" * 201, 5, None, "\ud800"):
            with self.subTest(query=bad):
                r = self.search(bad)
                self.assertTrue(r.is_error)
                self.assertIn("query", r.text)

    def test_missing_path(self):
        self.assertTrue(self.search("x", os.path.join(self.repo, "nope")).is_error)

    def test_binary_is_skipped_and_counted(self):
        self.write("a.bin", b"needle\x00")
        r = self.search("needle")
        self.assertEqual(r.text, "")
        self.assertIn("1 binary", r.note)


class LimitTests(SearchCase):
    def test_match_cap(self):
        self.write("a.txt", "needle\n" * 10)
        r = self.search("needle", max_matches=3)
        self.assertEqual(r.text.count("needle"), 3)
        self.assertIn("stopped at 3 matches", r.note)

    def test_exactly_the_cap_is_complete(self):
        self.write("a.txt", "needle\n" * 3)
        self.assertEqual(self.search("needle", max_matches=3).note, "")

    def test_long_line_is_cut_around_the_match(self):
        self.write("a.txt", "x" * 5000 + "needle" + "y" * 5000)
        r = self.search("needle")
        self.assertIn("needle", r.text)
        self.assertLess(len(r.text), 600)

    def test_large_file_is_skipped_and_counted(self):
        self.write("a.txt", "needle" + "x" * 100)
        with mock.patch.object(tools, "SEARCH_FILE_MAX_BYTES", 50):
            r = self.search("needle")
        self.assertEqual(r.text, "")
        self.assertIn("1 too large", r.note)

    def test_file_cap_and_deadline_say_the_search_is_incomplete(self):
        for i in range(5):
            self.write(f"{i}.txt", "x")
        for name, value in (("SEARCH_MAX_FILES", 2), ("SEARCH_TIMEOUT_S", -1)):
            with self.subTest(limit=name), mock.patch.object(tools, name, value):
                self.assertIn("incomplete", self.search("needle").note)


class PolicyTests(SearchCase):
    def test_kernel_arguments_are_required_and_not_in_the_schema(self):
        with self.assertRaises(TypeError):
            search_text(self.repo, "x")
        self.assertEqual(sorted(schemas(SEARCH_TOOLS)[0]["parameters"]["properties"]), ["path", "query"])
        profile = AgentProfile("t", "s", dict(SEARCH_TOOLS), path_policy=PathPolicy(roots=(self.repo,)))
        for extra in ("mark", "redact", "max_matches"):
            r = execute(ToolCall("c", "search_text", {"path": ".", "query": "x", extra: "y"}), profile)
            self.assertIn("unknown argument", r.text)

    def test_secret_and_protected_files_are_never_opened(self):
        self.write(".env", "needle\n")
        self.write("sub/id_rsa", "needle\n")
        self.write(".git/config", "needle\n")
        ok = self.write("ok.txt", "needle\n")
        opened = []
        real_open = open

        def spy(path, *a, **k):
            opened.append(path)
            return real_open(path, *a, **k)

        with mock.patch.object(tools, "open", spy, create=True):
            r = self.run_tool("needle", no_read=(".git/**",))
        self.assertEqual(opened, [ok])
        self.assertEqual(r.text, f"{ok}\n  1 (offset 0): needle")
        self.assertIn("3 protected", r.note)

    def test_start_path_goes_through_the_gate(self):
        self.write(".git/config", "needle\n")
        outside = os.path.join(self.base, "o.txt")
        with open(outside, "w") as f:
            f.write("needle")
        for path in ("..", outside, ".git", ".git/config", ".env"):
            with self.subTest(path=path):
                self.assertIn("denied", self.run_tool("needle", path, no_read=(".git/**",)).text)

    def test_links_are_not_followed(self):
        outside = os.path.join(self.base, "outside")
        os.makedirs(outside)
        with open(os.path.join(outside, "o.txt"), "w") as f:
            f.write("needle")
        try:
            os.symlink(outside, os.path.join(self.repo, "dir"), target_is_directory=True)
            os.symlink(os.path.join(outside, "o.txt"), os.path.join(self.repo, "file"))
        except OSError:
            self.skipTest("symlinks not available")
        r = self.run_tool("needle")
        self.assertEqual(r.text, "")
        self.assertIn("2 link", r.note)

    def test_a_failing_marker_fails_closed(self):
        self.write("a.txt", "needle\n")

        def boom(path):
            raise RuntimeError

        r = self.search("needle", mark=boom)
        self.assertEqual(r.text, "")
        self.assertIn("1 protected", r.note)


class RedactionTests(SearchCase):
    def test_a_secret_on_a_matching_line_is_redacted(self):
        self.write("a.txt", f"needle token={GH}\n")
        r = self.run_tool("needle")
        self.assertIn("needle", r.text)
        self.assertNotIn("ghp_", r.text)

    def test_cutting_a_long_line_cannot_split_a_secret(self):
        # Cut first and redact later would leave a prefix too short for the pattern to recognise.
        for pad in range(60, 100):
            self.write("a.txt", "needle" + " " * pad + GH + " " * 300)
            self.assertNotIn("ghp_", self.run_tool("needle").text)

    def test_searching_for_a_secret_does_not_confirm_it(self):
        self.write("a.txt", f"x {GH}\npassword=hunter2\n")
        for guess in (GH, "ghp_a", "password=h", "hunter2"):
            with self.subTest(guess=guess):
                r = self.run_tool(guess)
                self.assertEqual(r.text, "")
                self.assertEqual(r.note, self.run_tool("absent").note)

    def test_inside_a_multi_line_key(self):
        self.write("a.txt", "NEEDLE before\n" + PEM + "NEEDLE after\n")
        r = self.run_tool("NEEDLE")
        self.assertNotIn("MIIabc", r.text)
        self.assertEqual(r.text, "")  # line numbers cannot be trusted, so the file is left out
        self.assertIn("1 with multi-line secrets", r.note)
        guess = self.run_tool("MIIabc")  # only inside the key: must look like any other miss
        self.assertEqual((guess.text, guess.note), ("", self.run_tool("absent").note))

    def test_profile_patterns_apply_before_matching(self):
        self.write("a.txt", "acct 12345678\n")
        self.assertEqual(self.run_tool("1234", patterns=(r"\b\d{8}\b",)).text, "")

    def test_only_tools_that_ask_get_the_redactor(self):
        seen = []

        def fn(path, **kw):
            seen.append(sorted(kw))
            return ToolResult("")

        schema = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
        for needs in (False, True):
            tool = Tool("t", fn, "d", schema, access="list", needs_redact=needs)
            execute(ToolCall("c", "t", {"path": "."}),
                    AgentProfile("t", "s", {"t": tool}, path_policy=PathPolicy(roots=(self.repo,))))
        self.assertEqual(seen, [["mark"], ["mark", "redact"]])


if __name__ == "__main__":
    unittest.main()
