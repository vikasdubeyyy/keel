"""A run that dies without cleaning up (its terminal closed) leaves its hold for up to two hours.

Real run on labs/airport: a run started an attempt and was killed before its first model reply.
The next run said only "held", next steps showed an older message, and no command could clear
the hold. Now a hold records its process and machine; `unhold` (human-only CLI) clears it only
when code can see that process is gone on this machine. Anything it cannot check is refused.
"""

import os
import socket
import subprocess
import sys
import unittest

from agentkit.process import pid_alive
from agentkit.runner import next_steps, unhold
from agentkit.state import StateError, StateStore, new_record
from tests.test_runner import DONE, ITEM_A, RunnerCase, write

HOST = socket.gethostname()


def dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


class HoldRecordTests(RunnerCase):
    def test_a_hold_records_its_process_and_machine(self):
        seen = []

        def look(msgs):
            seen.append(StateStore(self.paths.state).load()["items"]["a"]["hold"])
            return write("src/a.txt", "good\n")
        self.scripts = [[look, DONE]]
        self.plan(self.profile([ITEM_A]))
        self.assertEqual((seen[0]["pid"], seen[0]["host"]), (os.getpid(), HOST))
        self.assertIsNone(self.state()["a"]["hold"])  # cleared on a normal end

    def test_state_accepts_old_and_new_holds_and_refuses_bad_ones(self):
        store = StateStore(self.paths.state)
        for hold in ({"held_by": "r", "hold_until": 5.0},
                     {"held_by": "r", "hold_until": 5.0, "pid": 12, "host": "h"}):
            with self.subTest(hold=hold):
                store.save({"version": 1, "items": {"a": dict(new_record(), hold=hold)}})
                self.assertEqual(store.load()["items"]["a"]["hold"], hold)
        for hold in ({"held_by": "r", "hold_until": 5.0, "pid": "12", "host": "h"},
                     {"held_by": "r", "hold_until": 5.0, "pid": 12, "host": 5},
                     {"held_by": "r", "hold_until": 5.0, "pid": True, "host": "h"},
                     {"held_by": "r", "hold_until": 5.0, "pid": 12},
                     {"held_by": "r", "hold_until": 5.0, "pid": 12, "host": "h", "x": 1}):
            with self.subTest(hold=hold):
                with open(self.paths.state, "w", encoding="utf-8") as f:
                    import json
                    json.dump({"version": 1, "items": {"a": dict(new_record(), hold=hold)}}, f)
                with self.assertRaises(StateError):
                    store.load()


class UnholdTests(RunnerCase):
    def hold(self, **hold):
        store = StateStore(self.paths.state)
        data = store.load()
        data["items"]["a"] = dict(new_record(), attempts=2,
                                  hold=dict({"held_by": "dead-run", "hold_until": 9_000.0}, **hold))
        store.save(data)

    def unhold(self, alive=lambda pid: False, host=HOST):
        return unhold(self.paths, "a", clock=lambda: 1_000.0, alive=alive, host=lambda: host)

    def test_a_dead_runs_hold_is_cleared_and_the_item_runs_again(self):
        self.hold(pid=4242, host=HOST)
        asked = []
        unhold(self.paths, "a", clock=lambda: 1_000.0, alive=lambda pid: asked.append(pid) or False,
               host=lambda: HOST)
        self.assertEqual(asked, [4242])
        rec = self.state()["a"]
        self.assertIsNone(rec["hold"])
        self.assertEqual(rec["attempts"], 2)  # the killed attempt stays counted
        self.assertEqual(self.plan(self.profile([ITEM_A]), clock=lambda: 1_000.0).outcomes["a"], "blocked")

    def test_a_live_process_is_refused_and_nothing_changes(self):
        self.hold(pid=4242, host=HOST)
        with self.assertRaises(ValueError) as e:
            self.unhold(alive=lambda pid: True)
        self.assertIn("still running", str(e.exception))
        self.assertEqual(self.state()["a"]["hold"]["held_by"], "dead-run")

    def test_another_machine_is_refused(self):
        self.hold(pid=4242, host="other-box")
        with self.assertRaises(ValueError) as e:
            self.unhold(alive=lambda pid: self.fail("must not check a pid from another machine"))
        self.assertIn("other-box", str(e.exception))
        self.assertIsNotNone(self.state()["a"]["hold"])

    def test_an_old_hold_without_a_process_is_refused_with_its_end_time(self):
        self.hold()
        with self.assertRaises(ValueError) as e:
            self.unhold()
        self.assertIn("wait until", str(e.exception))
        self.assertIsNotNone(self.state()["a"]["hold"])

    def test_nothing_to_clear(self):
        self.hold(pid=4242, host=HOST, hold_until=500.0)  # already expired
        with self.assertRaises(ValueError) as e:
            self.unhold()
        self.assertIn("not held", str(e.exception))
        with self.assertRaises(KeyError):
            unhold(self.paths, "zzz", clock=lambda: 1_000.0, alive=lambda pid: False, host=lambda: HOST)

    def test_next_steps_say_who_holds_it_and_how_to_clear_it(self):
        self.hold(pid=4242, host=HOST)
        steps = next_steps(self.profile([ITEM_A]), self.paths, clock=lambda: 1_000.0)
        self.assertIn("a: held by run dead-run until", steps[0])
        self.assertIn("python main.py unhold a", steps[0])
        self.assertEqual(len([s for s in steps if s.startswith("a:")]), 1)
        self.assertEqual(steps[-1], "Then run again: python main.py")
        later = next_steps(self.profile([ITEM_A]), self.paths, clock=lambda: 10_000.0)
        self.assertNotIn("held by", " ".join(later))


class PidAliveTests(RunnerCase):
    def test_this_process_is_alive_and_a_finished_one_is_not(self):
        self.assertTrue(pid_alive(os.getpid()))
        self.assertFalse(pid_alive(dead_pid()))

    def test_a_finished_process_whose_handle_is_still_open_is_not_alive(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()  # exited; proc still holds its handle, so Windows still knows the pid
        self.assertFalse(pid_alive(proc.pid))

    @unittest.skipUnless(sys.platform == "win32", "Windows access rights")
    def test_a_process_we_may_not_open_exists(self):
        self.assertTrue(pid_alive(4))  # the System process refuses query access

    def test_an_error_while_checking_counts_as_alive(self):
        from unittest import mock
        with mock.patch("agentkit.process._windows_alive", side_effect=OSError("x")), \
                mock.patch("agentkit.process._posix_alive", side_effect=OSError("x")):
            self.assertTrue(pid_alive(dead_pid()))

    def test_anything_odd_counts_as_alive(self):
        for pid in (0, -1, "12", None, True, 2 ** 40):
            with self.subTest(pid=pid):
                self.assertTrue(pid_alive(pid))
