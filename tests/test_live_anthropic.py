"""Live smoke test against the real API. Costs a few cents, so it is OFF by default.

Runs only when KEEL_LIVE_TEST=1, AGENT_MODEL is set, an API key is available (environment or
.env) and the anthropic package is installed. It reads one file in a temp folder through the real
loop and gate; it never touches ./sandbox.
"""

import os
import shutil
import tempfile
import unittest

from agentkit.llm_anthropic import AnthropicLLM, load_api_key, make_client
from agentkit.loop import run_task
from agentkit.paths import PathPolicy
from agentkit.profile import AgentProfile, Limits
from agentkit.tools import BUILTIN_TOOLS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@unittest.skipUnless(os.environ.get("KEEL_LIVE_TEST") == "1", "set KEEL_LIVE_TEST=1 to call the real API")
class LiveTests(unittest.TestCase):
    def test_reads_a_file_and_answers(self):
        model = os.environ.get("AGENT_MODEL")
        key = load_api_key(os.environ, os.path.join(ROOT, ".env"))
        if not model or not key:
            self.skipTest("AGENT_MODEL and an API key are required")
        try:
            client = make_client(key)
        except ImportError:
            self.skipTest("anthropic package not installed")
        ws = os.path.realpath(tempfile.mkdtemp(prefix="keel-live-"))
        self.addCleanup(shutil.rmtree, ws, ignore_errors=True)
        with open(os.path.join(ws, "secret_word.txt"), "w") as f:
            f.write("The word is: pelican\n")
        profile = AgentProfile("live", "Use the tools to answer. Be brief.", dict(BUILTIN_TOOLS),
                               limits=Limits(max_iterations=5, max_tool_calls=5, token_budget=60_000),
                               path_policy=PathPolicy(roots=(ws,)))
        result = run_task(AnthropicLLM(client, model, max_tokens=4000), profile,
                          f"Read {os.path.join(ws, 'secret_word.txt')} and reply with the word only.",
                          os.path.join(ws + "-log", "live.jsonl"))
        shutil.rmtree(ws + "-log", ignore_errors=True)
        self.assertEqual(result.status, "done", result.text)
        self.assertIn("pelican", result.text.lower())
        self.assertGreater(result.tokens_used, 0)
        self.assertTrue(any(m["role"] == "tool" for m in result.messages))


if __name__ == "__main__":
    unittest.main()
