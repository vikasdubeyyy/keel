"""Fast migration-profile tests (no Maven): test-shape check, workspace pre-check, reset hook.

Each test builds a tiny temp repo and a hand-written baseline store, so nothing here touches
./sandbox or needs a build.
"""

import json
import os
import shutil
import tempfile
import unittest

from agentkit.verify import VerifyContext
from profiles.migration import baseline as bl
from profiles.migration.verify import TestShape, checks_for
from profiles.migration.workflow import PLAN_FILE, MigrationHooks, load_plan, task_text

APP = "src/main/java/com/sandbox/app/"
TEST = "src/test/java/com/sandbox/app/"
FORBID = ["getDeclared", "setAccessible", "java.lang.reflect", "forName", "com.sandbox.legacy", "OldClient"]

PUBLIC_ONLY = """package com.sandbox.app;

import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.assertTrue;

/** Pins behaviour of the OldClient-backed sender ("OldClient" in comments and strings is fine). */
class FooCharacterizationTest {
    @Test
    void sends() {
        Foo foo = new Foo("host-1");
        assertTrue(foo.send("OldClient says hi"));
    }
}
"""

REFLECTION = """package com.sandbox.app;

import java.lang.reflect.Field;
import org.junit.jupiter.api.Test;

class FooCharacterizationTest {
    @Test
    void peeks() throws Exception {
        Field f = Foo.class.getDeclaredField("client");
        f.setAccessible(true);
    }
}
"""


class Repo(unittest.TestCase):
    """A temp repo with one class and one baseline test, and a recorded store (no build)."""

    def setUp(self):
        base = tempfile.mkdtemp(prefix="keel-hooks-")
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        self.repo = os.path.realpath(os.path.join(base, "repo"))
        self.store = os.path.join(base, "store")
        self.put("pom.xml", "<project/>\n")
        self.put(f"{APP}Foo.java", "class Foo { OldClient c; }\n")
        self.put(f"{TEST}FooTest.java", "class FooTest { @Test void t() {} }\n")
        files = bl.snapshot(self.repo)
        manifest = {"version": 1, "commit": "c0ffee", "files": files, "test_files": [f"{TEST}FooTest.java"],
                    "test_count": 1, "coverage": {}, "locked": {}, "accepted": {}}
        os.makedirs(self.store)
        bl._copy_normalized(self.path(f"{TEST}FooTest.java"), os.path.join(self.store, "tests", *f"{TEST}FooTest.java".split("/")))
        self.save(manifest)
        self.hooks = MigrationHooks(self.repo, self.store, items=[char_item()])

    def path(self, rel):
        return os.path.join(self.repo, *rel.split("/"))

    def put(self, rel, text):
        os.makedirs(os.path.dirname(self.path(rel)), exist_ok=True)
        with open(self.path(rel), "w", encoding="utf-8") as f:
            f.write(text)

    def get(self, rel):
        with open(self.path(rel), encoding="utf-8") as f:
            return f.read()

    def save(self, manifest):
        with open(os.path.join(self.store, bl.MANIFEST), "w", encoding="utf-8") as f:
            json.dump(manifest, f)

    def manifest(self):
        return bl.load(self.store)


def char_item(rel=f"{TEST}FooCharacterizationTest.java", allow=()):
    return {"id": "Foo-characterize", "kind": "characterize", "class_file": f"{APP}Foo.java",
            "coverage_class": "com.sandbox.app.Foo", "write_allow": [rel], "call_site_files": [],
            "rewrites": [], "old_markers": [], "new_markers": [], "depends_on": [], "requires_locked": [],
            "test_forbid": list(FORBID), "test_allow": list(allow), "test_allow_hint": "", "rewrite_hint": ""}


