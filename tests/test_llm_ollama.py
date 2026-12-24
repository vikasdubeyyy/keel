"""Ollama adapter against a fake transport: no server, no network. A local model's chat endpoint
receives repo content, so the adapter only ever talks to a loopback address."""

import json
import os
import shutil
import tempfile
import unittest

from agentkit import llm
from agentkit.llm_ollama import (LLMError, OllamaLLM, check_local_url, to_ollama_messages,
                                 to_ollama_tools)
from agentkit.loop import ToolCall
from tests.test_llm_backends import AdapterContract

SCHEMAS = [{"name": "read_file", "description": "Read", "parameters": {
    "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}]


def chat(content="", calls=(), reason="stop", prompt=10, evals=5, **extra):
    msg = {"role": "assistant", "content": content}
    if calls:
        msg["tool_calls"] = [{"function": {"name": n, "arguments": a}} for n, a in calls]
    out = {"message": msg, "done": True, "done_reason": reason, **extra}
    if prompt is not None:
        out["prompt_eval_count"] = prompt
    if evals is not None:
        out["eval_count"] = evals
    return out


class FakePost:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, url, payload, timeout):
        self.calls.append((url, json.loads(json.dumps(payload)), timeout))
        return self.replies.pop(0)


class OllamaContractTests(AdapterContract, unittest.TestCase):
    def make(self, replies):
        post = FakePost(replies)
        return OllamaLLM("m", "http://127.0.0.1:11434", post=post), post.calls

    def text_reply(self, text, inp=10, out=5):
        return chat(text, prompt=inp, evals=out)

    def tool_reply(self, call_id, name, args):
        return chat(calls=[(name, args)])  # Ollama sends no call ids; the adapter makes them

    def reply_without_usage(self):
        return chat(calls=[("nope", {})], prompt=None, evals=None)

    def test_tool_call_is_translated(self):  # ids are generated, so compare the rest
        model, _ = self.make([self.tool_reply("ignored", "read_file", {"path": "a.txt"})])
        [call] = model("sys", [{"role": "user", "content": "hi"}], []).tool_calls
        self.assertEqual((call.name, call.args), ("read_file", {"path": "a.txt"}))
        self.assertTrue(call.id)


class LocalUrlTests(unittest.TestCase):
    def test_loopback_only(self):
        for url in ("http://127.0.0.1:11434", "http://localhost:11434/", "http://[::1]:11434", "https://localhost"):
            with self.subTest(url=url):
                self.assertTrue(check_local_url(url).startswith(("http://", "https://")))
        for url in ("http://10.0.0.5:11434", "http://example.com", "http://127.0.0.1.evil.example:11434",
                    "http://user@127.0.0.1:11434", "ftp://127.0.0.1", "127.0.0.1:11434", "http://localhost/api",
                    "http://0.0.0.0:11434", ""):
            with self.subTest(url=url):
                with self.assertRaises(llm.LLMConfigError):
                    check_local_url(url)

    def test_trailing_slash_is_dropped(self):
        self.assertEqual(check_local_url("http://localhost:11434/"), "http://localhost:11434")


class TranslationTests(unittest.TestCase):
    def test_tools_are_functions(self):
        self.assertEqual(to_ollama_tools(SCHEMAS), [{"type": "function", "function": {
            "name": "read_file", "description": "Read", "parameters": SCHEMAS[0]["parameters"]}}])

    def test_conversation(self):
        msgs = [{"role": "user", "content": "task"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "read_file",
                                                                     "args": {"path": "a"}}]},
                {"role": "tool", "tool_call_id": "c1", "name": "read_file", "content": "text", "is_error": False}]
        self.assertEqual(to_ollama_messages("sys", msgs), [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "read_file",
                                                                              "arguments": {"path": "a"}}}]},
            {"role": "tool", "tool_name": "read_file", "content": "text"}])

    def test_unpaired_conversation_is_refused(self):
        call = {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "x", "args": {}}]}
        with self.assertRaises(LLMError):
            to_ollama_messages("s", [{"role": "user", "content": "t"}, call])
        with self.assertRaises(LLMError):
            to_ollama_messages("s", [{"role": "user", "content": "t"}, call,
                                     {"role": "tool", "tool_call_id": "other", "name": "x", "content": ""}])


