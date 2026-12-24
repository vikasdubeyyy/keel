# Running Keel

The operator's guide: settings, the everyday loop, what every outcome and block means, and what to
do when something goes wrong. How Keel works inside: [ARCHITECTURE.md](ARCHITECTURE.md). What it
guarantees: [SAFETY.md](SAFETY.md).

`.\keel` is short for `python main.py` (Windows). Every run, and `status`, ends with numbered
**Next steps**; when in doubt, do step 1.

## 1. Settings

Put non-secret settings and your API key in the git-ignored `.env` next to `main.py`, or in your
Windows user environment variables. The environment wins over `.env`. `.\keel doctor` checks all
of it and never prints a key.

| Setting | What it does | Default |
|---|---|---|
| `KEEL_LLM` | Which LLM backend: `anthropic`, `gemini`, `groq`, `ollama` | `anthropic` |
| `AGENT_MODEL` | The one model used for every step (e.g. `gemini-3.5-flash-lite`) | none: required |
| `ANTHROPIC_API_KEY` | Key for `anthropic` | none |
| `GEMINI_API_KEY` | Key for `gemini` (Google AI Studio) | none |
| `GROQ_API_KEY` | Key for `groq` (Groq console) | none |
| `KEEL_API_KEY` | Key for whichever hosted backend `KEEL_LLM` names; that backend's own variable above wins | none |
| `KEEL_LLM_MIN_INTERVAL` | Seconds at least between two calls, retries included (Groq, Gemini); 0 to 60. For free-tier per-minute limits: 60 / requests per minute | `0` (off) |
| `KEEL_OLLAMA_URL` | Ollama server; must be a loopback address | `http://127.0.0.1:11434` |
| `KEEL_OLLAMA_CTX` | Ollama context window in tokens | `16384` |
| `KEEL_MVN` | Path to `mvn` / `mvn.cmd` if it is not on PATH | found on PATH |
| `KEEL_JACOCO_AGENT`, `KEEL_JACOCO_CLI` | JaCoCo jars for the coverage check | found in the local Maven repo |

Only these names are read from `.env`; anything else in it is ignored. API keys are read only by
their own adapter and never reach a child process.

**After changing user environment variables**, terminals that were already open keep the old
values. Open a new terminal, or refresh the current one:

```powershell
foreach ($v in 'KEEL_LLM','AGENT_MODEL','GEMINI_API_KEY','GROQ_API_KEY','ANTHROPIC_API_KEY','KEEL_API_KEY') { Set-Item "env:$v" ([Environment]::GetEnvironmentVariable($v,'User')) }
```

Limits per attempt (`agentkit/profile.py` `Limits`): 25 model turns, 25 tool calls, 1,000,000
tokens, 300 s per command, 2 attempts per item.

## 2. The everyday loop

1. **Check the setup:** `.\keel doctor`.
2. **Record the baseline, once:** `.\keel baseline record`, on a clean sandbox at the `baseline` tag.
3. **Run:** `.\keel`. Add `--unattended` to deny anything that would ask you.
4. **See where things stand:** `.\keel status`.
5. **Review new characterization tests:** `.\keel review`. Read each one, then `.\keel lock <item>`
   if it pins real behaviour, or `.\keel reset <item> --note 'why'` if not.
6. **Unblock items** (section 4), then run again.
7. **Finish:** commit the result on a branch in the sandbox, then `.\keel close --note 'why'`.

A migration item comes in two steps: `<Class>-characterize` writes tests that pin today's
behaviour; after you lock them, `<Class>-migrate` changes the class to the new API while those
tests stay green.

## 3. Outcomes and exit codes

| In the summary | Meaning | Exit code |
|---|---|---|
| `success` | All checks passed (code decided, not the model) | 0 if everything succeeded |
| `failed` | An attempt failed its checks; the next attempt gets the reason as a lesson | 1 |
| `blocked` | Waiting for you; Next steps says what to do | 3 |
| `waiting` | Depends on an item that has not succeeded yet | 3 |
| `held` | Another run is working on it, or one died without cleaning up; Next steps says which and until when | 3 |
| `denied` | A command needed your approval and did not get it | 4 |
| `unavailable` | The LLM provider failed; the attempt was **not counted** and the run stopped | 5 |
| `not_started` | The run stopped before this item (after `unavailable`) | 5 |
| | Usage error (bad flags, missing file) | 2 |

## 4. Blocks: why an item is waiting for you

| Block reason | What to do |
|---|---|
| characterization test not reviewed and locked | `.\keel review`, read the test, then `lock` or `reset --note` |
| attempts exhausted (2 of 2) | Look in the `-after` folder it names. If the model just gave up: `.\keel release <item>`. If it keeps making the same mistake: `.\keel reset <item> --note 'what to do instead'` |
| workspace changed outside the agent | Undo the named changes (an IDE folder: close the project and delete the folder). The next run re-checks by itself |
| build tools not found | `.\keel doctor`, then set `KEEL_MVN` or put `mvn` on PATH. Re-checked by itself |
| no baseline recorded | `.\keel baseline record` |
| CI log missing (triage) | Put the log where `--task-file` points |
| automatic re-checks stopped | The condition was re-checked 3 times without clearing; fix it, then `.\keel release <item>` |

**release, reset or start-over?**

