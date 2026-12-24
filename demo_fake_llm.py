"""Step through the agent loop with a scripted FakeLLM. No network, no API key.

Set breakpoints in agentkit/loop.py (run_task, execute) and run this file from your IDE.
It deliberately does not touch ./sandbox.
"""

import os

from agentkit.loop import LLMReply, ToolCall, run_task
from agentkit.profile import AgentProfile
from agentkit.testing import FakeLLM
from agentkit.tools import BUILTIN_TOOLS

HERE = os.path.dirname(os.path.abspath(__file__))


def main() -> None:
    profile = AgentProfile(name="demo", system_prompt="You are a demo agent.", tools=dict(BUILTIN_TOOLS))
    llm = FakeLLM([
        LLMReply("Let me look.", [ToolCall("c1", "list_dir", {"path": os.path.join(HERE, "agentkit")})]),
        LLMReply("", [ToolCall("c2", "made_up_tool", {})]),  # hallucinated tool: gets an error result
        LLMReply("", [ToolCall("c3", "read_file", {"path": os.path.join(HERE, "agentkit", "__init__.py")})]),
        LLMReply("agentkit is a small, safe, generic agent kernel."),
    ])
    log_path = os.path.join(HERE, "runs", "demo.jsonl")
    result = run_task(llm, profile, "What is agentkit?", log_path)
    for m in result.messages:
        print(f"--- {m['role']}: {str(m.get('content'))[:200]}")
    print(f"\nstatus={result.status} iterations={result.iterations} tool_calls={result.tool_calls}")
    print(f"log: {log_path}")


if __name__ == "__main__":
    main()