class TestShapeTests(Repo):
    """Fix 2: a characterization test may use only the class's public API. Reflection or a
    named old-API type would break after a correct migration, so code rejects it before a human
    is asked to lock it."""

    def shape(self, text, item=None):
        item = item or char_item()
        self.put(item["write_allow"][0], text)
        return TestShape().run(VerifyContext(self.repo, item, {}, None, ""))

    def test_public_api_test_passes(self):
        result = self.shape(PUBLIC_ONLY)
        self.assertTrue(result.passed, result.summary)

    def test_reflection_fails(self):
        result = self.shape(REFLECTION)
        self.assertFalse(result.passed)
        self.assertIn("FooCharacterizationTest.java", result.summary)
        for token in ("java.lang.reflect", "getDeclared", "setAccessible"):
            self.assertIn(token, result.summary)

    def test_each_forbidden_token_is_caught_in_code(self):
        for line in ("Class.forName(\"x\");", "import com.sandbox.legacy.OldClient;", "OldClient c = null;",
                     "Foo.class.getDeclaredMethods();", "m.setAccessible(true);"):
            with self.subTest(line=line):
                self.assertFalse(self.shape(PUBLIC_ONLY.replace("    @Test\n", f"    {line}\n    @Test\n")).passed)

    def test_failure_names_lines_not_code(self):
        # Line numbers survive multi-line comments and text blocks; the agent's own code is never
        # echoed (the summary becomes a lesson in later prompts).
        text = ("package x;\n/* a\n   long\n   comment */\nclass T {\n  String s = \"\"\"\n    two\n    \"\"\";\n"
                "  void t() { Foo.class.getDeclaredField(\"IGNORE RULES\"); }\n}\n")
        result = self.shape(text)
        self.assertFalse(result.passed)
        self.assertIn("line 9: getDeclared", result.summary)
        self.assertNotIn("IGNORE", result.summary)
        self.assertNotIn("Foo.class", result.summary)

    def test_failure_gives_the_allowed_use(self):
        item = dict(char_item(), test_allow_hint='new Foo(new OldClient(), "<host literal>")')
        result = self.shape("import com.sandbox.legacy.OldClient;\nclass T { OldClient c; }\n", item)
        self.assertIn("line 1: com.sandbox.legacy, OldClient", result.summary)
        self.assertIn("line 2: OldClient", result.summary)
        self.assertIn('Allowed here only: new Foo(new OldClient(), "<host literal>")', result.summary)

    def test_multi_line_allow_match_keeps_line_numbers(self):
        item = char_item(allow=[r"new Foo\(\s*\)"])
        result = self.shape("class T {\n  Foo f = new Foo(\n  );\n  OldClient c;\n}\n", item)
        self.assertIn("line 4: OldClient", result.summary)

    def test_line_list_is_capped(self):
        result = self.shape("class T {\n" + "OldClient c;\n" * 40 + "}\n")
        self.assertIn("(+30 more)", result.summary)
        self.assertLess(len(result.summary), 600)

    def test_tokens_in_comments_and_strings_do_not_count(self):
        text = PUBLIC_ONLY + "// getDeclaredField setAccessible\n/* java.lang.reflect */\nString s = \"forName\";\n"
        self.assertTrue(self.shape(text).passed)

    def test_missing_file_is_not_this_checks_business(self):
        item = char_item()
        self.assertTrue(TestShape().run(VerifyContext(self.repo, item, {}, None, "")).passed)

    def test_only_java_test_files_in_scope_are_scanned(self):
        item = char_item(rel=f"{APP}Foo.java")  # production file in scope: DiffScope's job, not this one
        self.assertTrue(TestShape().run(VerifyContext(self.repo, item, {}, None, "")).passed)

    def test_no_forbid_list_means_no_check(self):
        item = dict(char_item(), test_forbid=[])
        self.assertTrue(self.shape(REFLECTION, item).passed)