class ReplyTests(unittest.TestCase):
    def call(self, reply, tools=SCHEMAS):
        post = FakePost([reply])
        r = OllamaLLM("m", "http://localhost:11434", post=post)("sys", [{"role": "user", "content": "t"}], tools)
        return r, post.calls[0]

    def test_request_shape(self):
        _, (url, payload, timeout) = self.call(chat("hi"))
        self.assertEqual(url, "http://localhost:11434/api/chat")
        self.assertEqual(payload["model"], "m")
        self.assertIs(payload["stream"], False)
        self.assertEqual(payload["tools"], to_ollama_tools(SCHEMAS))
        self.assertGreater(timeout, 0)

    def test_string_arguments_are_parsed(self):
        r, _ = self.call(chat(calls=[("read_file", '{"path": "a.txt"}')]))
        self.assertEqual(r.tool_calls[0].args, {"path": "a.txt"})

    def test_bad_arguments_reach_the_loop_as_non_objects(self):
        # validate_args then answers "arguments must be a JSON object"; nothing runs
        r, _ = self.call(chat(calls=[("read_file", "{not json")]))
        self.assertNotIsInstance(r.tool_calls[0].args, dict)

    def test_call_ids_are_unique(self):
        r, _ = self.call(chat(calls=[("read_file", {"path": "a"}), ("read_file", {"path": "b"})]))
        ids = [c.id for c in r.tool_calls]
        self.assertEqual(len(set(ids)), 2)

    def test_truncated_or_unfinished_replies_are_errors(self):
        for reply in (chat(calls=[("read_file", {"path": "a"})], reason="length"),
                      chat("x", reason=None), dict(chat("x"), done=False), {"error": "model not found"},
                      {"done": True, "done_reason": "stop"}, "not a dict"):
            with self.subTest(reply=reply):
                with self.assertRaises(LLMError):
                    self.call(reply)

    def test_server_error_text_is_not_echoed_whole(self):
        with self.assertRaises(LLMError) as cm:
            self.call({"error": "x" * 5000})
        self.assertLess(len(str(cm.exception)), 400)

    def test_context_size_is_sent(self):
        # Ollama's default window can be 4096 tokens and it cuts longer prompts silently
        _, (_, payload, _) = self.call(chat("hi"))
        self.assertEqual(payload["options"]["num_ctx"], 16384)

    def test_a_prompt_that_filled_the_window_was_cut_off(self):
        post = FakePost([chat("hi", prompt=8192)])
        model = OllamaLLM("m", "http://localhost:11434", post=post, num_ctx=8192)
        with self.assertRaises(LLMError) as cm:
            model("sys", [{"role": "user", "content": "t"}], [])
        self.assertIn("KEEL_OLLAMA_CTX", str(cm.exception))

    def test_model_name_is_required(self):
        with self.assertRaises(LLMError):
            OllamaLLM("  ", "http://localhost:11434", post=FakePost([]))


class ProviderUnavailableTests(unittest.TestCase):
    """Server unreachable or refusing = not the model's fault; a bad reply = the model's."""

    def raised(self, reply):
        def post(url, payload, timeout):
            if isinstance(reply, Exception):
                raise reply
            return reply
        with self.assertRaises(LLMError) as cm:
            OllamaLLM("m", "http://localhost:11434", post=post)("s", [{"role": "user", "content": "t"}], [])
        return cm.exception

    def test_server_side_failures(self):
        import urllib.error
        from agentkit.loop import LLMUnavailable
        for name, reply in {"not running": urllib.error.URLError(ConnectionRefusedError("refused")),
                            "timeout": TimeoutError("timed out"),
                            "reset": ConnectionResetError("reset"),
                            "server error": {"error": "model 'x' not found"}}.items():
            with self.subTest(name):
                err = self.raised(reply)
                self.assertIsInstance(err, LLMUnavailable)
        self.assertIn("not found", str(self.raised({"error": "model 'x' not found"})))

    def test_model_side_failures_are_not_unavailable(self):
        from agentkit.loop import LLMUnavailable
        for name, reply in {"cut off": chat("x", reason="length"), "unreadable": "x",
                            "unreadable call": chat(calls=[(None, {})])}.items():
            with self.subTest(name):
                self.assertNotIsInstance(self.raised(reply), LLMUnavailable)

    def test_http_error_without_a_body_and_redirects_are_unavailable(self):
        import io
        import urllib.error
        from unittest import mock

        from agentkit import llm_ollama
        from agentkit.loop import LLMUnavailable
        err = urllib.error.HTTPError("http://localhost:11434/api/chat", 500, "boom", {}, io.BytesIO(b"<html>"))
        with mock.patch.object(llm_ollama, "_read_json", side_effect=err):
            with self.assertRaises(LLMUnavailable):
                llm_ollama.http_post("http://localhost:11434/api/chat", {}, 1.0)
        with self.assertRaises(LLMUnavailable):
            llm_ollama._NoRedirect().redirect_request(None, None, 302, "Found", {}, "http://elsewhere")


