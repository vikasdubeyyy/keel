"""LLM vendor seam: KEEL_LLM picks a backend from a fixed list; each backend owns its setup checks
and its secrets; every adapter passes the same contract. No network, no SDK call, no real key."""

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace as NS

from agentkit import llm
from agentkit.loop import LLMReply, ToolCall, run_task
from agentkit.profile import AgentProfile, Limits
from tests.test_llm_anthropic import FakeClient, block, response


class BackendChoiceTests(unittest.TestCase):
    def test_default_is_anthropic(self):
        self.assertEqual(llm.backend_from_env({}).name, "anthropic")
        self.assertEqual(llm.backend_from_env({"KEEL_LLM": "  "}).name, "anthropic")

    def test_named_backend(self):
        self.assertEqual(llm.backend_from_env({"KEEL_LLM": " anthropic "}).name, "anthropic")

    def test_unknown_names_fail_closed(self):
        # only names in the fixed list; never a module path or anything imported from the setting
        for name in ("openai", "Anthropic", "agentkit.llm_anthropic", "os", "../x", "anthropic;x"):
            with self.subTest(name=name):
                with self.assertRaises(llm.LLMConfigError) as cm:
                    llm.backend_from_env({"KEEL_LLM": name})
                self.assertIn("anthropic", str(cm.exception))  # says what is allowed

    def test_every_registered_backend_loads_and_names_itself(self):
        for name in llm.BACKENDS:
            with self.subTest(name=name):
                self.assertEqual(llm.load_backend(name).name, name)


class AnthropicBackendTests(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="keel-llm-")
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.dotenv = os.path.join(self.base, ".env")
        self.backend = llm.load_backend("anthropic")

    def test_checks_name_what_is_missing_without_values(self):
        checks = dict((n, (ok, d)) for n, ok, d in self.backend.checks({}, self.dotenv))
        self.assertFalse(checks["API key"][0])
        self.assertIn("ANTHROPIC_API_KEY", checks["API key"][1])
        secret = "sk-ant-secret-value-123"
        checks = self.backend.checks({"ANTHROPIC_API_KEY": secret}, self.dotenv)
        self.assertTrue(dict((n, ok) for n, ok, _ in checks)["API key"])
        self.assertNotIn(secret, repr(checks))

    def test_factory_returns_the_secrets_to_redact(self):
        made = []
        factory, secrets = self.backend.connect({"ANTHROPIC_API_KEY": "sk-k"}, self.dotenv,
                                                make_client=lambda key: made.append(key) or FakeClient([]))
        self.assertEqual(secrets, ("sk-k",))
        self.assertEqual(made, ["sk-k"])
        self.assertEqual(factory("some-model").model, "some-model")

    def test_no_key_refuses_to_connect(self):
        with self.assertRaises(llm.LLMConfigError):
            self.backend.connect({}, self.dotenv, make_client=lambda key: FakeClient([]))


class AdapterContract:
    """Every adapter must pass these. Subclass with make(replies) -> (llm, sent_requests)."""

    def make(self, replies):
        raise NotImplementedError

    def text_reply(self, text, inp=10, out=5):
        raise NotImplementedError

    def tool_reply(self, call_id, name, args):
        raise NotImplementedError

    def reply_without_usage(self):
        raise NotImplementedError

    def test_text_reply(self):
        model, _ = self.make([self.text_reply("all done", inp=10, out=5)])
        r = model("sys", [{"role": "user", "content": "hi"}], [])
        self.assertIsInstance(r, LLMReply)
        self.assertEqual((r.text, r.tool_calls), ("all done", []))
        self.assertEqual(r.input_tokens + r.output_tokens, 15)

    def test_tool_call_is_translated(self):
        model, _ = self.make([self.tool_reply("c1", "read_file", {"path": "a.txt"})])
        r = model("sys", [{"role": "user", "content": "hi"}], [])
        self.assertEqual(r.tool_calls, [ToolCall("c1", "read_file", {"path": "a.txt"})])

    def test_full_round_trip_through_the_loop(self):
        base = tempfile.mkdtemp(prefix="keel-contract-")
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        model, sent = self.make([self.tool_reply("c1", "nope", {}), self.text_reply("done")])
        prof = AgentProfile("t", "sys", {}, limits=Limits(max_iterations=3, max_tool_calls=3))
        run = run_task(model, prof, "task", os.path.join(base, "log.jsonl"))
        self.assertEqual(run.status, "done")
        self.assertEqual(len(sent), 2)  # the unknown tool got its one error result and was sent back

    def test_unreadable_usage_fails_closed(self):
        # The loop stops on an unreadable token count; an adapter must not turn "unknown" into 0.
        base = tempfile.mkdtemp(prefix="keel-contract-")
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        model, _ = self.make([self.reply_without_usage(), self.text_reply("never asked")])
        prof = AgentProfile("t", "sys", {}, limits=Limits(max_iterations=3, max_tool_calls=3))
        run = run_task(model, prof, "task", os.path.join(base, "log.jsonl"))
        self.assertEqual(run.status, "stopped_budget")


class AnthropicContractTests(AdapterContract, unittest.TestCase):
    def make(self, replies):
        from agentkit.llm_anthropic import AnthropicLLM
        client = FakeClient(replies)
        return AnthropicLLM(client, "m"), client.calls

    def text_reply(self, text, inp=10, out=5):
        return response([block(type="text", text=text)], inp=inp, out=out)

    def tool_reply(self, call_id, name, args):
        return response([block(type="tool_use", id=call_id, name=name, input=args)], stop="tool_use")

    def reply_without_usage(self):
        r = self.tool_reply("c1", "nope", {})
        return NS(content=r.content, stop_reason=r.stop_reason, stop_details=None, usage=None)


class OneKeyNameTests(unittest.TestCase):
    """KEEL_API_KEY works for every hosted backend; the provider's own name wins when both are set."""

    HOSTED = {"anthropic": "ANTHROPIC_API_KEY", "gemini": "GEMINI_API_KEY", "groq": "GROQ_API_KEY"}

    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="keel-key-")
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.dotenv = os.path.join(self.base, ".env")

    def secrets(self, name, env):
        extra = {"make_client": lambda key: object()} if name == "anthropic" else {}
        return llm.load_backend(name).connect(env, self.dotenv, **extra)[1]

    def write_env(self, text):
        with open(self.dotenv, "w", encoding="utf-8") as f:
            f.write(text)

    def test_generic_name_from_the_environment(self):
        for name in self.HOSTED:
            with self.subTest(name):
                self.assertEqual(self.secrets(name, {"KEEL_API_KEY": "generic-key"}), ("generic-key",))

    def test_generic_name_from_dotenv(self):
        self.write_env("OTHER=1\nexport KEEL_API_KEY='file-key'\n")
        for name in self.HOSTED:
            with self.subTest(name):
                self.assertEqual(self.secrets(name, {}), ("file-key",))

    def test_provider_name_wins(self):
        self.write_env("KEEL_API_KEY=generic-file\n")
        for name, var in self.HOSTED.items():
            with self.subTest(name):
                self.assertEqual(self.secrets(name, {var: "own-key", "KEEL_API_KEY": "generic-key"}), ("own-key",))

    def test_missing_key_names_both(self):
        for name, var in self.HOSTED.items():
            with self.subTest(name):
                detail = {n: d for n, _, d in llm.load_backend(name).checks({}, self.dotenv)}["API key"]
                self.assertIn(var, detail)
                self.assertIn("KEEL_API_KEY", detail)
                with self.assertRaises(llm.LLMConfigError) as cm:
                    self.secrets(name, {})
                self.assertIn("KEEL_API_KEY", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