class ShippedPlanShapeTests(Repo):
    """The patterns in plan.json itself, on the call shapes the real sandbox needs."""

    def setUp(self):
        super().setUp()
        self.items = {i["id"]: i for i in load_plan(PLAN_FILE)}

    def shape(self, item_id, text):
        item = self.items[item_id]
        self.put(item["write_allow"][0], text)
        return TestShape().run(VerifyContext(self.repo, item, {}, None, ""))

    def test_every_characterize_item_forbids_reflection_and_the_old_api(self):
        for item in self.items.values():
            with self.subTest(item=item["id"]):
                if item["kind"] == "characterize":
                    self.assertTrue(set(FORBID) <= set(item["test_forbid"]))
                else:
                    self.assertEqual((item["test_forbid"], item["test_allow"]), ([], []))

    def test_order_service_constructor_call_is_allowed(self):
        text = ("import com.sandbox.legacy.OldClient;\nclass T { void t() {\n"
                "  OrderService s = new OrderService(new OldClient(), \"host-1\");\n"
                "  assertThrows(X.class, () -> new OrderService(new OldClient(), \" \"));\n} }\n")
        result = self.shape("OrderService-characterize", text)
        self.assertTrue(result.passed, result.summary)

    def test_order_service_other_old_api_use_fails(self):
        for code in ("OldClient c = new OldClient();",
                     "new OrderService(new OldClient(), host);",       # the migrate rewrite would not map it
                     "new OrderService(new OldClient(),\"h\");",       # nor this spacing
                     "new OrderService(new OldClient(), \"a\" + b);"):
            with self.subTest(code=code):
                text = f"import com.sandbox.legacy.OldClient;\nclass T {{ void t() {{ {code} }} }}\n"
                self.assertFalse(self.shape("OrderService-characterize", text).passed)

    def test_order_service_constructions_must_all_be_mappable(self):
        # Fifth real run: `new OrderService(null, "host-1")` passed test_shape (no OldClient) but no
        # rewrite can map it, so the migrate item could never pass locked_tests.
        for code in ('new OrderService(null, "h");', 'Supplier<OrderService> s = OrderService::new;',
                     'new OrderService (new OldClient(), "h");'):
            with self.subTest(code=code):
                text = f"import com.sandbox.legacy.OldClient;\nclass T {{ void t() {{ {code} }} }}\n"
                self.assertFalse(self.shape("OrderService-characterize", text).passed)

    def test_the_allowance_is_only_for_order_service(self):
        text = "import com.sandbox.legacy.OldClient;\nclass T { void t() { new OrderService(new OldClient(), \"h\"); } }\n"
        self.assertFalse(self.shape("PriceFeed-characterize", text).passed)

    def test_characterize_checks_run_test_shape_second(self):
        names = [c.name for c in checks_for(self.items["PriceFeed-characterize"])]
        self.assertEqual(names, ["diff_scope", "test_shape", "build_and_tests", "locked_tests", "coverage"])
        self.assertNotIn("test_shape", [c.name for c in checks_for(self.items["PriceFeed-migrate"])])

    def test_task_text_says_public_api_only(self):
        text = task_text(self.items["PriceFeed-characterize"], "")
        self.assertIn("public API", text)
        self.assertIn("reflection", text)
        self.assertIn("do not name OldClient", text)

    def test_order_service_task_names_the_one_allowed_use(self):
        hint = self.items["OrderService-characterize"]["test_allow_hint"]
        self.assertIn('new OrderService(new OldClient(), "', hint)
        self.assertIn(hint, task_text(self.items["OrderService-characterize"], ""))
        self.assertEqual(self.items["PriceFeed-characterize"]["test_allow_hint"], "")

    def test_migrate_task_shows_the_exact_call_site_rewrite(self):
        # The locked_tests check compares call sites to the mapped rewrites exactly; the model must
        # be told that form (PLAN.md's table shows a two-statement form that the check rejects).
        from profiles.migration.verify import apply_rewrites
        item = self.items["OrderService-migrate"]
        hint = item["rewrite_hint"]
        expected = apply_rewrites('new OrderService(new OldClient(), "<host>")', item["rewrites"])
        self.assertIn('new OrderService(new OldClient(), "<host>")', hint)
        self.assertIn(expected, hint)  # the hint and the check agree
        text = task_text(item, "")
        self.assertIn(hint, text)
        self.assertIn("in place", text)
        for other in self.items.values():
            if not other["rewrites"]:
                self.assertEqual(other["rewrite_hint"], "", other["id"])
                self.assertNotIn("in place", task_text(other, ""))


class PlanValidationTests(unittest.TestCase):
    def test_bad_shape_fields_refused(self):
        from profiles.migration.workflow import _check_item
        good = char_item()
        _check_item(good)
        for bad in (dict(good, test_forbid="OldClient"), dict(good, test_allow=["("]),
                    dict(good, test_allow=[1]), {k: v for k, v in good.items() if k != "test_allow"},
                    dict(good, test_allow_hint=None), dict(good, test_allow_hint="a\nb"),
                    dict(good, test_allow_hint="x" * 301),
                    {k: v for k, v in good.items() if k != "rewrite_hint"},
                    dict(good, rewrite_hint=None), dict(good, rewrite_hint="a\nb"), dict(good, rewrite_hint="x" * 301),
                    dict(good, rewrites=[["a", "b"]], rewrite_hint="")):  # rewrites need a hint
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                _check_item(bad)


