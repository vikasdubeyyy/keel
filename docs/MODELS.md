# Choosing a model

Put one of these in a git-ignored `.env` file next to `main.py`.

```
# Ollama: runs on your machine, no key (first: ollama pull <model>, one with tool calling)
KEEL_LLM=ollama
AGENT_MODEL=<model>

# Gemini or Groq: free tier, key from Google AI Studio or the Groq console
KEEL_LLM=gemini                  # or groq
AGENT_MODEL=<model id>
KEEL_API_KEY=...

# Anthropic (the default): a paid API key (first: python -m pip install -r requirements.txt)
AGENT_MODEL=claude-haiku-5-5
KEEL_API_KEY=...
```

`KEEL_API_KEY` is the key for whichever provider `KEEL_LLM` names, so change both together. If you
already have `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` or `GROQ_API_KEY` set, Keel uses that instead.

## Settings

`.env` keeps settings across terminals; the environment wins over the file. A key is never written
to any other file or to a log.

- `AGENT_MODEL`: the one model used for every step. The code never picks a model itself.
- `KEEL_LLM`: the model adapter, one of the four below. The default is `anthropic`.
- `KEEL_MVN`: path to `mvn.cmd` or `mvn`, if it is not on PATH. `KEEL_JACOCO_AGENT` and
  `KEEL_JACOCO_CLI` point to the coverage jars.

The kernel uses only the standard library; `requirements.txt` (pinned `anthropic`) is for the
Anthropic adapter.

| `KEEL_LLM` | Needs | Notes |
|---|---|---|
| `anthropic` | `KEEL_API_KEY` or `ANTHROPIC_API_KEY` | A small, inexpensive model is enough. |
| `ollama` | `ollama pull <model>` (one with tool calling) | Local, no key, no API cost. `KEEL_OLLAMA_URL` (default `http://127.0.0.1:11434`) must be a loopback address. `KEEL_OLLAMA_CTX` (default 16384) is the context window in tokens. Small local models fail more attempts; the checks still decide. |
| `groq` | `KEEL_API_KEY` or `GROQ_API_KEY` | Hosted, fast, free tier. Pick a model with tool calling from the Groq console; names change. |
| `gemini` | `KEEL_API_KEY` or `GEMINI_API_KEY` | Hosted, free tier, roomier limits than Groq. Use the model id without `models/`, e.g. `gemini-3.5-flash-lite`. Older ids can answer HTTP 404; the error names the replacement. |

A free tier may keep or train on prompts, so only use it on throwaway code like `sandbox/`. The
adapter waits and retries on rate limits. If runs keep hitting HTTP 429, set
`KEEL_LLM_MIN_INTERVAL=<seconds>` (0 to 60, off by default) to space out Groq and Gemini calls,
for example `6` for a 10-per-minute limit.
