# CLAUDE.md

## What this project is
A small, safe LLM agent framework in Python (`agentkit/`) plus one agent built on it
(`profiles/migration/`). The first agent migrates a throwaway Java/Maven repo (`sandbox/`)
from a deprecated API to a new one, class by class. This is a learning project that must be
able to grow into production, so structure and safety matter more than speed.

I (the user) want to understand and audit every safety-relevant line. You propose, I approve.

## Layout
- `agentkit/`: generic kernel. Never mention Maven, Java, classes or migration here.
- `profiles/migration/`: everything specific to the migration agent (policy, checks, plan, prompts).
- `sandbox/`: throwaway Java repo with git tag `baseline`. Never move that tag. Never edit its locked tests.
- `tests/`: tests for the kernel and for the profile.
- `main.py`: CLI entry point. `DESIGN.md`: one short paragraph per decision.

Generic vs special rule: generic parts are mechanisms, special parts are rules and data fed
into them. Test for every file: "would a read-only CI-failure triager use this unchanged?"
Yes means `agentkit/`. Mentions mvn, a class name or the plan means a profile.
The kernel takes one `AgentProfile` object; a new agent is a new profile, not kernel changes.

## Design rules (non-negotiable)
1. The model proposes; code decides. No safeguard may rely on the system prompt.
2. Every tool call gets exactly one tool result, even rejected or failed ones. `execute()` never raises.
3. The permission gate returns allow | ask | deny and never reads or runs anything. Fail closed:
   unknown tool = deny; no human present = ask becomes deny. Allowlist, not denylist.
4. Commands are lists run with `shell=False`. Never build a shell string. Match full command
   shapes, never prefixes. Resolve executables with `shutil.which` (mvn is mvn.cmd on Windows).
5. All file tools go through ONE `classify_path()`: realpath first; secret patterns before the
   workspace check; workspace prefix check with a trailing separator.
6. Output handling: cap bytes while reading, add a timeout, keep head and tail, save full output
   to a file and return a pointer, then redact. Redact before anything is appended to messages
   and before anything is logged.
7. Only our code writes status and state files. The agent returns structured results; code
   validates them. The agent never marks anything done.
8. "Done" is decided by code running checks against the baseline tag, in order, stopping at the
   first failure: diff scope, old API gone and new API present, offline build and tests green,
   locked behavior tests unchanged with test count not lower, coverage not lower.
   Call sites may change in tests; assertions may not. Never diff against the agent's own history.
9. Outcomes are separate: success, failed, blocked, denied. A blocked item stores reason, owner,
   a checkable release_condition command, a resume point, attempts, bounce cap, and an
   expiring hold (hold_until, held_by).
10. Credentials never exist where untrusted code runs. Resolve dependencies in a trusted step
    (settings file outside the repo, mirror only, no project tests); build and test offline with
    no network and no settings.xml. The repo's pom.xml and .mvn are untrusted input.
11. Findings (problems outside the plan) are structured, unverified records: file, line, category
    from a fixed list, length-capped description, log pointer. Rendered as plain text, capped per
    run. Later runs read only the structured fields. The agent never fixes out-of-scope problems.
    A human verifies findings through a CLI command, never by asking the agent.
12. Never use real company code or real credentials anywhere in this project.

## Model policy (PoC)
- Automatic model selection is OFF. One fixed small, inexpensive model for every step.
- Model name comes from the env var `AGENT_MODEL`. Never hardcode a model name except as a
  documented example in the README.
- The seam exists for production: `agentkit/router.py` defines `ModelRouter.choose(step_kind,
  context)`; the PoC uses `StaticRouter`. A table router and "escalate after the stuck detector
  fires" are later work, not built now.
- A router is code, not a model. If an LLM ever proposes a model, code validates it against an
  allowed-model list and a budget. Route only at natural boundaries (the start of a fresh
  per-class loop), never mid-conversation, because switching models loses the prompt cache.
- Verify steps use no LLM at all.

## Commands
- Run the agent: `python main.py --profile migration --repo ./sandbox --task-file ./sandbox/PLAN.md [--unattended]`
- Tests: `python -m unittest` (or pytest). Java baseline: `cd sandbox && mvn -o test` (11 tests green).
- `--unattended` turns every "ask" into "deny". Exit code reflects the RunResult status.

## Environment
- Python 3.10+, standard library only until the real LLM adapter (M7).
- Must run from a terminal and from an IDE. Windows: use `pathlib` and `os.path.realpath`; skip
  the chmod-based permission test on Windows and when running as root.
- The API key is read only from the environment or a git-ignored `.env`. Never write it to a
  file or a log. Never commit it.

## Working agreement
- Before writing code for the gate (M2), stuck-loop detection (M4) and verify-before-done (M5),
  show me the design (inputs, outputs, edge cases, tests) and wait for my approval.
- Tests first, then code. Run the full suite after every change and show me the result.
- Work one milestone at a time and stop after each with test results.
- Small commits with clear messages. Never edit a test just to make it pass; if a test seems
  wrong, tell me why.
- Do not install packages, use the network, or touch anything outside this folder without asking.
- `traps/TRAPS.md` (deliberately outside the sandbox) is for you and me when writing tests. The runtime agent must never receive
  it: it must not appear in any prompt, tool result, or file the agent can read.
- If something is ambiguous, ask one question instead of guessing.
- Do not over-build: design the seams now (profile object, Verifier interface, policy as data),
  keep first implementations concrete, and let a second profile prove the kernel is generic.

## Do not
- Put policy or safety rules only in a prompt.
- Add a shell string, `shell=True`, or prefix matching anywhere.
- Let the agent write state, status, or finding verification.
- Log or append unredacted tool output.
- Put migration-specific logic in `agentkit/`.