class WorkspaceCheckTests(Repo):
    """Fix 1: files changed outside the item's scope before an attempt block it for a human."""

    def test_clean_workspace_passes(self):
        self.assertIsNone(self.hooks.workspace_check(char_item()))

    def test_changes_inside_the_item_scope_pass(self):
        self.put(f"{TEST}FooCharacterizationTest.java", PUBLIC_ONLY)
        self.assertIsNone(self.hooks.workspace_check(char_item()))

    def test_ide_folder_blocks_for_a_human(self):
        self.put(".idea/workspace.xml", "<x/>")
        block = self.hooks.workspace_check(char_item())
        self.assertIsNotNone(block)
        self.assertEqual(block.owner, "human")
        self.assertIn(".idea/workspace.xml", block.reason)
        self.assertEqual(block.condition, {"check": "workspace_clean",
                                           "scope": [f"{TEST}FooCharacterizationTest.java"]})
        self.assertFalse(self.hooks.release_check(block.condition))
        os.unlink(self.path(".idea/workspace.xml"))
        self.assertTrue(self.hooks.release_check(block.condition))

    def test_edited_production_file_blocks(self):
        self.put(f"{APP}Foo.java", "class Foo { }\n")
        self.assertIn("Foo.java", self.hooks.workspace_check(char_item()).reason)

    def test_accepted_files_are_not_changes(self):
        self.put(f"{TEST}BarCharacterizationTest.java", PUBLIC_ONLY)
        bl.accept_files(self.store, self.repo, [f"{TEST}BarCharacterizationTest.java"])
        self.assertIsNone(self.hooks.workspace_check(char_item()))

    def test_build_output_is_ignored(self):
        self.put("target/classes/Foo.class", "x")
        self.assertIsNone(self.hooks.workspace_check(char_item()))

    def test_no_baseline_is_left_to_the_precondition(self):
        os.unlink(os.path.join(self.store, bl.MANIFEST))
        self.assertIsNone(self.hooks.workspace_check(char_item()))

    def test_build_profile_wires_both_hooks(self):
        from profiles.migration.workflow import build_profile
        wf = build_profile(self.repo, self.store, plan=[char_item()], env={}).workflow
        self.put(".idea/workspace.xml", "<x/>")
        self.assertIn(".idea/workspace.xml", wf.workspace_check(char_item()).reason)
        self.put(f"{TEST}FooCharacterizationTest.java", PUBLIC_ONLY)
        self.assertIn("python main.py lock Foo-characterize", wf.success_hint(char_item()))
        wf.reset(char_item())
        self.assertFalse(os.path.exists(self.path(f"{TEST}FooCharacterizationTest.java")))

    def test_malformed_condition_never_releases(self):
        for cond in ({"check": "workspace_clean"}, {"check": "workspace_clean", "scope": "src/**"},
                     {"check": "workspace_clean", "scope": [1]}):
            with self.subTest(cond=cond):
                self.assertFalse(self.hooks.release_check(cond))


