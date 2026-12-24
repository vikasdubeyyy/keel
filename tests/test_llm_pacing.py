"""Pacing for hosted free tiers: KEEL_LLM_MIN_INTERVAL seconds at least between two chat requests.

Real runs on Gemini's free tier hit HTTP 429 every few items. Gemini sends no rate-limit headers
we could pace from, so the operator sets a minimum gap instead. It is off by default, shared by
every LLM a backend's factory makes (one per item), and it counts retries as requests. A bad
value fails closed: doctor says FIX and connect refuses.
"""

import os
import shutil
import tempfile
import unittest

from agentkit import llm
from agentkit.llm_openai_compat import HTTPStatus, OpenAICompatLLM, Pacer, read_interval
from tests.test_llm_groq import URL, FakePost, completion


class Clock:
    """A fake clock: sleep() moves time forward, so waits add up like real ones."""

    def __init__(self):
        self.now, self.sleeps = 100.0, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def paced(replies, interval, clock):
    pacer = Pacer(interval, clock=clock, sleep=clock.sleep)
    post = FakePost(replies)
    return OpenAICompatLLM("m", URL, "test-key", post=post, sleep=clock.sleep, pacer=pacer), post, pacer


class PacerTests(unittest.TestCase):
    def test_first_call_does_not_wait_and_the_next_waits_for_the_rest_of_the_gap(self):
        clock = Clock()
        model, post, _ = paced([completion("a"), completion("b")], 4.0, clock)
        model("s", [{"role": "user", "content": "hi"}], [])
        self.assertEqual(clock.sleeps, [])
        clock.now += 1.5                               # the tool calls took 1.5 s
        model("s", [{"role": "user", "content": "hi"}], [])
        self.assertEqual(clock.sleeps, [2.5])
        self.assertEqual(len(post.calls), 2)

    def test_no_wait_when_the_gap_has_already_passed(self):
        clock = Clock()
        model, _, _ = paced([completion("a"), completion("b")], 4.0, clock)
        model("s", [{"role": "user", "content": "hi"}], [])
        clock.now += 4.0
        model("s", [{"role": "user", "content": "hi"}], [])
        self.assertEqual(clock.sleeps, [])

    def test_zero_means_off(self):
        clock = Clock()
        model, _, _ = paced([completion("a"), completion("b")], 0.0, clock)
        model("s", [{"role": "user", "content": "hi"}], [])
        model("s", [{"role": "user", "content": "hi"}], [])
        self.assertEqual(clock.sleeps, [])

    def test_a_retry_is_a_request_too(self):
        clock = Clock()
        model, post, _ = paced([HTTPStatus(429, {}, "1"), completion("ok")], 4.0, clock)
        model("s", [{"role": "user", "content": "hi"}], [])
        self.assertEqual(clock.sleeps, [1.0, 3.0])     # Retry-After 1 s, then the rest of the 4 s gap
        self.assertEqual(len(post.calls), 2)

    def test_a_failed_request_still_counts(self):
        clock = Clock()
        model, _, _ = paced([HTTPStatus(400, {}, None), completion("ok")], 4.0, clock)
        with self.assertRaises(Exception):
            model("s", [{"role": "user", "content": "hi"}], [])
        model("s", [{"role": "user", "content": "hi"}], [])
        self.assertEqual(clock.sleeps, [4.0])

    def test_shared_by_every_llm_the_factory_makes(self):
        clock = Clock()
        _, _, pacer = paced([], 4.0, clock)
        a = OpenAICompatLLM("m", URL, "k", post=FakePost([completion("a")]), sleep=clock.sleep, pacer=pacer)
        b = OpenAICompatLLM("m", URL, "k", post=FakePost([completion("b")]), sleep=clock.sleep, pacer=pacer)
        a("s", [{"role": "user", "content": "hi"}], [])
        b("s", [{"role": "user", "content": "hi"}], [])  # the next item's first call
        self.assertEqual(clock.sleeps, [4.0])

    def test_a_clock_that_goes_back_never_makes_a_wait_longer_than_the_interval(self):
        clock = Clock()
        model, _, _ = paced([completion("a"), completion("b")], 4.0, clock)
        model("s", [{"role": "user", "content": "hi"}], [])
        clock.now -= 1000
        model("s", [{"role": "user", "content": "hi"}], [])
        self.assertEqual(clock.sleeps, [4.0])


class SettingTests(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="keel-pace-")
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.dotenv = os.path.join(self.base, ".env")

    def test_read_interval(self):
        self.assertEqual(read_interval({}), 0.0)
        self.assertEqual(read_interval({"KEEL_LLM_MIN_INTERVAL": " 4.5 "}), 4.5)
        self.assertEqual(read_interval({"KEEL_LLM_MIN_INTERVAL": "60"}), 60.0)
        for bad in ("-1", "61", "nan", "inf", "abc", "1e9"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                read_interval({"KEEL_LLM_MIN_INTERVAL": bad})

    def test_connect_paces_and_refuses_a_bad_value(self):
        backend = llm.load_backend("gemini")
        env = {"GEMINI_API_KEY": "k", "KEEL_LLM_MIN_INTERVAL": "6"}
        factory, _ = backend.connect(env, self.dotenv, post=FakePost([]))
        self.assertEqual(factory("m").pacer.interval, 6.0)
        self.assertIs(factory("m").pacer, factory("m2").pacer)   # one pacer per run, not per item
        with self.assertRaises(llm.LLMConfigError) as e:
            backend.connect(dict(env, KEEL_LLM_MIN_INTERVAL="-3"), self.dotenv, post=FakePost([]))
        self.assertIn("KEEL_LLM_MIN_INTERVAL", str(e.exception))

    def test_doctor_line(self):
        backend = llm.load_backend("groq")
        for env, ok, text in (({}, True, "off"), ({"KEEL_LLM_MIN_INTERVAL": "4"}, True, "4"),
                              ({"KEEL_LLM_MIN_INTERVAL": "x"}, False, "KEEL_LLM_MIN_INTERVAL")):
            with self.subTest(env=env):
                checks = {n: (o, d) for n, o, d in backend.checks(dict(env, GROQ_API_KEY="k"), self.dotenv)}
                self.assertEqual(checks["pacing"][0], ok)
                self.assertIn(text, checks["pacing"][1])

    def test_setting_is_read_from_dotenv(self):
        import main
        with open(self.dotenv, "w") as f:
            f.write("KEEL_LLM_MIN_INTERVAL=4\n")
        self.assertEqual(main.load_settings(self.dotenv), {"KEEL_LLM_MIN_INTERVAL": "4"})


if __name__ == "__main__":
    unittest.main()
