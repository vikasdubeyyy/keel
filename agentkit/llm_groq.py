"""Groq: OpenAI-compatible, fast, with a free tier. The address is fixed here on purpose."""

from agentkit.llm_openai_compat import make_backend

BACKEND = make_backend("groq", "https://api.groq.com/openai/v1", "GROQ_API_KEY")