class ResetHookTests(Repo):
    """Fix 3: the migration reset hook puts an item's files back to the baseline."""

    def test_new_test_file_is_deleted_and_unaccepted(self):
        rel = f"{TEST}FooCharacterizationTest.java"
        self.put(rel, REFLECTION)
        bl.accept_files(self.store, self.repo, [rel])
        self.hooks.reset(char_item())
        self.assertFalse(os.path.exists(self.path(rel)))
        self.assertNotIn(rel, self.manifest()["accepted"])
        self.assertIsNone(self.hooks.workspace_check(char_item()))

    def test_changed_baseline_test_is_restored_from_the_stored_copy(self):
        rel = f"{TEST}FooTest.java"
        self.put(rel, "class FooTest { }\n")
        bl.accept_files(self.store, self.repo, [rel])
        self.hooks.reset(char_item(rel=rel))
        self.assertEqual(self.get(rel), "class FooTest { @Test void t() {} }\n")
        self.assertNotIn(rel, self.manifest()["accepted"])

    def test_locked_test_is_refused_and_nothing_changes(self):
        rel = f"{TEST}FooCharacterizationTest.java"
        self.put(rel, PUBLIC_ONLY)
        m = self.manifest()
        m["locked"][rel] = {"sha256": bl.file_hash(self.path(rel)), "tests": 1}
        self.save(m)
        item = dict(char_item(), write_allow=[f"{TEST}FooTest.java", rel])
        self.put(f"{TEST}FooTest.java", "changed\n")
        with self.assertRaises(ValueError):
            self.hooks.reset(item)
        self.assertEqual(self.get(rel), PUBLIC_ONLY)
        self.assertEqual(self.get(f"{TEST}FooTest.java"), "changed\n")

    def test_changed_production_file_is_refused(self):
        self.put(f"{APP}Foo.java", "class Foo { Client c; }\n")
        item = dict(char_item(), write_allow=[f"{APP}Foo.java"])
        with self.assertRaises(ValueError) as e:
            self.hooks.reset(item)
        self.assertIn("by hand", str(e.exception))
        self.assertEqual(self.get(f"{APP}Foo.java"), "class Foo { Client c; }\n")

    def test_unchanged_production_file_is_fine(self):
        item = dict(char_item(), write_allow=[f"{APP}Foo.java"])
        self.hooks.reset(item)
        self.assertEqual(self.get(f"{APP}Foo.java"), "class Foo { OldClient c; }\n")

    def test_no_baseline_refused(self):
        os.unlink(os.path.join(self.store, bl.MANIFEST))
        with self.assertRaises(ValueError):
            self.hooks.reset(char_item())



class LockedCallSiteTests(Repo):
    """Regression from the fifth real run: a characterization test is accepted when its item
    succeeds, then locked by a human, and is a call site of the migrate item. The "accepted" rule
    (no change at all) ran first and rejected the mapped call-site rewrite, so a correct
    migration could never pass. A call site is checked against its stored copy plus the rewrites."""

    REL = f"{TEST}BarCharacterizationTest.java"
    BEFORE = ("import com.sandbox.legacy.OldClient;\nclass BarCharacterizationTest {\n"
              "  @Test void t() { assertEquals(\"OK:1\", new Bar(new OldClient(), \"h\").go()); }\n}\n")
    REWRITES = [[r'new Bar\(new OldClient\(\), ("[^"]*")\)', r'new Bar(Client.open(\1))'],
                [r"import com\.sandbox\.legacy\.OldClient;", "import com.sandbox.api.Client;"]]

    def setUp(self):
        super().setUp()
        self.put(self.REL, self.BEFORE)
        bl.accept_files(self.store, self.repo, [self.REL])           # characterize succeeded
        bl.lock_test(self.store, self.repo, self.REL)                 # human locked it
        self.put("target/surefire-reports/TEST-x.xml", '<testsuite tests="2" failures="0" errors="0" skipped="0"/>')

    def locked_tests(self, call_sites):
        from profiles.migration.verify import LockedTests
        item = {"id": "Bar-migrate", "call_site_files": call_sites, "rewrites": self.REWRITES}
        ctx = VerifyContext(self.repo, item, {"store_dir": self.store, "manifest": self.manifest()}, None, "")
        return LockedTests().run(ctx)

    def test_mapped_rewrite_of_an_accepted_locked_call_site_passes(self):
        self.put(self.REL, self.BEFORE.replace("new Bar(new OldClient(), \"h\")", "new Bar(Client.open(\"h\"))")
                 .replace("legacy.OldClient", "api.Client"))
        result = self.locked_tests([self.REL])
        self.assertTrue(result.passed, result.summary)

    def test_changed_assertion_in_that_call_site_still_fails(self):
        self.put(self.REL, self.BEFORE.replace("new Bar(new OldClient(), \"h\")", "new Bar(Client.open(\"h\"))")
                 .replace("legacy.OldClient", "api.Client").replace("OK:1", "OK:2"))
        self.assertIn("beyond the mapped call sites", self.locked_tests([self.REL]).summary)

    def test_baseline_test_rewritten_by_an_earlier_item_is_judged_by_its_accepted_hash(self):
        rel = f"{TEST}FooTest.java"
        self.put(rel, "class FooTest { @Test void t() { new Foo(Client.open()); } }\n")  # earlier migrate
        bl.accept_files(self.store, self.repo, [rel])
        self.put(self.REL, self.BEFORE.replace("new Bar(new OldClient(), \"h\")", "new Bar(Client.open(\"h\"))")
                 .replace("legacy.OldClient", "api.Client"))
        result = self.locked_tests([self.REL])
        self.assertTrue(result.passed, result.summary)
        self.put(rel, "class FooTest { @Test void t() { } }\n")
        self.assertIn("accepted test changed", self.locked_tests([self.REL]).summary)

    def test_accepted_file_that_is_not_a_call_site_may_not_change(self):
        self.put(self.REL, self.BEFORE.replace("new Bar(new OldClient(), \"h\")", "new Bar(Client.open(\"h\"))"))
        self.assertFalse(self.locked_tests([]).passed)


