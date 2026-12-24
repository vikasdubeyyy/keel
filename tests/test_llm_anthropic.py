"""Anthropic adapter (M7) against a fake client: no SDK, no network, no key."""

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace as NS

from agentkit.llm_anthropic import AnthropicLLM, LLMError, load_api_key, to_api_messages, to_api_tools
from agentkit.loop import LLMReply, ToolCall, run_task
from agentkit.profile import AgentProfile, Limits
from agentkit.redact import redact
from agentkit.testing import FakeLLM


def block(**kw):
    kw.setdefault("to_dict", lambda: {k: v for k, v in kw.items() if k != "to_dict"})
    return NS(**kw)


def response(content, stop="end_turn", inp=10, out=5, cache_read=0, cache_write=0):
    return NS(content=content, stop_reason=stop, stop_details=None,
              usage=NS(input_tokens=inp, output_tokens=out, cache_read_input_tokens=cache_read,
                       cache_creation_input_tokens=cache_write))


class FakeClient:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []
        self.messages = NS(create=self.create)

    def create(self, **kwargs):
        self.calls.append(kwargs)
        reply = self.responses.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


SCHEMAS = [{"name": "read_file", "description": "Read", "parameters": {
    "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}]


class TranslationTests(unittest.TestCase):
    def test_tools_use_input_schema(self):
        self.assertEqual(to_api_tools(SCHEMAS), [{"name": "read_file", "description": "Read",
                                                  "input_schema": SCHEMAS[0]["parameters"]}])

    def test_tool_results_grouped_in_one_user_message_in_order(self):
        msgs = [{"role": "user", "content": "task"},
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "a", "name": "read_file", "args": {"path": "x"}},
                    {"id": "b", "name": "read_file", "args": {"path": "y"}}]},
                {"role": "tool", "tool_call_id": "a", "name": "read_file", "content": "X", "is_error": False},
                {"role": "tool", "tool_call_id": "b", "name": "read_file", "content": "ERROR: no", "is_error": True}]
        api = to_api_messages(msgs)
        self.assertEqual([m["role"] for m in api], ["user", "assistant", "user"])
        self.assertEqual([b["type"] for b in api[1]["content"]], ["tool_use", "tool_use"])
        self.assertEqual(api[1]["content"][0]["input"], {"path": "x"})
        self.assertEqual(api[2]["content"], [
            {"type": "tool_result", "tool_use_id": "a", "content": "X", "is_error": False},
            {"type": "tool_result", "tool_use_id": "b", "content": "ERROR: no", "is_error": True}])

    def test_raw_assistant_content_replayed_unchanged(self):
        raw = [{"type": "thinking", "thinking": "", "signature": "sig"},
               {"type": "tool_use", "id": "a", "name": "read_file", "input": {"path": "x"}}]
        msgs = [{"role": "user", "content": "t"},
                {"role": "assistant", "content": "", "raw": raw,
                 "tool_calls": [{"id": "a", "name": "read_file", "args": {"path": "x"}}]},
                {"role": "tool", "tool_call_id": "a", "name": "read_file", "content": "X", "is_error": False}]
        self.assertEqual(to_api_messages(msgs)[1]["content"], raw)

    def test_unpaired_tool_calls_refused(self):
        msgs = [{"role": "user", "content": "t"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "a", "name": "r", "args": {}}]},
                {"role": "user", "content": "next"}]
        with self.assertRaises(LLMError):
            to_api_messages(msgs)
        msgs = [{"role": "user", "content": "t"},
                {"role": "tool", "tool_call_id": "z", "name": "r", "content": "", "is_error": False}]
        with self.assertRaises(LLMError):
            to_api_messages(msgs)

    def test_results_out_of_order_or_for_another_call_refused(self):
        calls = [{"id": "a", "name": "r", "args": {}}, {"id": "b", "name": "r", "args": {}}]
        for ids in (["b", "a"], ["a", "x"]):
            msgs = [{"role": "user", "content": "t"}, {"role": "assistant", "content": "", "tool_calls": calls}]
            msgs += [{"role": "tool", "tool_call_id": i, "name": "r", "content": "", "is_error": False} for i in ids]
            with self.subTest(ids=ids), self.assertRaises(LLMError):
                to_api_messages(msgs)

    def test_unknown_role_refused(self):
        with self.assertRaises(LLMError):
            to_api_messages([{"role": "system", "content": "x"}])


