"""Tests for agentkit.tools: ToolResult, read_file, list_dir."""

import os
import shutil
import tempfile
import time
import unittest

from agentkit.tools import ToolResult, error, list_dir, read_file


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="keel-test-")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def write(self, name, data: bytes):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as f:
            f.write(data)
        return path


class ToolResultTests(unittest.TestCase):
    def test_defaults(self):
        r = ToolResult("hi")
        self.assertEqual((r.text, r.is_error, r.note), ("hi", False, ""))

    def test_error_helper(self):
        r = error("boom")
        self.assertTrue(r.is_error)
        self.assertEqual(r.text, "boom")


class ReadFileTests(TempDirCase):
    def test_reads_small_file(self):
        p = self.write("a.txt", b"hello\n")
        r = read_file(p)
        self.assertFalse(r.is_error)
        self.assertEqual(r.text, "hello\n")
        self.assertEqual(r.note, "")

    def test_not_found(self):
        r = read_file(os.path.join(self.dir, "missing.txt"))
        self.assertTrue(r.is_error)
        self.assertIn("not found", r.text)

    def test_directory(self):
        r = read_file(self.dir)
        self.assertTrue(r.is_error)
        self.assertIn("directory", r.text)

    def test_empty_file(self):
        p = self.write("empty.txt", b"")
        r = read_file(p)
        self.assertFalse(r.is_error)
        self.assertEqual(r.text, "")
        self.assertIn("empty", r.note)

    def test_bad_offsets(self):
        p = self.write("a.txt", b"hello")
        for bad in (-1, "3", 1.5, True, None):
            with self.subTest(offset=bad):
                r = read_file(p, offset=bad)
                self.assertTrue(r.is_error)
                self.assertIn("offset", r.text)

    def test_offset_past_end(self):
        p = self.write("a.txt", b"hello")
        for off in (5, 99):
            with self.subTest(offset=off):
                r = read_file(p, offset=off)
                self.assertTrue(r.is_error)
                self.assertIn("past end", r.text)

    def test_truncation_note(self):
        p = self.write("big.txt", b"x" * 50)
        r = read_file(p, max_bytes=20)
        self.assertEqual(r.text, "x" * 20)
        self.assertIn("showing bytes 0-20 of 50", r.note)
        self.assertIn("offset=20", r.note)

    def test_paging_across_multibyte_cut_reassembles_exactly(self):
        text = "aé€😀b" * 50  # 1-, 2-, 3- and 4-byte characters
        p = self.write("u.txt", text.encode("utf-8"))
        for max_bytes in (1, 2, 3, 5, 7, 64):
            with self.subTest(max_bytes=max_bytes):
                pieces, offset, pages = [], 0, 0
                while True:
                    r = read_file(p, offset=offset, max_bytes=max_bytes)
                    self.assertFalse(r.is_error, r.text)
                    self.assertNotIn("�", r.text)
                    self.assertNotIn("invalid", r.note)
                    pieces.append(r.text)
                    pages += 1
                    self.assertLess(pages, 10_000, "paging did not make progress")
                    if "offset=" not in r.note:
                        break
                    offset = int(r.note.rsplit("offset=", 1)[1].split()[0].rstrip(";"))
                self.assertEqual("".join(pieces), text)

    def test_binary_file_not_shown(self):
        p = self.write("bin.dat", b"abc\x00def\xff")
        r = read_file(p)
        self.assertTrue(r.is_error)
        self.assertIn("binary", r.text)
        self.assertNotIn("abc", r.text)

    def test_invalid_bytes_replaced_and_counted(self):
        p = self.write("bad.txt", b"ok \xff\xfe mid \xc3 end")
        r = read_file(p)
        self.assertFalse(r.is_error)
        self.assertTrue(r.text.startswith("ok "))
        self.assertTrue(r.text.endswith(" end"))
        self.assertEqual(r.text.count("�"), 3)
        self.assertIn("3 invalid", r.note)

    def test_literal_replacement_char_is_not_counted_as_invalid(self):
        p = self.write("fffd.txt", "a�b".encode("utf-8"))
        r = read_file(p)
        self.assertEqual(r.text, "a�b")
        self.assertNotIn("invalid", r.note)

    @unittest.skipIf(os.name == "nt", "chmod-based permission test skipped on Windows")
    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores file modes")
    def test_os_permission_denied(self):
        p = self.write("secret.txt", b"x")
        os.chmod(p, 0)
        try:
            r = read_file(p)
            self.assertTrue(r.is_error)
            self.assertIn("permission", r.text.lower())
        finally:
            os.chmod(p, 0o600)


class ListDirTests(TempDirCase):
    def test_lists_dirs_files_sorted(self):
        os.mkdir(os.path.join(self.dir, "sub"))
        self.write("b.txt", b"12345")
        self.write("a.txt", b"")
        r = list_dir(self.dir)
        self.assertFalse(r.is_error)
        self.assertEqual(r.text.splitlines(), ["a.txt (0 bytes)", "b.txt (5 bytes)", "sub/"])
        self.assertEqual(r.note, "")

    def test_empty(self):
        r = list_dir(self.dir)
        self.assertFalse(r.is_error)
        self.assertEqual(r.text, "")
        self.assertIn("empty", r.note)

    def test_not_found(self):
        r = list_dir(os.path.join(self.dir, "nope"))
        self.assertTrue(r.is_error)
        self.assertIn("not found", r.text)

    def test_not_a_directory(self):
        p = self.write("f.txt", b"x")
        r = list_dir(p)
        self.assertTrue(r.is_error)
        self.assertIn("not a directory", r.text)

    def test_symlink_marked_and_not_followed(self):
        target = os.path.join(self.dir, "realdir")
        os.mkdir(target)
        link = os.path.join(self.dir, "link")
        try:
            os.symlink(target, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not permitted here")
        r = list_dir(self.dir)
        self.assertIn("link [symlink]", r.text.splitlines())
        self.assertNotIn("link/", r.text.splitlines())

    def test_truncation_note(self):
        for i in range(10):
            self.write(f"f{i}.txt", b"")
        r = list_dir(self.dir, max_entries=3)
        self.assertEqual(len(r.text.splitlines()), 3)
        self.assertTrue(r.text.startswith("f0.txt"))
        self.assertIn("first 3 of 10, alphabetical", r.note)


class ListDirHugeTest(unittest.TestCase):
    """100,000 entries: must return 200 entries quickly (setup time is not measured)."""

    N = 100_000

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="keel-huge-")
        for i in range(cls.N):
            open(os.path.join(cls.dir, f"f{i:06d}"), "wb").close()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def test_huge_directory(self):
        start = time.perf_counter()
        r = list_dir(self.dir)
        elapsed = time.perf_counter() - start
        lines = r.text.splitlines()
        self.assertEqual(len(lines), 200)
        self.assertEqual(lines[0], "f000000 (0 bytes)")
        self.assertEqual(lines[-1], "f000199 (0 bytes)")
        self.assertIn(f"first 200 of {self.N}", r.note)
        self.assertLess(elapsed, 5.0)


if __name__ == "__main__":
    unittest.main()