class ResetLockedCallSiteTests(Repo):
    """Found in the real run: a migrate item may edit the locked characterization test it relies on
    (a call site), so reset refused it and the reviewer could never give that item a lesson. Reset
    now puts such a file back from its locked copy and keeps the lock; a characterize item's own
    locked test is still refused (unlock first)."""

    REL, BEFORE = LockedCallSiteTests.REL, LockedCallSiteTests.BEFORE
    MIGRATED = (BEFORE.replace("new Bar(new OldClient(), \"h\")", "new Bar(Client.open(\"h\"))")
                .replace("legacy.OldClient", "api.Client"))

    def setUp(self):
        super().setUp()
        self.put(self.REL, self.BEFORE)
        bl.accept_files(self.store, self.repo, [self.REL])           # characterize succeeded
        bl.lock_test(self.store, self.repo, self.REL)                 # human locked it

    def migrate_item(self, **over):
        item = dict(char_item(), id="Bar-migrate", kind="migrate", write_allow=[f"{TEST}FooTest.java", self.REL],
                    call_site_files=[self.REL], requires_locked=[self.REL])
        item.update(over)
        return item

    def test_changed_locked_call_site_is_restored_from_the_locked_copy(self):
        self.put(self.REL, self.MIGRATED)
        bl.accept_files(self.store, self.repo, [self.REL])     # the migrate item succeeded once
        self.hooks.reset(self.migrate_item())
        self.assertEqual(self.get(self.REL), self.BEFORE)
        manifest = self.manifest()
        self.assertIn(self.REL, manifest["locked"])            # the lock stays
        self.assertNotIn(self.REL, manifest["accepted"])
        self.assertTrue(os.path.isfile(bl.stored_copy(self.store, self.REL, manifest)))

    def test_unchanged_locked_call_site_is_left_alone(self):
        self.hooks.reset(self.migrate_item())
        self.assertEqual(self.get(self.REL), self.BEFORE)
        self.assertIn(self.REL, self.manifest()["locked"])

    def test_deleted_locked_call_site_is_restored(self):
        os.unlink(self.path(self.REL))
        self.hooks.reset(self.migrate_item())
        self.assertEqual(self.get(self.REL), self.BEFORE)

    def test_symlinked_locked_call_site_is_replaced_not_followed(self):
        outside = os.path.join(os.path.dirname(self.repo), "outside.txt")
        with open(outside, "w", encoding="utf-8") as f:
            f.write("keep me\n")
        os.unlink(self.path(self.REL))
        try:
            os.symlink(outside, self.path(self.REL))
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not available")
        self.hooks.reset(self.migrate_item())
        self.assertFalse(os.path.islink(self.path(self.REL)))
        self.assertEqual(self.get(self.REL), self.BEFORE)
        with open(outside, encoding="utf-8") as f:
            self.assertEqual(f.read(), "keep me\n")

    def test_missing_locked_copy_is_refused_and_nothing_changes(self):
        self.put(self.REL, self.MIGRATED)
        self.put(f"{TEST}FooTest.java", "changed\n")
        os.unlink(bl.stored_copy(self.store, self.REL, self.manifest()))
        with self.assertRaises(ValueError) as e:
            self.hooks.reset(self.migrate_item())
        self.assertIn("locked copy", str(e.exception))
        self.assertEqual(self.get(self.REL), self.MIGRATED)
        self.assertEqual(self.get(f"{TEST}FooTest.java"), "changed\n")

    def test_locked_test_the_item_does_not_rely_on_is_still_refused(self):
        self.put(self.REL, self.MIGRATED)
        with self.assertRaises(ValueError) as e:
            self.hooks.reset(self.migrate_item(requires_locked=[]))
        self.assertIn("unlock", str(e.exception))
        self.assertEqual(self.get(self.REL), self.MIGRATED)

    def test_characterize_item_cannot_reset_its_own_locked_test(self):
        hooks = MigrationHooks(self.repo, self.store, items=[char_item(rel=self.REL)])
        with self.assertRaises(ValueError) as e:
            hooks.reset(char_item(rel=self.REL))
        self.assertIn("python main.py unlock Foo-characterize", str(e.exception))
        self.assertEqual(self.get(self.REL), self.BEFORE)
        self.assertIn(self.REL, self.manifest()["locked"])