class AdapterTests(unittest.TestCase):
    def test_request_and_reply(self):
        client = FakeClient([response([
            block(type="thinking", thinking="", signature="s"),
            block(type="text", text="Reading."),
            block(type="tool_use", id="t1", name="read_file", input={"path": "a"})],
            stop="tool_use", inp=100, out=20, cache_read=50, cache_write=7)])
        llm = AnthropicLLM(client, "model-from-env", max_tokens=1234)
        reply = llm("SYSTEM", [{"role": "user", "content": "go"}], SCHEMAS)
        call = client.calls[0]
        self.assertEqual(call["model"], "model-from-env")
        self.assertEqual(call["max_tokens"], 1234)
        self.assertEqual(call["system"], "SYSTEM")
        self.assertEqual(call["tools"][0]["input_schema"], SCHEMAS[0]["parameters"])
        self.assertNotIn("fallbacks", call)
        self.assertEqual(reply.text, "Reading.")
        self.assertEqual([(c.id, c.name, c.args) for c in reply.tool_calls], [("t1", "read_file", {"path": "a"})])
        self.assertEqual((reply.input_tokens, reply.output_tokens), (157, 20))
        self.assertEqual(reply.raw[0], {"type": "thinking", "thinking": "", "signature": "s"})

    def test_refusal_and_truncation_raise(self):
        for stop in ("refusal", "max_tokens", "pause_turn", "something_new"):
            with self.subTest(stop=stop):
                client = FakeClient([response([block(type="text", text="x")], stop=stop)])
                with self.assertRaises(LLMError):
                    AnthropicLLM(client, "m")("s", [{"role": "user", "content": "go"}], SCHEMAS)

    def test_model_required(self):
        for bad in ("", None, "  "):
            with self.assertRaises(LLMError):
                AnthropicLLM(FakeClient([]), bad)

    def test_tool_input_not_an_object_becomes_bad_arguments_downstream(self):
        client = FakeClient([response([block(type="tool_use", id="t", name="read_file", input="oops")],
                                      stop="tool_use")])
        reply = AnthropicLLM(client, "m")("s", [{"role": "user", "content": "go"}], SCHEMAS)
        self.assertEqual(reply.tool_calls[0].args, "oops")  # validate_args rejects it, with a tool result

    def test_full_loop_keeps_every_tool_use_paired(self):
        client = FakeClient([
            response([block(type="tool_use", id="t1", name="nope", input={}),
                      block(type="tool_use", id="t2", name="nope", input={})], stop="tool_use"),
            response([block(type="text", text="done")]),
        ])
        prof = AgentProfile("t", "sys", {})
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        res = run_task(AnthropicLLM(client, "m"), prof, "task", os.path.join(d, "log.jsonl"))
        self.assertEqual(res.status, "done")
        second = client.calls[1]["messages"]
        self.assertEqual([b["tool_use_id"] for b in second[2]["content"]], ["t1", "t2"])
        self.assertTrue(all(b["is_error"] for b in second[2]["content"]))


try:
    import anthropic
except ImportError:  # the SDK is optional; these tests need its real exception classes
    anthropic = None


