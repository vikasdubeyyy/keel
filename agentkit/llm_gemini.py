"""Google Gemini via its OpenAI-compatible endpoint (free tier). The address is fixed here on purpose.

Free-tier note: Google may use free-tier prompts to improve its products; only use it on
throwaway code like sandbox/.
"""

from agentkit.llm_openai_compat import make_backend

BACKEND = make_backend("gemini", "https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY")
