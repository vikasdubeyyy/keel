"""CLI (main.py): exit codes and human-only commands. No Maven, no model."""

import contextlib
import io
import json
import os
import re
import shutil
import tempfile
import unittest

import main
from agentkit.findings import FindingStore
from agentkit.runner import RunPaths
from agentkit.state import StateStore, new_record

HERE = os.path.dirname(os.path.abspath(__file__))
SANDBOX = os.path.join(os.path.dirname(HERE), "sandbox")


class CliCase(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="keel-cli-")
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.root = os.path.join(self.base, "runs")
        self.paths = RunPaths(self.root)

    def cli(self, *args, env=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main.main(["--repo", SANDBOX, "--runs-root", self.root, *args], env=env or {},
                             dotenv=os.path.join(self.base, ".env"))
        return code, out.getvalue()

    def cmd(self, rest):
        """The command line Keel should print for this test's invocation."""
        return f"python main.py --runs-root {self.root} {rest}"

    def add_finding(self, description="rounding"):
        rec = {"file": "src/main/java/com/sandbox/app/PriceFormatter.java", "line": 9, "category": "bug",
               "description": description}
        return FindingStore(self.paths.findings).add_run([rec], run_id="r1", item_id="i1", log="log.jsonl")[0]


class RunCommandTests(CliCase):
    def test_run_needs_agent_model(self):
        code, out = self.cli("--task-file", os.path.join(SANDBOX, "PLAN.md"), "--unattended")
        self.assertEqual(code, 2)
        self.assertIn("AGENT_MODEL", out)

    def test_run_without_api_key_exits_2(self):
        # M7: the adapter exists now; without a key (env or .env) run stops before any call.
        code, out = self.cli("--task-file", os.path.join(SANDBOX, "PLAN.md"), env={"AGENT_MODEL": "m"})
        self.assertEqual(code, 2)
        self.assertIn("ANTHROPIC_API_KEY", out)

    def test_relative_task_file_is_resolved_against_the_current_folder(self):
        # Regression: "./sandbox/PLAN.md" typed in the project folder was resolved against the
        # workspace root, giving sandbox/sandbox/PLAN.md and a traceback.
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(os.path.dirname(SANDBOX))
        code, out = self.cli("--task-file", os.path.join(".", "sandbox", "PLAN.md"), env={"AGENT_MODEL": "m"})
        self.assertEqual(code, 2)
        self.assertIn("ANTHROPIC_API_KEY", out)  # got past the task file

    def test_missing_task_file_is_a_usage_error(self):
        code, out = self.cli("--task-file", os.path.join(SANDBOX, "NOPE.md"), env={"AGENT_MODEL": "m"})
        self.assertEqual(code, 2)
        self.assertIn("task file", out)

    def test_task_file_must_be_readable_by_policy(self):
        traps = os.path.join(os.path.dirname(SANDBOX), "traps", "TRAPS.md")
        code, out = self.cli("--task-file", traps, env={"AGENT_MODEL": "m"})
        self.assertEqual(code, 2)
        self.assertIn("task file", out)

    def test_plan_md_is_the_default_task_file(self):
        # UX: `python main.py` (or .\keel) alone runs the migration; no flags needed.
        profile = main._migration(SANDBOX, self.paths, None, {}, False)
        task = profile.workflow.task_text(profile.workflow.items[0])
        with open(os.path.join(SANDBOX, "PLAN.md"), encoding="utf-8") as f:
            self.assertIn(f.read().strip()[:200], task)

    def test_launcher_script_forwards_all_arguments(self):
        with open(os.path.join(os.path.dirname(HERE), "keel.cmd"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn('"%~dp0main.py" %*', text)

    def test_unknown_profile(self):
        code, _ = self.cli("--profile", "nope", "status")
        self.assertEqual(code, 2)

    def test_runs_root_inside_repo_refused(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main.main(["--repo", SANDBOX, "--runs-root", os.path.join(SANDBOX, "runs"), "status"], env={})
        self.assertEqual(code, 2)


class DoctorTests(CliCase):
    """UX: one command that checks the whole setup and says how to fix each problem."""

    def test_reports_every_problem_at_once_with_fixes(self):
        code, out = self.cli("doctor")
        self.assertEqual(code, 1)
        for text in ("AGENT_MODEL", "ANTHROPIC_API_KEY", "baseline record"):
            self.assertIn(text, out)
        self.assertIn("FIX", out)

    def test_key_value_is_never_printed(self):
        code, out = self.cli("doctor", env={"AGENT_MODEL": "m", "ANTHROPIC_API_KEY": "sk-secret-value-123"})
        self.assertNotIn("sk-secret-value-123", out)
        self.assertRegex(out, r"OK\s+API key")
        self.assertRegex(out, r"OK\s+model\s+m")

    def test_backend_is_reported_and_an_unknown_one_stops_the_run(self):
        code, out = self.cli("doctor", env={"AGENT_MODEL": "m", "ANTHROPIC_API_KEY": "k"})
        self.assertRegex(out, r"OK\s+LLM backend\s+anthropic")
        code, out = self.cli("doctor", env={"AGENT_MODEL": "m", "KEEL_LLM": "openai"})
        self.assertEqual(code, 1)
        self.assertRegex(out, r"FIX\s+LLM backend")
        self.assertIn("anthropic", out)  # says what is allowed
        code, out = self.cli(env={"AGENT_MODEL": "m", "KEEL_LLM": "openai"})
        self.assertEqual(code, 2)

    def test_run_stops_before_any_model_call_when_setup_is_broken(self):
        code, out = self.cli(env={"AGENT_MODEL": "m", "ANTHROPIC_API_KEY": "k"})
        self.assertEqual(code, 2)
        self.assertIn("baseline record", out)  # temp runs root: no baseline yet
        self.assertIn(self.cmd("doctor"), out)


class SettingsFileTests(CliCase):
    """UX: non-secret settings can live in the git-ignored .env, so a new terminal just works."""

    def write_env(self, text):
        with open(os.path.join(self.base, ".env"), "w", encoding="utf-8") as f:
            f.write(text)

    def test_allowlisted_settings_are_read(self):
        self.write_env('AGENT_MODEL="model-from-file"\nKEEL_MVN=C:/x/mvn.cmd\nOTHER=1\nANTHROPIC_API_KEY=sk-file-key\n')
        settings = main.load_settings(os.path.join(self.base, ".env"))
        self.assertEqual(settings, {"AGENT_MODEL": "model-from-file", "KEEL_MVN": "C:/x/mvn.cmd"})
        code, out = self.cli("doctor")
        self.assertRegex(out, r"OK\s+model\s+model-from-file")
        self.assertRegex(out, r"OK\s+API key")      # found by the adapter's own loader
        self.assertNotIn("sk-file-key", out)

    def test_environment_wins_over_the_file(self):
        self.write_env("AGENT_MODEL=model-from-file\n")
        code, out = self.cli("doctor", env={"AGENT_MODEL": "model-from-env"})
        self.assertRegex(out, r"OK\s+model\s+model-from-env")

    def test_backend_settings_are_read_from_the_file(self):
        self.write_env("KEEL_LLM=ollama\nKEEL_OLLAMA_URL=http://127.0.0.1:9999\nKEEL_OLLAMA_CTX=32768\n"
                       "GEMINI_API_KEY=AIza-not-a-setting\n")
        self.assertEqual(main.load_settings(os.path.join(self.base, ".env")),
                         {"KEEL_LLM": "ollama", "KEEL_OLLAMA_URL": "http://127.0.0.1:9999", "KEEL_OLLAMA_CTX": "32768"})

    def test_doctor_shows_the_model_once_for_every_backend(self):
        # Real run: gemini's own checks repeated the "model" line main.py already prints.
        for backend in ("anthropic", "gemini", "groq"):  # ollama calls a local server; no model line
            with self.subTest(backend=backend):
                code, out = self.cli("doctor", env={"AGENT_MODEL": "m1", "KEEL_LLM": backend})
                self.assertEqual(len(re.findall(r"(?m)^\s+(OK |FIX)\s+model\s", out)), 1, out)

    def test_missing_file_is_fine(self):
        self.assertEqual(main.load_settings(os.path.join(self.base, "nope.env")), {})

    def test_approvals_line(self):
        self.assertIn("only for commands outside the allowlist", main.approvals_line(True))
        self.assertIn("denied", main.approvals_line(False))


class TriageCliTests(CliCase):
    def test_triage_profile_is_registered(self):
        log = os.path.join(self.base, "ci.log")
        with open(log, "w") as f:
            f.write("FAILED\n")
        self.assertEqual(self.cli("--profile", "triage", "status")[0], 0)
        code, out = self.cli("--profile", "triage", "--task-file", log, env={"AGENT_MODEL": "m"})
        self.assertEqual(code, 2)
        self.assertIn("ANTHROPIC_API_KEY", out)

    def test_missing_log_and_baseline_commands(self):
        code, out = self.cli("--profile", "triage", "--task-file", os.path.join(self.base, "nope.log"),
                             env={"AGENT_MODEL": "m"})
        self.assertEqual(code, 2)
        self.assertIn("CI log", out)
        self.assertEqual(self.cli("--profile", "triage", "baseline", "status")[0], 2)


class CommandPrefixTests(CliCase):
    """Real triage run: next steps said `python main.py findings list`, which shows the migration's
    findings. Every printed command must repeat the flags of the current invocation."""

    def ns(self, **kw):
        import argparse
        base = {"profile": "migration", "repo": SANDBOX, "task_file": None, "runs_root": None}
        return argparse.Namespace(**{**base, **kw})

    def test_defaults_need_no_flags(self):
        self.assertEqual(main.command_prefix(self.ns()), "python main.py")

    def test_flags_are_repeated_and_quoted_for_powershell(self):
        other = os.path.join(self.base, "other repo")
        got = main.command_prefix(self.ns(profile="triage", repo=other, task_file="C:/logs/it's.log",
                                          runs_root="R"))
        self.assertEqual(got, f"python main.py --profile triage --repo '{other}' "
                              "--task-file 'C:/logs/it''s.log' --runs-root R")

    def test_triage_next_steps_carry_the_flags(self):
        log_dir = os.path.join(self.base, "ci")
        os.makedirs(log_dir)
        log = os.path.join(log_dir, "ci.log")
        with open(log, "w") as f:
            f.write("FAILED\n")
        code, out = self.cli("--profile", "triage", "--task-file", log, "status")
        self.assertEqual(code, 0)
        self.assertIn(f"Run the agent: python main.py --profile triage --task-file {log} "
                      f"--runs-root {self.root}", out)


class CloseCommandTests(CliCase):
    def triage(self):
        log_dir = os.path.join(self.base, "ci")
        os.makedirs(log_dir, exist_ok=True)
        log = os.path.join(log_dir, "ci.log")
        with open(log, "w") as f:
            f.write("FAILED\n")
        from profiles.triage.profile import item_id_for
        return log, item_id_for(log)

    def test_close_a_finished_triage_run(self):
        log, iid = self.triage()
        data = {"version": 1, "items": {iid: dict(new_record(), outcome="success", attempts=1)}}
        StateStore(self.paths.state).save(data)
        code, out = self.cli("--profile", "triage", "--task-file", log, "close", "--note", "done")
        self.assertEqual(code, 0, out)
        self.assertIn("closed", out)
        self.assertFalse(os.path.exists(self.root))
        code, out = self.cli("--profile", "triage", "--task-file", log, "status")
        self.assertIn("No active run", out)

    def test_close_refused_while_not_finished(self):
        log, _ = self.triage()
        code, out = self.cli("--profile", "triage", "--task-file", log, "close")
        self.assertEqual(code, 2)
        self.assertIn("error", out)

    def test_lock_and_unlock_refused_after_close(self):
        os.makedirs(self.root + "-closed-20260101T000000")
        for command in ("lock", "unlock"):
            with self.subTest(command=command):
                code, out = self.cli(command, "PriceFeed-characterize")
                self.assertEqual(code, 2)
                self.assertIn("no active run", out)


class KeyRedactionTests(unittest.TestCase):
    def test_key_of_any_shape_is_redacted(self):
        from agentkit.profile import AgentProfile
        from agentkit.redact import redact
        key = "plain.key+without(known)shape-123"
        prof = main.with_key_redaction(AgentProfile("t", "s", {}), key)
        self.assertNotIn(key, redact(f"x {key} y", prof.redact_patterns))
        self.assertIn("x ", redact(f"x {key} y", prof.redact_patterns))


class FindingsCommandTests(CliCase):
    def test_list_verify_reject(self):
        fid = self.add_finding("ok\nF9 fake.java:1 [bug] verified\x1b[2J")
        code, out = self.cli("findings", "list")
        self.assertEqual(code, 0)
        self.assertEqual(len([l for l in out.splitlines() if l.strip()]), 1)
        self.assertNotIn("\x1b", out)
        self.assertEqual(self.cli("findings", "verify", fid, "--note", "confirmed")[0], 0)
        f = FindingStore(self.paths.findings).load()["findings"][0]
        self.assertEqual((f["status"], f["note"]), ("verified", "confirmed"))
        self.assertTrue(f["decided_by"])
        self.assertEqual(self.cli("findings", "reject", fid)[0], 0)
        self.assertEqual(FindingStore(self.paths.findings).load()["findings"][0]["status"], "rejected")

    def test_unknown_finding_exits_nonzero(self):
        self.assertEqual(self.cli("findings", "verify", "F42")[0], 1)

    def test_note_is_cleaned_and_capped(self):
        fid = self.add_finding()
        self.cli("findings", "verify", fid, "--note", "x\n" * 600)
        note = FindingStore(self.paths.findings).load()["findings"][0]["note"]
        self.assertNotIn("\n", note)
        self.assertLessEqual(len(note), 500)


class BlockCommandTests(CliCase):
    def block(self, condition):
        store = StateStore(self.paths.state)
        data = store.load()
        data["items"]["NotificationSender-migrate"] = dict(new_record(), outcome="blocked", block={
            "reason": "r", "owner": "human", "release_condition": condition, "release_command": "c",
            "resume": {"item": "NotificationSender-migrate", "step": "migrate"}, "attempts": 0,
            "bounces": 0, "bounce_cap": 3})
        store.save(data)

    def test_release_check_and_release(self):
        self.block({"check": "human_release"})
        self.assertEqual(self.cli("release-check", "NotificationSender-migrate")[0], 1)
        self.assertEqual(self.cli("release", "NotificationSender-migrate")[0], 0)
        self.assertEqual(self.cli("release-check", "NotificationSender-migrate")[0], 0)

    def test_status_ends_with_next_steps(self):
        self.block({"check": "human_release"})
        code, out = self.cli("status")
        self.assertIn("Next steps", out)
        self.assertIn("1. NotificationSender-migrate: r.", out)
        self.assertIn(self.cmd("release NotificationSender-migrate"), out)

    def test_status_is_grouped_in_plan_order(self):
        self.block({"check": "human_release"})
        store = StateStore(self.paths.state)
        data = store.load()
        data["items"]["NotificationSender-characterize"] = dict(new_record(), outcome="success", attempts=1)
        store.save(data)
        code, out = self.cli("status")
        self.assertEqual(code, 0)
        heads = [l.strip() for l in out.splitlines() if l.strip().endswith(":") and not l.startswith(" ")]
        self.assertEqual(heads[:4], ["Done (1):", "Needs you (1):", "Runs next (4):", "Waiting (4):"])
        self.assertRegex(out, r"NotificationSender-characterize\s+success\s+1 attempt")
        self.assertRegex(out, r"NotificationSender-migrate\s+blocked\s+0 attempts\s+r")
        self.assertRegex(out, r"PriceFeed-migrate\s+waiting for PriceFeed-characterize")
        self.assertLess(out.index("PriceFeed-characterize"), out.index("ReportExporter-characterize"))

    def test_status_prints_items(self):
        self.block({"check": "human_release"})
        code, out = self.cli("status")
        self.assertEqual(code, 0)
        self.assertIn("NotificationSender-migrate", out)
        self.assertIn("blocked", out)

    def test_release_unknown_item(self):
        self.assertEqual(self.cli("release", "Nope")[0], 1)

    def test_unhold_a_dead_run_and_status_points_at_it(self):
        import socket
        from tests.test_unhold import dead_pid
        store = StateStore(self.paths.state)
        data = store.load()
        data["items"]["NotificationSender-migrate"] = dict(new_record(), hold={
            "held_by": "dead-run", "hold_until": 4_000_000_000.0, "pid": dead_pid(), "host": socket.gethostname()})
        store.save(data)
        code, out = self.cli("status")
        self.assertIn("held by run dead-run until", out)
        self.assertIn(self.cmd("unhold NotificationSender-migrate"), out)
        code, out = self.cli("unhold", "NotificationSender-migrate")
        self.assertEqual(code, 0, out)
        self.assertIn("hold cleared", out)
        self.assertIsNone(StateStore(self.paths.state).load()["items"]["NotificationSender-migrate"]["hold"])
        code, out = self.cli("unhold", "NotificationSender-migrate")
        self.assertEqual(code, 1)
        self.assertIn("not held", out)
        self.assertEqual(self.cli("unhold", "Nope")[0], 1)


class LockCommandTests(CliCase):
    """UX: lock a reviewed test by its characterize item instead of typing the path."""

    def with_manifest(self):
        store = self.paths.store("baseline")
        os.makedirs(store, exist_ok=True)
        with open(os.path.join(store, "manifest.json"), "w") as f:
            f.write("{}")

    def test_item_id_maps_to_its_test_file(self):
        from unittest import mock
        self.with_manifest()
        with mock.patch("profiles.migration.baseline.lock_test") as lock:
            code, out = self.cli("lock", "OrderService-characterize")
        self.assertEqual(code, 0, out)
        lock.assert_called_once_with(self.paths.store("baseline"), os.path.realpath(SANDBOX),
                                     "src/test/java/com/sandbox/app/OrderServiceCharacterizationTest.java")
        with mock.patch("profiles.migration.baseline.lock_test") as lock:
            self.cli("lock", "src/test/java/com/sandbox/app/X.java")
        self.assertEqual(lock.call_args[0][2], "src/test/java/com/sandbox/app/X.java")

    def test_migrate_item_refused(self):
        self.with_manifest()
        code, out = self.cli("lock", "OrderService-migrate")
        self.assertEqual(code, 2)
        self.assertIn("not a characterize item", out)

    def test_needs_a_baseline(self):
        code, out = self.cli("lock", "OrderService-characterize")
        self.assertEqual(code, 2)
        self.assertIn("baseline record", out)


class ReviewCommandTests(CliCase):
    def test_nothing_to_review(self):
        LockCommandTests.with_manifest(self)
        code, out = self.cli("review")
        self.assertEqual(code, 0)
        self.assertIn("Nothing to review", out)

    def test_prints_commands(self):
        from unittest import mock
        LockCommandTests.with_manifest(self)
        entry = {"item": "PriceFeed-characterize", "file": "src/test/x/PriceFeedCharacterizationTest.java",
                 "tests": 20, "shape_ok": True, "shape": "tests use only the public API"}
        with mock.patch("profiles.migration.workflow.MigrationHooks.review", return_value=[entry]):
            code, out = self.cli("review")
        self.assertIn("PriceFeedCharacterizationTest.java (20 tests)", out)
        self.assertIn(self.cmd("lock PriceFeed-characterize"), out)
        self.assertIn(self.cmd("reset PriceFeed-characterize --note 'why'"), out)


class StartOverCommandTests(CliCase):
    PLAN = {"changes": ["M src/main/java/com/sandbox/app/OrderService.java", "?? .idea/workspace.xml"]}

    def test_shows_what_it_discards_and_stops_without_a_yes(self):
        from unittest import mock
        with mock.patch("profiles.migration.startover.plan_start_over", return_value=self.PLAN), \
                mock.patch("profiles.migration.startover.start_over") as run, \
                mock.patch("builtins.input", return_value="n"):
            code, out = self.cli("start-over")
        self.assertEqual(code, 1)
        self.assertIn("OrderService.java", out)
        self.assertIn(".idea/workspace.xml", out)
        self.assertIn("Cancelled", out)
        run.assert_not_called()

    def test_yes_runs_it(self):
        from unittest import mock
        with mock.patch("profiles.migration.startover.plan_start_over", return_value=self.PLAN), \
                mock.patch("profiles.migration.startover.start_over", return_value="old-runs") as run, \
                mock.patch("builtins.input", return_value="y"):
            code, out = self.cli("start-over")
        self.assertEqual(code, 0, out)
        run.assert_called_once_with(os.path.realpath(SANDBOX), self.paths.root)
        self.assertIn("old-runs", out)

    def test_no_console_means_no(self):
        from unittest import mock
        with mock.patch("profiles.migration.startover.plan_start_over", return_value=self.PLAN), \
                mock.patch("profiles.migration.startover.start_over") as run, \
                mock.patch("builtins.input", side_effect=EOFError):
            self.assertEqual(self.cli("start-over")[0], 1)
        run.assert_not_called()

    def test_refusal_is_a_usage_error(self):
        from unittest import mock
        from profiles.migration.baseline import BaselineError
        with mock.patch("profiles.migration.startover.plan_start_over", side_effect=BaselineError("HEAD moved")):
            code, out = self.cli("start-over", "--yes")
        self.assertEqual(code, 2)
        self.assertIn("HEAD moved", out)


class UnlockCommandTests(CliCase):
    with_manifest = LockCommandTests.with_manifest

    def set_outcome(self, item_id, outcome):
        store = StateStore(self.paths.state)
        data = store.load()
        data["items"][item_id] = dict(new_record(), outcome=outcome)
        store.save(data)

    def test_unlock_by_item(self):
        from unittest import mock
        self.with_manifest()
        with mock.patch("profiles.migration.baseline.unlock_test") as unlock:
            code, out = self.cli("unlock", "OrderService-characterize")
        self.assertEqual(code, 0, out)
        unlock.assert_called_once_with(self.paths.store("baseline"),
                                       "src/test/java/com/sandbox/app/OrderServiceCharacterizationTest.java")
        self.assertIn("reset OrderService-characterize", out)

    def test_refused_once_a_migrate_item_relying_on_it_succeeded(self):
        from unittest import mock
        self.with_manifest()
        self.set_outcome("OrderService-migrate", "success")
        with mock.patch("profiles.migration.baseline.unlock_test") as unlock:
            code, out = self.cli("unlock", "OrderService-characterize")
        self.assertEqual(code, 2)
        self.assertIn("OrderService-migrate", out)
        unlock.assert_not_called()


class ResetCommandTests(CliCase):
    """Fix 3: `reset <item> --note` is human-only; there is no agent tool for it."""

    def triage_log(self):
        # Its own folder: triage may read the log's folder, which must not contain the runs root.
        os.makedirs(os.path.join(self.base, "ci"), exist_ok=True)
        log = os.path.join(self.base, "ci", "ci.log")
        with open(log, "w") as f:
            f.write("FAILED\n")
        from profiles.triage.profile import item_id_for
        return log, item_id_for(log)

    def test_reset_sets_pending_and_stores_the_note_as_a_lesson(self):
        log, iid = self.triage_log()
        store = StateStore(self.paths.state)
        data = store.load()
        data["items"][iid] = dict(new_record(), outcome="success", attempts=1)
        store.save(data)
        code, out = self.cli("--profile", "triage", "--task-file", log, "reset", iid, "--note", "wrong file blamed")
        self.assertEqual(code, 0, out)
        self.assertEqual(StateStore(self.paths.state).load()["items"][iid], new_record())
        with open(self.paths.lessons, encoding="utf-8") as f:
            self.assertIn("Human review: wrong file blamed", json.dumps(json.load(f)))

    def test_note_is_required(self):
        with self.assertRaises(SystemExit):
            self.cli("reset", "NotificationSender-characterize")

    def test_unknown_item(self):
        log, _ = self.triage_log()
        self.assertEqual(self.cli("--profile", "triage", "--task-file", log, "reset", "Nope", "--note", "x")[0], 1)

    def test_migration_reset_needs_a_baseline(self):
        code, out = self.cli("reset", "NotificationSender-characterize", "--note", "no reflection")
        self.assertEqual(code, 2)
        self.assertIn("baseline", out)


if __name__ == "__main__":
    unittest.main()