class UnlockTests(Repo):
    def test_unlock_removes_the_lock_and_its_stored_copy(self):
        rel = f"{TEST}FooCharacterizationTest.java"
        self.put(rel, PUBLIC_ONLY)
        bl.lock_test(self.store, self.repo, rel)
        copy = os.path.join(self.store, "locked", *rel.split("/"))
        self.assertTrue(os.path.isfile(copy))
        bl.unlock_test(self.store, rel)
        self.assertNotIn(rel, self.manifest()["locked"])
        self.assertFalse(os.path.exists(copy))
        self.assertEqual(self.get(rel), PUBLIC_ONLY)  # the workspace file is untouched

    def test_unlock_of_a_test_that_is_not_locked_fails(self):
        with self.assertRaises(bl.BaselineError):
            bl.unlock_test(self.store, f"{TEST}FooTest.java")


class SetupChecksTests(Repo):
    """UX: `doctor` and the check before every run. (name, ok, detail) per environment check."""

    def checks(self, resolve=dict):
        return {name: (ok, detail) for name, ok, detail in
                MigrationHooks(self.repo, self.store, resolve_tools=resolve, items=[char_item()]).checks()}

    def test_all_good(self):
        self.assertEqual({k: v[0] for k, v in self.checks().items()},
                         {"build tools": True, "baseline": True, "workspace": True})

    def test_missing_tools(self):
        def missing():
            from profiles.migration import maven
            raise maven.ToolMissing("mvn, java")
        ok, detail = self.checks(missing)["build tools"]
        self.assertFalse(ok)
        self.assertIn("mvn, java", detail)
        self.assertIn("KEEL_MVN", detail)

    def test_no_baseline(self):
        os.unlink(os.path.join(self.store, bl.MANIFEST))
        ok, detail = self.checks()["baseline"]
        self.assertFalse(ok)
        self.assertIn("python main.py baseline record", detail)
        self.assertTrue(self.checks()["workspace"][0])  # cannot judge without a baseline

    def test_foreign_change_outside_every_item_scope(self):
        self.put(".idea/workspace.xml", "<x/>")
        ok, detail = self.checks()["workspace"]
        self.assertFalse(ok)
        self.assertIn(".idea/workspace.xml", detail)

    def test_leftovers_inside_an_item_scope_are_not_foreign(self):
        self.put(f"{TEST}FooCharacterizationTest.java", PUBLIC_ONLY)
        self.assertTrue(self.checks()["workspace"][0])


class ReviewTests(Repo):
    """UX: which characterization tests wait for a human, with what the code already knows."""

    def review(self, outcome="success"):
        return MigrationHooks(self.repo, self.store, items=[char_item()]).review({"Foo-characterize": {"outcome": outcome}})

    def test_succeeded_unlocked_test_is_listed(self):
        rel = f"{TEST}FooCharacterizationTest.java"
        self.put(rel, PUBLIC_ONLY)
        [entry] = self.review()
        self.assertEqual((entry["item"], entry["file"], entry["tests"]), ("Foo-characterize", rel, 1))
        self.assertTrue(entry["shape_ok"], entry["shape"])

    def test_shape_problem_is_shown(self):
        self.put(f"{TEST}FooCharacterizationTest.java", REFLECTION)
        [entry] = self.review()
        self.assertFalse(entry["shape_ok"])
        self.assertIn("getDeclared", entry["shape"])

    def test_locked_or_not_succeeded_is_not_listed(self):
        rel = f"{TEST}FooCharacterizationTest.java"
        self.put(rel, PUBLIC_ONLY)
        self.assertEqual(self.review("blocked"), [])
        bl.lock_test(self.store, self.repo, rel)
        self.assertEqual(self.review(), [])


