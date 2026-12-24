"""Tests for agentkit.paths.classify_path: the single path check every file tool goes through."""

import os
import shutil
import subprocess
import tempfile
import unittest

from agentkit.paths import PathPolicy, classify_path


def make_link(link, target):
    """Directory link: a symlink where permitted, else a Windows junction (no admin needed)."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        r = subprocess.run(["cmd", "/c", "mklink", "/J", link, target], capture_output=True)
        if r.returncode == 0:
            return
    raise unittest.SkipTest("cannot create directory links here")


class PathCase(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="keel-paths-")
        self.root = os.path.join(self.base, "work")
        self.sibling = os.path.join(self.base, "work-secrets")
        os.makedirs(os.path.join(self.root, "src"))
        os.makedirs(os.path.join(self.root, ".git"))
        os.makedirs(self.sibling)
        for rel in ("src/A.java", ".git/config", "pom.xml", "TRAPS.md"):
            with open(os.path.join(self.root, *rel.split("/")), "w") as f:
                f.write("x")
        self.policy = PathPolicy(
            roots=(self.root,),
            no_read=(".git/**", ".mvn/**", "TRAPS.md"),
            no_write=("src/test/**", "pom.xml"),
            write_allow=("**",),  # M5: without a write scope every write is denied
        )

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def kind(self, path, mode="read", policy=None):
        return classify_path(path, policy or self.policy, mode).kind


class WorkspaceTests(PathCase):
    def test_inside_ok_and_real_path_returned(self):
        v = classify_path("src/A.java", self.policy, "read")
        self.assertEqual(v.kind, "ok")
        self.assertEqual(os.path.normcase(v.real),
                         os.path.normcase(os.path.realpath(os.path.join(self.root, "src", "A.java"))))

    def test_root_itself_ok(self):
        self.assertEqual(self.kind(self.root, "list"), "ok")
        self.assertEqual(self.kind(".", "list"), "ok")

    def test_dotdot_traversal(self):
        self.assertEqual(self.kind("../work-secrets"), "outside")
        self.assertEqual(self.kind("src/../../work-secrets/x"), "outside")
        self.assertEqual(self.kind(os.path.join("src", "..", "..", "x")), "outside")

    def test_absolute_outside(self):
        self.assertEqual(self.kind(self.base), "outside")

    def test_sibling_prefix_is_outside(self):
        # "/work-secrets" starts with "/work" as a string; the trailing-separator check catches it.
        self.assertEqual(self.kind(self.sibling), "outside")
        self.assertEqual(self.kind(os.path.join(self.sibling, "x")), "outside")

    def test_relative_paths_resolve_against_root_not_cwd(self):
        old = os.getcwd()
        os.chdir(self.base)
        try:
            v = classify_path("pom.xml", self.policy, "read")
            self.assertEqual(v.kind, "ok")
            self.assertTrue(os.path.normcase(v.real).startswith(os.path.normcase(os.path.realpath(self.root))))
        finally:
            os.chdir(old)

    def test_tilde_and_env_vars_are_not_expanded(self):
        v = classify_path("~/x", self.policy, "read")
        self.assertEqual(v.kind, "ok")  # a directory literally named "~" inside the root
        self.assertIn(os.path.normcase(os.path.realpath(self.root)), os.path.normcase(v.real))
        self.assertEqual(self.kind("$HOME/x"), "ok")
        self.assertEqual(self.kind("%USERPROFILE%/x"), "ok")

    def test_link_escape_is_outside(self):
        link = os.path.join(self.root, "escape")
        make_link(link, self.sibling)
        self.assertEqual(self.kind("escape"), "outside")
        self.assertEqual(self.kind("escape/anything"), "outside")

    def test_link_inside_to_inside_is_ok(self):
        link = os.path.join(self.root, "alias")
        make_link(link, os.path.join(self.root, "src"))
        self.assertEqual(self.kind("alias/A.java"), "ok")

    def test_link_into_protected_is_protected(self):
        link = os.path.join(self.root, "notgit")
        make_link(link, os.path.join(self.root, ".git"))
        self.assertEqual(self.kind("notgit/config"), "protected")


class SecretTests(PathCase):
    def test_secrets_inside_workspace(self):
        for name in (".env", ".env.local", "src/id_rsa", "id_rsa.pub", "cert.pem", "keystore.jks",
                     "a.key", "b.p12", "c.pfx", ".netrc", ".git-credentials", ".npmrc", ".pypirc"):
            with self.subTest(name):
                self.assertEqual(self.kind(name), "secret")

    def test_secret_case_insensitive(self):
        self.assertEqual(self.kind(".ENV"), "secret")
        self.assertEqual(self.kind("ID_RSA"), "secret")
        self.assertEqual(self.kind("Cert.PEM"), "secret")

    def test_secret_checked_before_workspace(self):
        home = os.path.expanduser("~")
        for rel in (".ssh/config", ".aws/credentials", ".m2/settings.xml", ".gnupg/x",
                    ".docker/config.json", ".kube/config"):
            with self.subTest(rel):
                v = classify_path(os.path.join(home, *rel.split("/")), self.policy, "read")
                self.assertEqual(v.kind, "secret")

    def test_m2_repository_is_not_secret(self):
        home = os.path.expanduser("~")
        self.assertEqual(self.kind(os.path.join(home, ".m2", "repository", "x.jar")), "outside")

    def test_extra_secrets_from_profile(self):
        p = PathPolicy(roots=(self.root,), extra_secrets=("*.token",))
        self.assertEqual(self.kind("deploy.token", policy=p), "secret")
        self.assertEqual(self.kind("deploy.txt", policy=p), "ok")

    def test_ambiguous_extra_secret_rejected(self):
        with self.assertRaises(ValueError):
            PathPolicy(roots=(self.root,), extra_secrets=("conf/secret.txt",))


class ProtectedTests(PathCase):
    def test_protected_reads(self):
        for p in (".git", ".git/config", ".git/objects/ab/cd", ".mvn/jvm.config", "TRAPS.md"):
            with self.subTest(p):
                self.assertEqual(self.kind(p), "protected")

    def test_protected_case_insensitive(self):
        self.assertEqual(self.kind(".GIT/config"), "protected")
        self.assertEqual(self.kind("traps.md"), "protected")

    def test_segment_match_not_prefix(self):
        self.assertEqual(self.kind(".github/workflows/ci.yml"), "ok")
        self.assertEqual(self.kind("src/.gitignore"), "ok")
        self.assertEqual(self.kind("TRAPS.md.bak"), "ok")

    def test_write_mode(self):
        self.assertEqual(self.kind("pom.xml", "write"), "protected")
        self.assertEqual(self.kind("src/test/java/X.java", "write"), "protected")
        self.assertEqual(self.kind("src/main/java/X.java", "write"), "ok")
        self.assertEqual(self.kind(".git/config", "write"), "protected")  # no_read implies no_write
        self.assertEqual(self.kind("pom.xml", "read"), "ok")

    def test_bad_mode_is_invalid(self):
        self.assertEqual(self.kind("pom.xml", "delete"), "invalid")


class InvalidTests(PathCase):
    def test_invalid_forms(self):
        cases = ["", "a\x00b", "a.txt:stream", "a.txt::$DATA", "C:foo", "1:/x",
                 "\\\\server\\share\\x", "//server/share/x", "\\\\?\\C:\\x", "\\\\.\\pipe\\x",
                 "CON", "nul", "src/aux.txt", "COM1", "lpt9.log", "CONIN$",
                 "TRAPS.md.", ".git./config", "src /A.java", "...", None, 5, ["a"]]
        for p in cases:
            with self.subTest(p=p):
                self.assertEqual(self.kind(p), "invalid")

    def test_drive_absolute_path_allowed_shape(self):
        if os.name != "nt":
            self.skipTest("drive letters are Windows-only")
        self.assertEqual(self.kind(os.path.join(self.root, "pom.xml")), "ok")

    def test_windows_short_name_resolves_to_protected(self):
        if os.name != "nt":
            self.skipTest("8.3 names are Windows-only")
        import ctypes
        target = os.path.join(self.root, "protected-long-name.txt")
        with open(target, "w") as f:
            f.write("x")
        policy = PathPolicy(roots=(self.root,), no_read=("protected-long-name.txt",))
        buf = ctypes.create_unicode_buffer(1024)
        ctypes.windll.kernel32.GetShortPathNameW(target, buf, 1024)
        short = buf.value
        if not short or os.path.basename(short).lower() == "protected-long-name.txt":
            self.skipTest("8.3 short names disabled on this volume")
        self.assertEqual(self.kind(short, policy=policy), "protected")


if __name__ == "__main__":
    unittest.main()
