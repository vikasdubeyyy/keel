import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from agentkit import state as st
from agentkit.lessons import MAX_CHARS, MAX_PER_ITEM, LessonStore, lesson_from_outcome
from agentkit.verify import Outcome


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="keel-state-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = os.path.join(self.dir, "state.json")


class StateStoreTests(TempDirCase):
    def test_missing_file_is_an_empty_state(self):
        self.assertEqual(st.StateStore(self.path).load(), {"version": st.VERSION, "items": {}})

    def test_round_trip(self):
        store = st.StateStore(self.path)
        data = store.load()
        data["items"]["a"] = dict(st.new_record(), outcome="success", attempts=1)
        store.save(data)
        self.assertEqual(store.load()["items"]["a"]["outcome"], "success")

    def test_corrupted_file_stops_and_is_not_reset(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("{not json")
        with self.assertRaises(st.StateError):
            st.StateStore(self.path).load()
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "{not json")

    def test_unknown_version_or_bad_records_stop(self):
        bad = [
            {"version": 99, "items": {}},
            {"version": st.VERSION, "items": []},
            {"version": st.VERSION, "items": {"a": dict(st.new_record(), outcome="done")}},
            {"version": st.VERSION, "items": {"a": dict(st.new_record(), attempts=-1)}},
            {"version": st.VERSION, "items": {"a": dict(st.new_record(), attempts=True)}},
            {"version": st.VERSION, "items": {"a": dict(st.new_record(), hold="me")}},
            {"version": st.VERSION, "items": {"a": dict(st.new_record(), released="yes")}},
            {"version": st.VERSION, "items": {"a": {"outcome": "pending"}}},
            [],
        ]
        for data in bad:
            with self.subTest(data=data):
                with open(self.path, "w", encoding="utf-8") as f:
                    json.dump(data, f)
                with self.assertRaises(st.StateError):
                    st.StateStore(self.path).load()

    def test_save_validates_before_writing(self):
        store = st.StateStore(self.path)
        store.save({"version": st.VERSION, "items": {}})
        with self.assertRaises(st.StateError):
            store.save({"version": st.VERSION, "items": {"a": dict(st.new_record(), outcome="success!")}})
        self.assertEqual(store.load()["items"], {})

    def test_crash_during_write_leaves_old_file(self):
        store = st.StateStore(self.path)
        store.save({"version": st.VERSION, "items": {}})
        data = {"version": st.VERSION, "items": {"a": st.new_record()}}
        with mock.patch("agentkit.state.os.replace", side_effect=OSError("disk gone")):
            with self.assertRaises(OSError):
                store.save(data)
        self.assertEqual(store.load()["items"], {})
        self.assertEqual([n for n in os.listdir(self.dir) if n != "state.json"], [])


class LessonTests(TempDirCase):
    def test_lesson_uses_outcome_reason_not_model_text(self):
        out = Outcome("failed", "check coverage failed: 3 uncovered lines, baseline 2", "done", "coverage")
        text = lesson_from_outcome("A-migrate", 1, out)
        self.assertIn("A-migrate attempt 1", text)
        self.assertIn("coverage", text)

    def test_store_caps_count_and_length_and_cleans(self):
        store = LessonStore(os.path.join(self.dir, "lessons.json"))
        for i in range(MAX_PER_ITEM + 3):
            store.add("a", f"lesson {i}")
        store.add("a", "x" * 1000 + "\n\x1b[31mfake line‮")
        lines = store.for_item("a").split("\n")
        self.assertEqual(len(lines), MAX_PER_ITEM)
        self.assertTrue(all(len(line) <= MAX_CHARS + 2 for line in lines))
        self.assertNotIn("\x1b", store.for_item("a"))
        self.assertNotIn("‮", store.for_item("a"))
        self.assertIn("lesson 7", store.for_item("a"))  # newest kept
        self.assertEqual(store.for_item("other"), "")

    def test_store_redacts(self):
        store = LessonStore(os.path.join(self.dir, "lessons.json"))
        store.add("a", "token ghp_" + "a" * 36)
        self.assertNotIn("ghp_" + "a" * 36, store.for_item("a"))

    def test_corrupted_lessons_file_stops(self):
        path = os.path.join(self.dir, "lessons.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "items": {"a": [1, 2]}}, f)
        with self.assertRaises(st.StateError):
            LessonStore(path).for_item("a")


if __name__ == "__main__":
    unittest.main()