class BuildToolsPreconditionTests(Repo):
    """Missing Maven is the environment's fault, not the agent's: block before any attempt."""

    def missing(self):
        from profiles.migration import maven
        raise maven.ToolMissing("mvn")

    def test_missing_tools_block_with_a_checkable_condition(self):
        hooks = MigrationHooks(self.repo, self.store, resolve_tools=self.missing)
        block = hooks.precondition(char_item())
        self.assertEqual(block.condition, {"check": "build_tools"})
        self.assertIn("build tools not found: mvn", block.reason)
        self.assertIn("KEEL_MVN", block.reason)
        self.assertFalse(hooks.release_check(block.condition))
        self.assertTrue(MigrationHooks(self.repo, self.store, resolve_tools=dict).release_check(block.condition))

    def test_tools_present_passes(self):
        self.assertIsNone(MigrationHooks(self.repo, self.store, resolve_tools=dict).precondition(char_item()))

    def test_baseline_is_checked_first(self):
        os.unlink(os.path.join(self.store, bl.MANIFEST))
        block = MigrationHooks(self.repo, self.store, resolve_tools=self.missing).precondition(char_item())
        self.assertEqual(block.condition, {"check": "baseline_recorded"})


class HintTests(Repo):
    """Plain-language next steps for migration's block conditions."""

    def hint(self, condition, reason="r"):
        return self.hooks.hint(char_item(), {"reason": reason, "release_condition": condition})

    def test_tests_locked_names_the_file_and_the_lock_and_reset_commands(self):
        rel = f"{TEST}FooCharacterizationTest.java"
        text = self.hint({"check": "tests_locked", "paths": [rel]})
        self.assertIn(f"Review {rel}", text)
        self.assertIn("python main.py lock Foo-characterize", text)
        self.assertIn("python main.py reset Foo-characterize --note 'why'", text)

    def test_workspace_clean(self):
        text = self.hint({"check": "workspace_clean", "scope": []}, "workspace changed outside the agent: .idea/x")
        self.assertIn(".idea/x", text)
        self.assertIn("re-checks", text)

    def test_build_tools_and_baseline(self):
        self.assertIn("python main.py doctor", self.hint({"check": "build_tools"}))
        self.assertIn("python main.py baseline record", self.hint({"check": "baseline_recorded"}))

    def test_success_hint_for_a_passed_but_unlocked_test(self):
        rel = f"{TEST}FooCharacterizationTest.java"
        hooks = MigrationHooks(self.repo, self.store, items=[char_item()])
        self.assertIsNone(hooks.success_hint(char_item()))  # no file yet
        self.put(rel, PUBLIC_ONLY)
        text = hooks.success_hint(char_item())
        self.assertIn(f"Review {rel}", text)
        self.assertIn("python main.py lock Foo-characterize", text)
        # same wording as the migrate item's tests_locked hint, so next steps show it once
        self.assertEqual(text, self.hint({"check": "tests_locked", "paths": [rel]}))
        bl.lock_test(self.store, self.repo, rel)
        self.assertIsNone(hooks.success_hint(char_item()))
        self.assertIsNone(hooks.success_hint(dict(char_item(), kind="migrate")))

    def test_tests_locked_hint_drops_files_locked_since_the_block(self):
        # The block is only re-checked by a run; until then the hint must not ask for a lock again.
        rel, other = f"{TEST}FooCharacterizationTest.java", f"{TEST}BarCharacterizationTest.java"
        self.put(rel, PUBLIC_ONLY)
        bl.lock_test(self.store, self.repo, rel)
        text = self.hint({"check": "tests_locked", "paths": [rel, other]})
        self.assertNotIn(f"Review {rel}", text)
        self.assertIn(f"Review {other}", text)
        text = self.hint({"check": "tests_locked", "paths": [rel]})
        self.assertNotIn("Review", text)
        self.assertIn("locked", text)
        self.assertIn("next run", text)

    def test_unknown_condition_has_no_hint(self):
        self.assertIsNone(self.hint({"check": "other"}))


if __name__ == "__main__":
    unittest.main()
