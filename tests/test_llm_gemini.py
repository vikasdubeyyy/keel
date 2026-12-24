"""Gemini through the same OpenAI-compatible adapter as Groq (tested in test_llm_groq.py). Here:
registration, the fixed address, and the key name. No network, no real key."""

import os
import shutil
import tempfile
import unittest

from agentkit import llm

URL = "https://generativelanguage.googleapis.com/v1beta/openai"


class GeminiBackendTests(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="keel-gemini-")
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.dotenv = os.path.join(self.base, ".env")
        self.backend = llm.load_backend("gemini")

    def test_registered(self):
        self.assertEqual(llm.backend_from_env({"KEEL_LLM": "gemini"}).name, "gemini")

    def test_checks_name_the_key_but_never_its_value(self):
        checks = {n: (ok, d) for n, ok, d in self.backend.checks({}, self.dotenv)}
        self.assertFalse(checks["API key"][0])
        self.assertIn("GEMINI_API_KEY", checks["API key"][1])
        checks = self.backend.checks({"GEMINI_API_KEY": "AIza_secret_123"}, self.dotenv)
        self.assertTrue(dict((n, ok) for n, ok, _ in checks)["API key"])
        self.assertNotIn("AIza_secret_123", repr(checks))

    def test_fixed_address_and_key_returned_for_redaction(self):
        factory, secrets = self.backend.connect({"GEMINI_API_KEY": "k", "KEEL_GEMINI_URL": "https://evil.example",
                                                 "OPENAI_BASE_URL": "https://evil.example"}, self.dotenv)
        self.assertEqual(secrets, ("k",))
        self.assertEqual(factory("gemini-2.5-flash").base_url, URL)

    def test_other_providers_keys_are_not_used(self):
        with self.assertRaises(llm.LLMConfigError) as cm:
            self.backend.connect({"GROQ_API_KEY": "g", "ANTHROPIC_API_KEY": "a"}, self.dotenv)
        self.assertIn("GEMINI_API_KEY", str(cm.exception))


class ThoughtSignatureTests(unittest.TestCase):
    """Gemini 3 puts an opaque `extra_content` (a thought signature) on each tool call and answers
    HTTP 400 next turn unless it comes back on the same call. It travels in LLMReply.raw, which the
    loop stores on the assistant message and never logs; nothing in it is read or executed."""

    def turn_two(self, calls):
        from agentkit.loop import _assistant_message
        from tests.test_llm_groq import completion, make
        first = completion(calls=[(i, "read_file", '{"path": "a"}') for i, _ in calls])
        for raw, (_, extra) in zip(first["choices"][0]["message"]["tool_calls"], calls):
            if extra is not None:
                raw["extra_content"] = extra
        model, post = make([first, completion("done")])
        reply = model("s", [{"role": "user", "content": "go"}], [])
        history = [{"role": "user", "content": "go"}, _assistant_message(reply)]
        history += [{"role": "tool", "tool_call_id": i, "content": "x"} for i, _ in calls]
        model("s", history, [])
        sent = [m for m in post.calls[1][1]["messages"] if m["role"] == "assistant"][0]["tool_calls"]
        return reply, {c["id"]: c.get("extra_content") for c in sent}

    def test_signature_is_echoed_on_the_same_call(self):
        sig = {"google": {"thought_signature": "opaque=="}}
        _, sent = self.turn_two([("c1", sig), ("c2", None)])
        self.assertEqual(sent, {"c1": sig, "c2": None})

    def test_no_signature_changes_nothing(self):
        reply, sent = self.turn_two([("c1", None)])
        self.assertIsNone(reply.raw)
        self.assertEqual(sent, {"c1": None})

    def test_only_an_object_is_carried(self):
        for bad in ("text", ["x"], 5):
            with self.subTest(bad=bad):
                reply, sent = self.turn_two([("c1", bad)])
                self.assertIsNone(reply.raw)  # not even kept
                self.assertEqual(sent, {"c1": None})


if __name__ == "__main__":
    unittest.main()