@unittest.skipUnless(anthropic, "anthropic SDK not installed")
class ProviderUnavailableTests(unittest.TestCase):
    """SDK connection and status errors (after the SDK's own retries) are the provider's fault."""

    def raised(self, err):
        with self.assertRaises(Exception) as cm:
            AnthropicLLM(FakeClient([err]), "m")("s", [{"role": "user", "content": "hi"}], SCHEMAS)
        return cm.exception

    def test_sdk_failures_are_unavailable_with_a_plain_reason(self):
        from agentkit.loop import LLMUnavailable
        req = NS(method="POST", url="https://api.anthropic.com/v1/messages")

        def resp(code):
            return NS(request=req, status_code=code, headers={})
        cases = {
            "rate limit": (anthropic.RateLimitError("secret body text", response=resp(429),
                                                    body=None), "429"),
            "auth": (anthropic.AuthenticationError("secret body text", response=resp(401),
                                                   body=None), "401"),
            "overloaded": (anthropic.InternalServerError("secret body text",
                                                         response=resp(529), body=None), "529"),
            "network": (anthropic.APIConnectionError(request=req), "network"),
            "timeout": (anthropic.APITimeoutError(request=req), "network"),
        }
        for name, (err, expected) in cases.items():
            with self.subTest(name):
                got = self.raised(err)
                self.assertIsInstance(got, LLMUnavailable)
                self.assertIsInstance(got, LLMError)
                self.assertIn(expected, str(got))
                self.assertNotIn("secret body text", str(got))  # SDK text is not ours: not shown

    def test_other_failures_are_not_unavailable(self):
        from agentkit.loop import LLMUnavailable
        self.assertNotIsInstance(self.raised(response([], stop="max_tokens")), LLMUnavailable)
        self.assertIsInstance(self.raised(ValueError("x")), ValueError)  # unknown: passed on unchanged


class KeyTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.dotenv = os.path.join(self.d, ".env")

    def test_env_wins(self):
        with open(self.dotenv, "w") as f:
            f.write("ANTHROPIC_API_KEY=from-file\n")
        self.assertEqual(load_api_key({"ANTHROPIC_API_KEY": "from-env"}, self.dotenv), "from-env")

    def test_dotenv_reads_only_that_key(self):
        with open(self.dotenv, "w") as f:
            f.write("# comment\nOTHER=1\nexport ANTHROPIC_API_KEY = \"sk-ant-file\"\n")
        self.assertEqual(load_api_key({}, self.dotenv), "sk-ant-file")

    def test_missing_key(self):
        self.assertIsNone(load_api_key({}, self.dotenv))
        with open(self.dotenv, "w") as f:
            f.write("ANTHROPIC_API_KEY=\n")
        self.assertIsNone(load_api_key({}, self.dotenv))

    def test_key_not_in_repr_and_redactable(self):
        llm = AnthropicLLM(FakeClient([]), "m")
        self.assertNotIn("sk-ant", repr(llm))
        key = "sk-ant-api03-" + "Z" * 40
        self.assertNotIn(key, redact(f"oops {key} leaked"))


class BudgetTests(unittest.TestCase):
    def test_token_budget_stops_the_run_before_the_next_call(self):
        script = [LLMReply("", [ToolCall(f"c{i}", "nope", {})], input_tokens=60, output_tokens=10)
                  for i in range(5)]
        llm = FakeLLM(script)
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        prof = AgentProfile("t", "s", {}, limits=Limits(token_budget=100))
        res = run_task(llm, prof, "task", os.path.join(d, "log.jsonl"))
        self.assertEqual(res.status, "stopped_budget")
        self.assertEqual(len(llm.calls), 2)
        self.assertEqual(res.tokens_used, 140)
        self.assertEqual(res.messages[-1]["role"], "tool")  # the last reply's calls still got results

    def test_bad_token_counts_count_as_budget_exhausted(self):
        llm = FakeLLM([LLMReply("", [ToolCall("c", "nope", {})], input_tokens=-5), LLMReply("x")])
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        res = run_task(llm, AgentProfile("t", "s", {}), "task", os.path.join(d, "log.jsonl"))
        self.assertEqual(res.status, "stopped_budget")


if __name__ == "__main__":
    unittest.main()