class OllamaBackendTests(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="keel-ollama-")
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.dotenv = os.path.join(self.base, ".env")
        self.backend = llm.load_backend("ollama")

    def test_registered(self):
        self.assertEqual(llm.backend_from_env({"KEEL_LLM": "ollama"}).name, "ollama")

    def checks(self, env, tags=None, fail=False):
        def get(url, timeout):
            if fail:
                raise OSError("connection refused")
            return {"models": [{"name": n} for n in (tags or [])]}
        return {n: (ok, d) for n, ok, d in self.backend.checks(env, self.dotenv, get=get)}

    def test_checks_server_and_model(self):
        c = self.checks({"AGENT_MODEL": "qwen3:8b"}, tags=["qwen3:8b", "llama3.2:latest"])
        self.assertEqual(c["Ollama server"][0], True)
        self.assertEqual(c["Ollama model"][0], True)
        c = self.checks({"AGENT_MODEL": "llama3.2"}, tags=["llama3.2:latest"])  # :latest is implied
        self.assertTrue(c["Ollama model"][0])
        c = self.checks({"AGENT_MODEL": "qwen3:8b"}, tags=["llama3.2:latest"])
        self.assertFalse(c["Ollama model"][0])
        self.assertIn("ollama pull qwen3:8b", c["Ollama model"][1])

    def test_server_down_says_how_to_fix(self):
        c = self.checks({"AGENT_MODEL": "m"}, fail=True)
        self.assertFalse(c["Ollama server"][0])
        self.assertIn("ollama serve", c["Ollama server"][1])

    def test_remote_url_fails_the_check_without_a_request(self):
        def get(url, timeout):
            raise AssertionError("must not be called")
        c = {n: ok for n, ok, _ in self.backend.checks({"KEEL_OLLAMA_URL": "http://10.1.2.3:11434"},
                                                         self.dotenv, get=get)}
        self.assertFalse(c["Ollama server"])

    def test_connect_has_no_secrets_and_refuses_remote(self):
        factory, secrets = self.backend.connect({}, self.dotenv, post=FakePost([]))
        self.assertEqual(secrets, ())
        self.assertEqual(factory("m").base_url, "http://127.0.0.1:11434")
        with self.assertRaises(llm.LLMConfigError):
            self.backend.connect({"KEEL_OLLAMA_URL": "http://example.com"}, self.dotenv, post=FakePost([]))

    def test_context_setting(self):
        factory, _ = self.backend.connect({"KEEL_OLLAMA_CTX": "32768"}, self.dotenv, post=FakePost([]))
        self.assertEqual(factory("m").num_ctx, 32768)
        for bad in ("lots", "1024", "10000000", "-1"):
            with self.subTest(bad=bad):
                with self.assertRaises(llm.LLMConfigError):
                    self.backend.connect({"KEEL_OLLAMA_CTX": bad}, self.dotenv, post=FakePost([]))
                c = {n: ok for n, ok, _ in self.backend.checks({"KEEL_OLLAMA_CTX": bad}, self.dotenv,
                                                                 get=lambda u, t: {"models": []})}
                self.assertFalse(c["Ollama context"])

    def test_no_proxy_and_no_redirects(self):
        # HTTP(S)_PROXY in the environment must not route repo content through another host
        import urllib.request
        from agentkit import llm_ollama
        from unittest import mock
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://proxy.invalid:8080",
                                          "HTTPS_PROXY": "http://proxy.invalid:8080"}):
            handlers = llm_ollama._opener().handlers
            default = urllib.request.build_opener().handlers  # what a plain opener would do
        self.assertTrue(any(isinstance(h, urllib.request.ProxyHandler) and h.proxies for h in default))
        self.assertFalse(any(isinstance(h, urllib.request.ProxyHandler) and h.proxies for h in handlers))
        self.assertIn("_NoRedirect", {type(h).__name__ for h in handlers})


if __name__ == "__main__":
    unittest.main()
