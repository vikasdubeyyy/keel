# keel

A small, safe LLM agent kernel (`agentkit/`) and one agent built on it (`profiles/migration/`),
which migrates the throwaway Java repo in `./sandbox` from `OldClient` to `Client`, one class at a
time.

## Quick start

You need Git, Python 3.10+, Maven and a JDK.

```
git clone https://github.com/vikasdubeyyy/keel
cd keel
git clone https://github.com/vikasdubeyyy/keel-sandbox sandbox
git -C sandbox switch -c practice baseline
mvn -f sandbox/pom.xml test              # once, online, so later offline builds have what they need
mvn dependency:get "-Dartifact=org.jacoco:org.jacoco.agent:0.8.14:jar:runtime"   # coverage jars
mvn dependency:get "-Dartifact=org.jacoco:org.jacoco.cli:0.8.14:jar:nodeps"
python -m pip install -r requirements.txt   # only needed for Anthropic
```

Then choose a model in a git-ignored `.env` file. **You do not need a paid key**: a local model
through Ollama needs no key at all, and Gemini and Groq have free tiers. Use one of these blocks.

```
# Ollama: runs on your machine, no key (first: ollama pull <model>, one with tool calling)
KEEL_LLM=ollama
AGENT_MODEL=<model>

# Gemini or Groq: free tier, key from Google AI Studio or the Groq console
KEEL_LLM=gemini                  # or groq
AGENT_MODEL=<model id>
KEEL_API_KEY=...

# Anthropic (the default): a paid API key
AGENT_MODEL=claude-haiku-5-5
KEEL_API_KEY=...
```

Small local models fail more attempts. The same checks decide what counts as done.

`KEEL_API_KEY` is the key for whichever provider `KEEL_LLM` names, so change both together. If you
already have `ANTHROPIC_API_KEY`, `GEMINI_API_KEY` or `GROQ_API_KEY` set, Keel uses that instead.

```
python main.py doctor                    # says what is missing and how to fix it
python main.py baseline record
python main.py
```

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

## Run

`.\keel` is short for `python main.py` (Windows). With no arguments it runs the migration on
`./sandbox` with `./sandbox/PLAN.md`. Every run and `status` end with numbered **Next steps**.

```
.\keel doctor                    # check the whole setup; run does this too, before any model call
.\keel baseline record           # once, on a clean sandbox at the baseline tag
.\keel                           # run (add --unattended to deny anything that needs approval)
.\keel status                    # Done / Needs you / Runs next / Waiting, then next steps
.\keel review                    # characterization tests waiting for your lock
.\keel lock PriceFeed-characterize          # after reading the test (unlock takes it back)
.\keel reset <item> --note 'why'            # files back to baseline, note becomes a lesson
.\keel release <item>                       # retry a blocked item
.\keel findings list | findings verify F1 --note "..." | findings reject F1
.\keel start-over                # archive runs, reset the sandbox to baseline, record a new baseline
.\keel close --note 'why'        # finished and committed: archive the run; Keel stops checking the repo
```

The long form still works: `python main.py --profile migration --repo ./sandbox --task-file ./sandbox/PLAN.md`.

Exit codes: 0 all items succeeded, 1 failed, 3 blocked or waiting, 4 denied, 5 the LLM provider failed
(nothing counted; fix the cause and run again), 2 usage error.

## Tests

`python -m unittest`. The Maven scenario tests skip when Maven is missing. The live API test
runs only with `KEEL_LIVE_TEST=1`.

## CI triage (second profile)

```
python main.py --profile triage --repo <repo> --task-file <ci.log> --unattended
python main.py --profile triage --repo <repo> findings list
```

Read-only: it reports root causes as findings for a human to verify. It never changes files or
runs commands. An attempt whose findings all sit on failing test lines the log's Surefire summary
already names fails, with a lesson to read the code those tests call.

## A new agent

A new agent is a new `AgentProfile` (tools, path and command policy, limits, stuck hooks and,
for plan runs, a `Workflow`), not a kernel change. See `profiles/migration/workflow.py`.

## Read more

| Read | For |
|---|---|
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | How it works, in five diagrams |
| [`docs/OPERATIONS.md`](docs/OPERATIONS.md) | Running it: settings, outcomes, blocks, troubleshooting, where files are |
| [`docs/SAFETY.md`](docs/SAFETY.md) | What it guarantees, the code that enforces each guarantee and the tests that prove it, known limits |
| [`DESIGN.md`](DESIGN.md) | Why each decision was made |
| [`CLAUDE.md`](CLAUDE.md) | The working rules for building Keel |

## License

MIT, see [`LICENSE`](LICENSE).
