"""Groq (OpenAI-compatible) adapter against a fake transport: no network, no real key.

The chat request carries repo content and the API key, so the address is fixed in code (never a
setting), https only, no proxy, no redirects; free-tier rate limits (HTTP 429) are retried a few
times with a capped wait.
"""

import json
import os
import shutil
import tempfile
import unittest
import urllib.request

from agentkit import llm
from agentkit.llm_openai_compat import (HTTPStatus, LLMError, OpenAICompatLLM, _opener, to_openai_messages,
                                        to_openai_tools)
from agentkit.loop import ToolCall
from tests.test_llm_backends import AdapterContract

URL = "https://api.groq.com/openai/v1"
SCHEMAS = [{"name": "read_file", "description": "Read", "parameters": {
    "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}]


def completion(content="", calls=(), finish="stop", prompt=10, completion_tokens=5):
    msg = {"role": "assistant", "content": content}
    if calls:
        msg["tool_calls"] = [{"id": i, "type": "function", "function": {"name": n, "arguments": a}}
                             for i, n, a in calls]
        finish = "tool_calls" if finish == "stop" else finish
    out = {"choices": [{"index": 0, "message": msg, "finish_reason": finish}]}
    if prompt is not None:
        out["usage"] = {"prompt_tokens": prompt, "completion_tokens": completion_tokens}
    return out


class FakePost:
    """Replies are dicts (a 200 body) or HTTPStatus exceptions."""

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, url, payload, headers, timeout):
        self.calls.append((url, json.loads(json.dumps(payload)), dict(headers), timeout))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def make(replies, sleeps=None):
    post = FakePost(replies)
    model = OpenAICompatLLM("m", URL, "test-key", post=post,
                            sleep=(sleeps.append if sleeps is not None else lambda s: None))
    return model, post


class GroqContractTests(AdapterContract, unittest.TestCase):
    def make(self, replies):
        model, post = make(replies)
        return model, post.calls

    def text_reply(self, text, inp=10, out=5):
        return completion(text, prompt=inp, completion_tokens=out)

    def tool_reply(self, call_id, name, args):
        return completion(calls=[(call_id, name, json.dumps(args))])

    def reply_without_usage(self):
        return completion(calls=[("c1", "nope", "{}")], prompt=None)


class RequestTests(unittest.TestCase):
    def test_fixed_url_bearer_key_and_no_key_in_the_body(self):
        model, post = make([completion("ok")])
        model("sys", [{"role": "user", "content": "hi"}], SCHEMAS)
        url, payload, headers, _ = post.calls[0]
        self.assertEqual(url, URL + "/chat/completions")
        self.assertEqual(headers["Authorization"], "Bearer test-key")
        self.assertNotIn("test-key", json.dumps(payload))
        self.assertEqual(payload["model"], "m")
        self.assertIs(payload["stream"], False)
        self.assertEqual(payload["tools"], to_openai_tools(SCHEMAS))

    def test_only_https(self):
        for url in ("http://api.groq.com/openai/v1", "ftp://x", ""):
            with self.subTest(url=url):
                with self.assertRaises(LLMError):
                    OpenAICompatLLM("m", url, "k", post=FakePost([]))

    def test_model_and_key_are_required(self):
        with self.assertRaises(LLMError):
            OpenAICompatLLM("", URL, "k", post=FakePost([]))
        with self.assertRaises(LLMError):
            OpenAICompatLLM("m", URL, "", post=FakePost([]))

    def test_key_is_not_in_the_repr(self):
        self.assertNotIn("test-key", repr(make([])[0]))

    def test_opener_ignores_proxies_from_the_environment(self):
        old = os.environ.get("HTTPS_PROXY")
        os.environ["HTTPS_PROXY"] = "http://proxy.invalid:3128"
        try:
            opener = _opener()
        finally:
            if old is None:
                del os.environ["HTTPS_PROXY"]
            else:
                os.environ["HTTPS_PROXY"] = old
        proxies = [h.proxies for h in opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
        self.assertFalse(any(proxies))


class TranslationTests(unittest.TestCase):
    def test_round_trip_in_openai_shape(self):
        msgs = [{"role": "user", "content": "hi"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "read_file",
                                                                   "args": {"path": "a"}}]},
                {"role": "tool", "tool_call_id": "c1", "name": "read_file", "content": "A", "is_error": False}]
        out = to_openai_messages("sys", msgs)
        self.assertEqual(out[0], {"role": "system", "content": "sys"})
        self.assertEqual(out[2]["tool_calls"], [{"id": "c1", "type": "function", "function": {
            "name": "read_file", "arguments": json.dumps({"path": "a"})}}])
        self.assertEqual(out[3], {"role": "tool", "tool_call_id": "c1", "content": "A"})

    def test_unpaired_tool_results_are_refused(self):
        with self.assertRaises(LLMError):
            to_openai_messages("s", [{"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "name": "x", "args": {}}]}, {"role": "user", "content": "next"}])
        with self.assertRaises(LLMError):
            to_openai_messages("s", [{"role": "tool", "tool_call_id": "c9", "name": "x", "content": ""}])

    def test_string_arguments_are_parsed_and_bad_json_is_passed_on(self):
        model, _ = make([completion(calls=[("c1", "read_file", '{"path": "a"}'), ("c2", "read_file", "{bad")])])
        calls = model("s", [{"role": "user", "content": "hi"}], []).tool_calls
        self.assertEqual(calls[0], ToolCall("c1", "read_file", {"path": "a"}))
        self.assertEqual(calls[1].args, "{bad")  # the loop's validate_args refuses it; nothing runs

    def test_missing_call_ids_are_made_unique(self):
        reply = completion(calls=[("", "read_file", "{}"), ("", "read_file", "{}")])
        model, _ = make([reply])
        ids = [c.id for c in model("s", [{"role": "user", "content": "hi"}], []).tool_calls]
        self.assertTrue(all(ids))
        self.assertEqual(len(set(ids)), 2)


class ReplyCheckTests(unittest.TestCase):
    def call(self, reply):
        model, _ = make([reply])
        return model("s", [{"role": "user", "content": "hi"}], [])

    def test_cut_off_or_filtered_replies_run_nothing(self):
        for finish in ("length", "content_filter", None, "weird"):
            with self.subTest(finish=finish):
                with self.assertRaises(LLMError):
                    self.call(completion(calls=[("c1", "read_file", "{}")], finish=finish))

    def test_unreadable_replies(self):
        for reply in ([], {"choices": []}, {"choices": [{"finish_reason": "stop"}]}, "x",
                      completion(calls=[("c1", None, "{}")])):
            with self.subTest(reply=reply):
                with self.assertRaises(LLMError):
                    self.call(reply)

    def test_error_status_gives_a_short_message(self):
        err = HTTPStatus(401, {"error": {"message": "Invalid API Key " + "x" * 500}}, None)
        with self.assertRaises(LLMError) as cm:
            self.call(err)
        self.assertIn("401", str(cm.exception))
        self.assertLess(len(str(cm.exception)), 300)

    def test_error_body_wrapped_in_a_list_still_gives_the_message(self):
        # Gemini's OpenAI-compatible endpoint answers errors as [{"error": {...}}].
        err = HTTPStatus(404, [{"error": {"message": "model gone " + "y" * 500}}], None)
        with self.assertRaises(LLMError) as cm:
            self.call(err)
        self.assertIn("model gone", str(cm.exception))
        self.assertLess(len(str(cm.exception)), 300)
        for body in ([], ["x"], [[{"error": "deep"}]], None):
            with self.subTest(body=body), self.assertRaises(LLMError) as cm:
                self.call(HTTPStatus(404, body, None))
            self.assertEqual(str(cm.exception), "provider answered HTTP 404")


class RateLimitTests(unittest.TestCase):
    def test_429_is_retried_with_the_servers_wait_capped(self):
        sleeps = []
        model, post = make([HTTPStatus(429, {}, "2"), HTTPStatus(429, {}, "9999"), completion("ok")], sleeps)
        self.assertEqual(model("s", [{"role": "user", "content": "hi"}], []).text, "ok")
        self.assertEqual(len(post.calls), 3)
        self.assertEqual(sleeps[0], 2.0)
        self.assertLessEqual(sleeps[1], 60.0)

    def test_gives_up_after_a_few_tries(self):
        sleeps = []
        model, post = make([HTTPStatus(429, {}, None)] * 10, sleeps)
        with self.assertRaises(LLMError) as cm:
            model("s", [{"role": "user", "content": "hi"}], [])
        self.assertIn("rate limit", str(cm.exception))
        self.assertLessEqual(len(post.calls), 4)

    def test_other_errors_are_not_retried(self):
        model, post = make([HTTPStatus(400, {"error": {"message": "bad"}}, None), completion("never")])
        with self.assertRaises(LLMError):
            model("s", [{"role": "user", "content": "hi"}], [])
        self.assertEqual(len(post.calls), 1)

    def test_wait_from_the_body_when_there_is_no_header(self):
        # Gemini puts its wait in the body (google.rpc.RetryInfo), not in a Retry-After header.
        def gemini_429(delay, message="Quota exceeded for metric: requests per minute"):
            return HTTPStatus(429, [{"error": {"code": 429, "message": message, "details": [
                {"@type": "type.googleapis.com/google.rpc.Help"},
                {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay}]}}], None)
        for delay, expected in (("37s", 37.0), ("1.5s", 1.5), ("900s", 60.0), ("soon", 5.0), (37, 5.0),
                                ("nans", 5.0), ("infs", 5.0), ("-3s", 0.0), ("37", 5.0)):
            with self.subTest(delay=delay):
                sleeps = []
                model, _ = make([gemini_429(delay), completion("ok")], sleeps)
                model("s", [{"role": "user", "content": "hi"}], [])
                self.assertEqual(sleeps, [expected])
        sleeps = []  # a header still wins
        model, _ = make([HTTPStatus(429, {"error": {"details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo",
                                                                    "retryDelay": "40s"}]}}, "3"), completion("ok")],
                        sleeps)
        model("s", [{"role": "user", "content": "hi"}], [])
        self.assertEqual(sleeps, [3.0])

    def test_giving_up_keeps_the_providers_reason(self):
        # Per-minute or per-day quota: the human needs to know which.
        err = HTTPStatus(429, [{"error": {"message": "Quota exceeded: requests per day " + "q" * 500}}], None)
        model, _ = make([err] * 10, [])
        with self.assertRaises(LLMError) as cm:
            model("s", [{"role": "user", "content": "hi"}], [])
        self.assertIn("rate limit", str(cm.exception))
        self.assertIn("requests per day", str(cm.exception))
        self.assertLess(len(str(cm.exception)), 400)

    def test_server_errors_are_retried(self):
        for code in (500, 502, 504):
            with self.subTest(code=code):
                model, post = make([HTTPStatus(code, {}, None), completion("ok")], [])
                self.assertEqual(model("s", [{"role": "user", "content": "hi"}], []).text, "ok")
                self.assertEqual(len(post.calls), 2)
        model, post = make([HTTPStatus(502, {}, None)] * 10, [])
        with self.assertRaises(LLMError) as cm:
            model("s", [{"role": "user", "content": "hi"}], [])
        self.assertIn("HTTP 502", str(cm.exception))
        self.assertNotIn("rate limit", str(cm.exception))
        self.assertEqual(len(post.calls), 4)

    def test_network_failures_are_retried_then_named(self):
        import http.client
        import urllib.error
        for err in (TimeoutError("timed out"), ConnectionResetError("reset"),
                    urllib.error.URLError("getaddrinfo failed"), http.client.RemoteDisconnected("closed")):
            with self.subTest(err=type(err).__name__):
                sleeps = []
                model, post = make([err, completion("ok")], sleeps)
                self.assertEqual(model("s", [{"role": "user", "content": "hi"}], []).text, "ok")
                self.assertEqual(len(post.calls), 2)
                self.assertEqual(len(sleeps), 1)
        model, post = make([TimeoutError("timed out")] * 10, [])
        with self.assertRaises(LLMError) as cm:
            model("s", [{"role": "user", "content": "hi"}], [])
        self.assertIn("network", str(cm.exception))
        self.assertIn("TimeoutError", str(cm.exception))
        self.assertEqual(len(post.calls), 4)

    def test_certificate_failure_is_not_retried(self):
        import ssl
        import urllib.error
        err = urllib.error.URLError(ssl.SSLCertVerificationError("certificate verify failed"))
        model, post = make([err, completion("never")], [])
        with self.assertRaises(LLMError) as cm:
            model("s", [{"role": "user", "content": "hi"}], [])
        self.assertIn("certificate", str(cm.exception))
        self.assertEqual(len(post.calls), 1)

    def test_a_refused_redirect_is_not_retried(self):
        model, post = make([LLMError("the provider answered with a redirect; refused"), completion("never")], [])
        with self.assertRaises(LLMError):
            model("s", [{"role": "user", "content": "hi"}], [])
        self.assertEqual(len(post.calls), 1)


class QuotaKindTests(unittest.TestCase):
    """Real run: "You exceeded your current quota, please check your plan..." was cut before Gemini
    said which quota, so the operator could not tell whether a minute's wait would help. The kind
    comes from google.rpc.QuotaFailure and is put first, where the cut cannot reach it."""

    @staticmethod
    def quota_429(*violations):
        return HTTPStatus(429, [{"error": {"code": 429, "message": "You exceeded your current quota, " + "x" * 300,
                                           "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                                        "violations": list(violations)}]}}], None)

    def give_up(self, err):
        from agentkit.llm_openai_compat import ProviderUnavailable
        model, _ = make([err] * 4)
        with self.assertRaises(ProviderUnavailable) as e:
            model("s", [{"role": "user", "content": "hi"}], [])
        return str(e.exception)

    def test_per_day_quota_is_named_with_its_limit(self):
        text = self.give_up(self.quota_429({"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
                                            "quotaValue": "20"}))
        self.assertTrue(text.startswith("rate limit: per-day quota used up (limit 20)"), text)
        self.assertIn("wait until it resets or set another AGENT_MODEL", text)
        self.assertIn("(You exceeded your current quota", text)  # Google's own words still follow

    def test_per_minute_quota(self):
        text = self.give_up(self.quota_429({"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}))
        self.assertTrue(text.startswith("rate limit: per-minute quota used up;"), text)
        self.assertIn("run again in a minute", text)

    def test_both_kinds_name_the_day(self):
        text = self.give_up(self.quota_429({"quotaId": "GenerateRequestsPerMinute"}, {"quotaId": "TokensPerDay"}))
        self.assertTrue(text.startswith("rate limit: per-day quota used up"), text)

    def test_odd_or_missing_quota_details_keep_the_old_text(self):
        for violations in ([], [{"quotaId": 5}], ["x"], [{"quotaId": "SomethingElse"}]):
            with self.subTest(violations=violations):
                text = self.give_up(self.quota_429(*violations))
                self.assertTrue(text.startswith("rate limit: still HTTP 429 after 3 retries"), text)
        self.assertTrue(self.give_up(HTTPStatus(429, {"error": {"details": "nope"}}, None))
                        .startswith("rate limit: still HTTP 429"))

    def test_only_a_429_is_read_as_a_quota(self):
        err = self.quota_429({"quotaId": "PerDay"})
        text = self.give_up(HTTPStatus(503, err.body, None))
        self.assertTrue(text.startswith("rate limit: still HTTP 503 after 3 retries"), text)

    def test_a_long_quota_value_is_shortened(self):
        text = self.give_up(self.quota_429({"quotaId": "PerDay", "quotaValue": "9" * 500}))
        self.assertLess(len(text), 700)


class ProviderUnavailableTests(unittest.TestCase):
    """Whose fault: the provider's (not counted against an item) or the model's reply (counted)."""

    def raised(self, replies):
        model, _ = make(replies, [])
        with self.assertRaises(LLMError) as cm:
            model("s", [{"role": "user", "content": "hi"}], [])
        return cm.exception

    def test_provider_side_failures(self):
        import ssl
        import urllib.error
        from agentkit.loop import LLMUnavailable
        cases = {
            "bad request": [HTTPStatus(400, {"error": {"message": "bad"}}, None)],
            "auth": [HTTPStatus(401, {}, None)],
            "unknown model": [HTTPStatus(404, {}, None)],
            "rate limit": [HTTPStatus(429, {}, None)] * 10,
            "server": [HTTPStatus(502, {}, None)] * 10,
            "network": [TimeoutError("t")] * 10,
            "tls": [urllib.error.URLError(ssl.SSLCertVerificationError("bad cert"))],
        }
        for name, replies in cases.items():
            with self.subTest(name):
                self.assertIsInstance(self.raised(replies), LLMUnavailable)

    def test_model_side_failures_are_not_unavailable(self):
        from agentkit.loop import LLMUnavailable
        for name, reply in {"cut off": completion("x", finish="length"),
                            "filtered": completion("x", finish="content_filter"),
                            "unreadable call": completion(calls=[("c1", None, "{}")]),
                            "no choices": {"choices": []}}.items():
            with self.subTest(name):
                self.assertNotIsInstance(self.raised([reply]), LLMUnavailable)

    def test_refused_redirect_is_unavailable(self):
        from agentkit.llm_openai_compat import _NoRedirect
        from agentkit.loop import LLMUnavailable
        with self.assertRaises(LLMUnavailable):
            _NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://elsewhere.example")


class GroqBackendTests(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="keel-groq-")
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.dotenv = os.path.join(self.base, ".env")
        self.backend = llm.load_backend("groq")

    def test_registered(self):
        self.assertEqual(llm.backend_from_env({"KEEL_LLM": "groq"}).name, "groq")

    def test_checks_name_the_key_but_never_its_value(self):
        checks = {n: (ok, d) for n, ok, d in self.backend.checks({}, self.dotenv)}
        self.assertFalse(checks["API key"][0])
        self.assertIn("GROQ_API_KEY", checks["API key"][1])
        checks = self.backend.checks({"GROQ_API_KEY": "gsk_secret_123"}, self.dotenv)
        self.assertTrue(dict((n, ok) for n, ok, _ in checks)["API key"])
        self.assertNotIn("gsk_secret_123", repr(checks))

    def test_key_from_dotenv_and_returned_for_redaction(self):
        with open(self.dotenv, "w") as f:
            f.write("OTHER=x\nGROQ_API_KEY='gsk_from_file'\n")
        factory, secrets = self.backend.connect({}, self.dotenv)
        self.assertEqual(secrets, ("gsk_from_file",))
        model = factory("some-model")
        self.assertEqual((model.model, model.base_url), ("some-model", URL))

    def test_no_key_refuses_to_connect(self):
        with self.assertRaises(llm.LLMConfigError) as cm:
            self.backend.connect({}, self.dotenv)
        self.assertIn("GROQ_API_KEY", str(cm.exception))

    def test_the_address_is_not_a_setting(self):
        factory, _ = self.backend.connect({"GROQ_API_KEY": "k", "KEEL_GROQ_URL": "https://evil.example",
                                           "OPENAI_BASE_URL": "https://evil.example"}, self.dotenv)
        self.assertEqual(factory("m").base_url, URL)


if __name__ == "__main__":
    unittest.main()