| Command | Files | Attempts | Use when |
|---|---|---|---|
| `release <item>` | as they are (a failed attempt's writes were already rolled back) | reset to 0 | The model gave up or was unlucky; try again as is |
| `reset <item> --note 'why'` | back to baseline (a locked test it edits goes back to its locked copy and stays locked) | reset to 0, your note becomes a lesson | The model keeps making the same mistake; tell it what to do instead |
| `start-over` | whole repo back to the `baseline` tag; runs archived | all cleared | You want a completely fresh migration. It shows what it discards and asks first |

`unlock <item>` takes back a lock given in error (refused once a migrate item relied on it).
`release-check <item>` re-checks a block's condition without running anything.
`unhold <item>` clears the hold of a run that died without cleaning up (its terminal was closed):
only if that run's process is gone on this machine. A hold set before this command existed, or on
another machine, cannot be cleared; it expires by itself after 2 hours.

## 5. Findings

The agent may report problems it saw outside its task (for example a bug in another class). It
never fixes them. They are stored as **unverified**:

```
.\keel findings list
.\keel findings verify F1 --note 'confirmed: ...'
.\keel findings reject F1 --note 'not a bug because ...'
```

## 6. Troubleshooting

| You see | Cause | Fix |
|---|---|---|
| `FIX API key: set GEMINI_API_KEY ...` although you set it | This terminal was opened before you set it | Refresh the terminal (section 1) or open a new one |
| `doctor` shows the old backend or model | Same: stale terminal | Same |
| `HTTP 404: This model ... is no longer available to new users` | The model id is retired for new keys | Set `AGENT_MODEL` to the replacement the message names |
| `rate limit: per-day quota used up (limit N)` | Gemini's daily free-tier quota for this model | Wait until it resets (the next day), or set another `AGENT_MODEL` (each model has its own quota). Nothing was counted |
| `rate limit: per-minute quota used up` | Too many calls in a minute | Run again in a minute; set `KEEL_LLM_MIN_INTERVAL` so it stops happening. Nothing was counted |
| `rate limit: still HTTP 429 after 3 retries (...)` | Free-tier quota; the provider did not say which kind | Per-minute: run again in a minute, and set `KEEL_LLM_MIN_INTERVAL` (section 1) so it stops happening. Per-day: wait until tomorrow or switch `KEEL_LLM`. Nothing was counted |
| `LLM call failed: provider answered HTTP 401` | Wrong or revoked key | Fix the key, refresh the terminal |
| `network error (TimeoutError) after 3 retries` | Connection or provider down | Check the connection; run again |
| `LLM call failed with SomeError` (type name only) | An error our adapters do not recognise; its text is hidden on purpose | Look at the attempt's `.jsonl` log; it counted as a failed attempt |
| `attempt N failed at test_shape` | The test used a forbidden API (the reason names the line) | Read the reason; `reset` with a note if it repeats |
| `attempt N failed at diff_scope: nothing changed` | The model stopped without writing | `release` to retry |
| `failed at build_and_tests` | Its code or test does not pass `mvn -o test` | Look in the `-verify` folder for the build output; `reset` with a note if it repeats |
| `failed at api_migrated` | The old API is still used, or the new one is missing (migrate items) | `reset` with a note naming what is left |
| `run ended with status stopped_iterations` | The model used all its turns (25) before finishing | The next attempt is told to explore less and finish sooner; if it repeats, look at the attempt's log |
| `failed at locked_tests` | It changed or removed a locked test | Usually a model mistake; `reset` with a note |
| `failed at coverage` | More uncovered lines than the baseline | The test misses behaviour; `reset` with a note |
| `... -> bad arguments` in the heartbeat | The model sent a malformed call (wrong type, missing argument) | Harmless; it gets the error back and carries on |
| `... -> denied` in the heartbeat | The gate (or you) said no: a protected path, a command outside the allowlist | Expected now and then; if every call is denied, look at the attempt's log |
| `error: unrecognized arguments: ...` after `--note '...'` | Windows PowerShell 5.1 breaks a single-quoted argument that contains double quotes when it hands it to Python | Keep the note in single quotes with **no double quotes inside**; describe a string instead (e.g. "host-1 in double quotes") |
| triage `failed at findings: every finding ... is a failing test line the log already names` | The model reported where the tests fail, not why | Normal on attempt 1; the lesson sends it to the code under test. If it blocks, the cause may really be in a test: read it, then `release` |
| `close` refused | An item has not succeeded, or the result is not committed past the baseline tag | Finish the items; commit on a branch (`git switch -c <branch>`, `git add -A`, `git commit`) |

## 7. Where things are

Everything Keel writes lives under the runs root, outside the repo:
`runs/<profile>-<repo name>/` (change it with `--runs-root`).

| Path | What |
|---|---|
| `state.json` | Every item's outcome, attempts, block and hold. Written only by Keel |
| `lessons.json` | Lessons per item (from check results and your reset notes) |
| `findings.json` | Findings and your decisions |
| `baseline/` | The baseline manifest, locked tests and their stored copies |
| `runs/<run id>/<item>-a<N>.jsonl` | One attempt's log: every model turn and tool call, redacted, output previews only |
| `runs/<run id>/<item>-a<N>-before`, `-after` | The item's files before the attempt, and what a failed attempt wrote |
| `runs/<run id>/<item>-a<N>-verify/` | Build output and coverage data from the checks |

`close` moves the whole runs root to `<root>-closed-<time>/` with a `CLOSED.json`.

**Reading the heartbeat:** `item: attempt 1 of 2 (model)` starts a fresh attempt; indented lines
are tool calls with what happened: `ok`; `error` (it ran and failed, or the tool crashed); `bad arguments`
(a malformed call, never run); `denied` (the gate or you said no); `attempt 1 failed at <check>`
names the first check that failed. Lines are built by code from ids and check names, never from
the model's text.

## 8. All commands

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
