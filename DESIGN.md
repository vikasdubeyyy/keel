# Design decisions

One short paragraph per decision. Newest at the bottom.

**Sandbox is its own git repo.** `sandbox/` has its own `.git` and the `baseline` tag; the outer
repo ignores it. Done-checks diff against `baseline` inside the sandbox, so the agent's history
and ours never mix. Maven plugin versions are pinned in `pom.xml` to versions already in the
local repository, so `mvn -o test` runs fully offline. The baseline has 11 tests: the spec's
PriceFormatter cases (1.5 and 10.0) are one test with two assertions, which gives the stated 11.

**TRAPS.md lives outside the sandbox.** It is at `traps/TRAPS.md`, so the path policy reports
it as `outside`, and a listing of the workspace never reveals that it exists (a `[protected]`
label would still invite probing). The migration policy also lists `TRAPS.md` under no_read in
case a copy ever lands in the sandbox.

**Tools never raise and never check policy.** `read_file` and `list_dir` turn every failure into
a `ToolResult(is_error=True)`. Policy lives in one place (the gate), which runs before the tool.
`execute()` wraps everything in a catch-all that names only the exception type, because
exception messages can carry paths or secrets.

**read_file decodes after truncating.** It opens once in binary, sizes from `fstat` on the
handle, reads at most `max_bytes`, then decodes with an incremental UTF-8 decoder so a cut inside
a character is held back and the next offset starts on a character boundary. If the page is
smaller than one character (`max_bytes` < 4), it reads up to 3 extra bytes; that is the only
case where a page exceeds `max_bytes`. Invalid bytes are replaced and counted; a literal U+FFFD
in the file is not counted. A NUL byte means binary: error, no content shown.

**list_dir uses a bounded heap.** `heapq.nsmallest` over a lazy `os.scandir` keeps memory at
`max_entries` regardless of directory size and gives deterministic alphabetical output.
Symlinks (and Windows junctions) are shown as `[symlink]` and never followed.

**search_text redacts before it matches.** It finds a literal text in a file or folder, so an agent
does not spend its tool calls listing folders. Every file goes through the kernel's `mark` (the
same classify_path) before it is opened; links are not followed. The whole file is redacted first,
then matched and cut: cutting first could leave a piece of a secret that no pattern recognises, and
matching first would let the model confirm a guessed secret. If redaction changes a file's line
count, the file is left out and counted, because its line numbers would be wrong. Literal text
only: a regex from the model can take exponential time. The caps on matches, file size, files and
time are all reported in the note. `Tool.needs_redact` asks the kernel for the profile's redactor;
the gate is unchanged. It is opt-in (`SEARCH_TOOLS`): triage uses it, migration does not.

**Caps never trigger an extra LLM call, and every call is paired.** The loop counts model turns
and tool executions separately. If the tool-call cap is hit in the middle of a reply, the
remaining calls in that reply get a "not executed" error result so pairing holds, and the run
stops. If the LLM raises, the run ends with status `error`, a `run_end` log line, and a message
naming only the exception type.

**Messages are provider-neutral dicts.** `user`, `assistant` (with `tool_calls`), and `tool`
(with `tool_call_id`, `is_error`). Notes are appended to tool content as `[note] ...`. The M7
adapter maps this to the Anthropic format. `RunResult` also carries `messages` (not in the
original spec) so tests and the IDE demo can inspect the full transcript.

**The log stores fingerprints, not content.** Each iteration line has a message count and short
sha1 of what the model saw, a 300-char preview of the reply and each tool result, lengths,
timings, and token counts. Text passes through `redact()` before logging (identity until M3).

**AgentProfile grows with milestones.** M1 has `name`, `system_prompt`, `tools`, `limits`.
`path_policy`, `command_policy`, `verifier`, `planner` and `router` are added by the milestones
that introduce them, so no field exists before something uses it.

**The gate is pure; preflight touches the filesystem.** `execute()` runs validate -> preflight
(`classify_path`, `commands.resolve`) -> `check_permission` -> approve -> tool. Only preflight
reads the filesystem (realpath, which). The gate is a pure function of verdicts, so it is
tested as a decision table. The tool then runs on the resolved real path and resolved argv,
never on the model's string. Residual risk: a symlink planted inside the workspace between
check and open. Nothing the agent can do creates one in M2; revisit at M3, when untrusted build
code runs in the workspace (full fix: the container).

**classify_path order and normalisation.** Malformed input is rejected first (non-string, NUL,
UNC and device paths, NTFS streams, drive-relative `C:foo`, reserved device names, segments
ending in '.' or ' '). Relative paths join the first root, never the CWD; `~` and `$VAR` are
literal. Then realpath, secrets, workspace (prefix with trailing separator), protected globs.
Glob matching is per segment and case-insensitive on every OS (deny more, never less); `**`
matches zero or more segments, so `.git/**` covers `.git` itself but not `.github`.

**Tools declare their access.** `Tool.access` is read, list, write or command; undeclared means
always denied. `list_dir` gets a `mark` callback injected by the kernel (not in the schema, so
the model cannot pass it) that labels children `[protected]` using the same classify_path.

**Commands: exact shapes, never-list first, trusted executables.** argv must be a list (a
string is rejected outright). Never-list tokens (also as `token=value`) and executables (any of
.exe/.cmd/.bat/.com/.ps1) beat the allowlist. argv[0] must be a bare name; it resolves to a
pinned path or `shutil.which`, and is denied if it resolves inside the workspace. Unlisted
commands follow `on_unlisted_command` (deny by default; migration uses ask).

**Ask needs a human, and an exact yes.** With `interactive=False` (the default) the gate turns
ask into deny and the approver is never called. The approver must return exactly `True`; any
other value, EOF or exception is a no. One approval covers one call.

**Policy is JSON, loaded strictly.** `profiles/migration/policy.json` (stdlib only, so no YAML).
Unknown keys or wrong types fail at startup. The mvn path comes from `KEEL_MVN`, which must be
absolute; unset means `shutil.which`.

**Command output: capture, redact all, save, then cut.** `output.capture` reads the merged
stdout/stderr in a thread, keeps at most `output_max_bytes` in memory, and kills the process
tree as soon as the cap is passed or the timeout expires (Windows: `taskkill /T /F`; POSIX: a new
session and `killpg`). stdin is closed. Raw output never touches disk: the whole capture is
redacted first, the redacted text is saved to `runs/<run_id>/outputs/` when it is longer than
head + tail, and only then is it cut. Cutting after redaction means a secret can never be split
at the cut and survive in half. The saved file is outside the workspace, so the agent cannot
read it; the pointer is for humans. A non-zero exit, timeout or overflow is an error result.

**Child processes get an environment allowlist.** Only OS essentials (PATH, SYSTEMROOT, TEMP,
...) pass through; HOME/USERPROFILE, API keys and cloud credentials do not. Profiles may add
names, but a secret-looking name (KEY, TOKEN, SECRET, PASSW, CREDENTIAL, AUTH) is refused at
policy construction and filtered again when the environment is built. The working directory is
always the first workspace root, never model-chosen. Command tools receive a kernel-built
`ctx` argument (cwd, env, limits, output dir, redactor) that is not in their schema.

**Redaction is broad and has one exit point.** Default patterns cover private-key blocks
(including truncated ones), AWS/GitHub/Slack/`sk-` keys, JWTs, bearer tokens, URL credentials,
XML credential tags (as in build settings files) and key=value pairs with secret-like keys, plus
the literal values of secret-named variables in our own environment. Profiles add regexes via
`redact_patterns`. Every tool result, including errors that echo model input, is redacted in
`execute_with_decision`; log previews, approval summaries and the run_end text are redacted too.

**Stuck detection is code, keyed on action + error fingerprint.** After every executed call the
loop calls `StuckDetector.observe` (no LLM). An action key comes from the profile's `normalize`
(default: tool + sorted JSON args); the error fingerprint is a short sha1 of the profile's
`extract` of the result text after blanking out timestamps, durations, UUIDs and hex ids, so the
same error hashes the same from run to run. Four rules, thresholds in `Limits`: repeat (same
action, same fingerprint, 3; reset by that action succeeding or failing with a new error, since
a new error is progress; other tools' successes do not reset it), consecutive errors (8),
total errors (15), identical success (same action and result 4 times, for re-reading loops).
Denials, bad arguments and unknown tools count as failures. At threshold minus one the result
gets a warning note; that only helps the model, the stop is decided by code. On a signal the
rest of the reply is answered "not executed", status becomes `stopped_stuck`, and the rule is
logged in `run_end`. A detector exception ends the run with status `error` (fail closed).

**Maven normalisation lives in the profile.** `profiles/migration/maven.py` reduces `run_command`
argv to the executable base name plus goals (flags dropped), so `mvn -o -q test` and
`mvn -e -o test` are the same action, and fingerprints only the `[ERROR]`, test-summary and
exit-status lines, with Maven's `Total time`, `Finished at` and `Time elapsed` scrubbed.

**Writes are allowed per item, never by default.** `PathPolicy.write_allow` is a list of
workspace globs; `None` means no writes at all. `write_file` and `edit_file` go through the same
`classify_path()`, write atomically (temp file and rename) and are capped by
`Limits.write_max_bytes`. `edit_file` replaces exactly one occurrence. The migration profile also
puts `pom.xml`, `.mvn/**`, `PLAN.md` and `.gitignore` in `no_write`, so they are protected even
when an item's scope is wrong.

**Code appends build arguments the model cannot remove.** `CommandPolicy.forced_args` is appended
after the shape match. For `mvn` it is `-s <empty> -gs <empty>`, pointing at
`profiles/migration/maven-settings-empty.xml`, so `~/.m2/settings.xml` (rule 10) is never read by
an agent build. Forced arguments are checked against a safe-character pattern because `mvn` is a
`.cmd` file on Windows.

**The verifier is a kernel mechanism; the checks are profile data.** `agentkit/verify.py` runs
an ordered list of checks chosen by the profile for each item and stops at the first failure.
It fails closed: no checks, a check that raises, or a non-bool result all mean "not verified".
Summaries are redacted and length-capped. `decide_outcome` is the only place a run becomes
`success`. The agent's final text is never read, and verification only runs if the loop ended
with status `done`. Verify steps run code-chosen commands through the same capture code as
`run_command` (env allowlist, caps, timeout, tree kill), not through the gate.

**The baseline is recorded once, by a human, outside the workspace.** `baseline.record_baseline`
requires HEAD to equal the `baseline` tag and a clean tree. It builds on a temporary copy and
writes `manifest.json` (LF-normalised file hashes, test-file copies, test count, coverage) to a
store outside the agent's roots. It refuses to overwrite. At verify time nothing reads `.git` or
the tag, because untrusted test code runs during the build and could rewrite them. `lock_test`
(pin a reviewed characterization test) and `accept_files` (finished items stop counting as
out-of-scope changes) are human-only functions; the agent has no tool for either.

**Migration checks, in rule-8 order.** 1) Diff scope: every changed file matches the item's
`write_allow`; build and task files are always forbidden; a characterize item may not touch
`src/main`; "nothing changed" fails. 2) API: old markers gone and new markers present in the
class, ignoring comments and string literals. 3) Build and tests: offline `mvn clean test` with
empty settings and the JaCoCo agent on the command line (no pom change); no failures, errors or
skips; test count at least the baseline plus locked tests; any tracked file changed during the
build fails the check. 4) Locked tests: byte-identical to the stored copy, except call-site files,
which must equal the stored copy after the item's regex rewrites, compared ignoring whitespace
and import order but with string literals verbatim; no `@Disabled`; static and run test counts
not lower. 5) Coverage.

**Coverage not lower means uncovered lines not higher.** For the item's class and for the whole
project, JaCoCo's missed-line count must not rise. A percentage was rejected: a correct migration
often shortens covered code (NotificationSender 6/8 to 4/6), which lowers the percentage without
adding untested code. The percentage is shown in the summary for information only. Known gaps:
deleting untested code passes (a percentage would allow it too), swapping one untested line for
another passes, and splitting one uncovered statement across two lines fails. Malformed or
missing coverage data fails.

**JaCoCo 0.8.14, not 0.8.12.** The local JDK is 25, which needs 0.8.14. The jars were downloaded
once (approved), checked against their published SHA-1, and are found through `KEEL_JACOCO_AGENT`
/ `KEEL_JACOCO_CLI` or `~/.m2`. The slow scenario tests run on a temporary clone of the sandbox
and skip when mvn, java or the jars are missing (set `KEEL_MVN` when Maven is not on PATH).

**Residual risk: characterization tests are untrusted code.** They run in the build with the
same rights as the build. The tamper snapshot catches changes to tracked files, but not effects
outside the workspace. A human reviews a characterization test before `lock_test`.

**One fresh loop per plan item; the runner is the only writer.** `agentkit/runner.py` walks the
profile's plan in order. Each attempt gets new messages, a model from `router.choose()` (called
only at the start of the loop), the item's own write scope, and only code-written lessons and
structured findings. `state.json`, `lessons.json` and `findings.json` live under
`runs/<profile>-<repo>/`, which the runner refuses to place inside the workspace. All three are
written atomically and validated on every load and save; a bad file stops the run and is never
reset.

**Outcomes are decided by code.** Success: the loop ended `done` and the verifier passed; then
`on_success` (migration: `accept_files`) runs, and if it raises the item fails. Denied:
verification failed and at least one call was refused only because no human approved it (the
gate's `missed_approval` flag); it is not retried in the same run. Failed: everything else,
retried in a fresh loop up to `Limits.max_attempts`, then blocked for a human. Path or command
denials count as failed, because they are the agent misbehaving.

**Failed attempts are rolled back from the runner's own snapshot.** Before each attempt the
runner copies the files that match the item's write scope; after any outcome except success it
restores them and deletes files the attempt created. It does not use git. Files outside the scope
are not touched, because the agent could not write them; build-time tampering is the verifier's job.

**Blocks are structured and released by code or a human.** A block record holds the reason,
owner, a structured `release_condition`, the CLI command that checks it, a resume point,
attempts, bounces and a bounce cap. Code never runs a stored command string. Each run re-checks
the condition with profile code; a failed re-check is a bounce, and at the cap only
`python main.py release <item>` frees the item. Release resets attempts. A hold (`held_by`,
`hold_until`, `Limits.hold_seconds`) stops a second runner working on the same item; an expired
hold can be taken over. A precondition that raises blocks the item for a human.

**Lessons come from code, never from the model.** A lesson is the Outcome reason: the failed
check and its redacted summary, or the run status. It is cleaned of control characters, capped at
300 characters, at most 5 per item, and goes only into that item's next attempt. The model's text
can carry instructions copied from files, so it is never stored.

**Findings use a `record` access kind.** `report_finding` touches nothing outside our process: it
adds to a per-run sink. The gate allows `record` only when the profile sets `allow_record` and the
named file passes `classify_path(read)`. Category comes from a fixed list; descriptions are
redacted, stripped of control and bidi characters, and capped; 5 per run; duplicates ignored.
Later prompts see only file, line, category and status. Only `main.py findings verify|reject`
changes status; `findings list` escapes control characters so text cannot fake output lines.

**The plan is data the agent cannot reach.** `profiles/migration/plan.json` is written by a human
and kept in our repo. Its loader requires exact keys, exact paths under `src/` (no globs, no
`..`), call sites inside the write scope, regexes that compile, and dependencies on earlier items.
It also refuses protected files; that check is redundant today, because the `src/`-only rule
catches them first. Each class has a characterize item and a migrate item. The migrate item
depends on the characterize item and is blocked until a human locks the characterization test.

**The CLI is the human's interface.** `main.py` runs the plan (exit codes: 0 all success, 1
failed, 3 blocked or waiting, 4 denied, 5 provider unavailable, 2 usage), shows status, records the baseline, locks tests,
lists and decides findings, and checks or releases blocks. The `--task-file` must pass the agent's
own read policy, so `traps/TRAPS.md` can never be passed in. Until M7 there is no model adapter,
and `run` exits with code 2.

**The model adapter is thin and fails closed.** `agentkit/llm_anthropic.py` turns our messages
into Messages API calls and back. The model name comes from the router (`AGENT_MODEL`); the
adapter names no model. Tool results from one reply go back in a single user message, in call
order, and the translation refuses to send a conversation where any tool call lacks its result.
The assistant's raw content blocks (including thinking blocks) are replayed unchanged, because
current models reject or drop edited history. Only `end_turn`, `tool_use` and `stop_sequence`
are accepted; a refusal, `max_tokens` (a tool call may be truncated), `pause_turn` or an unknown
stop reason raises, so the loop ends with status `error` and nothing from that reply runs.
Server-side model fallback is not enabled: switching models is a router decision made by code.
The SDK is imported only inside `make_client`, so the rest of the kernel stays stdlib-only.

**The API key lives only in the SDK client.** `load_api_key` reads `ANTHROPIC_API_KEY` from the
environment, or else that one variable from the git-ignored `.env`. The key is passed straight to
the client, never stored on the adapter (its `repr` shows only the model), never written or
logged, and never in a child process (the command env allowlist). `run` also adds the exact key to
the profile's redaction patterns, in case a key with no known shape turns up in output. Without a
key, `run` exits 2 before any call.

**Spend guard: a per-run token budget.** `Limits.token_budget` (default 1,000,000) counts input
tokens including cache reads and writes, plus output tokens, as reported by the model. When a reply
reaches the budget, its tool calls are still answered (pairing holds), then the run stops with
status `stopped_budget` and no further model call. A reply with unreadable token counts counts as
an exhausted budget. In a plan run the budget applies per attempt, so the worst case for one item
is `max_attempts` times the budget.

**The live test is off by default.** `tests/test_live_anthropic.py` makes one small real call
through the loop and gate on a temp folder. It runs only with `KEEL_LIVE_TEST=1`, `AGENT_MODEL`
and a key, because it costs money.

**M8: a second profile shows the kernel is generic, with two seams fixed.** `profiles/triage/`
is a read-only CI-failure triager built only from kernel parts:
- **Tools:** `read_file`, `list_dir`, `search_text` (added later) and `report_finding`. No write tools, no command policy, and
  a path policy with no write scope.
- **Read roots:** the repo, plus the CI log's folder when the log is outside the repo.
- **Plan:** one item per log, with an id taken from the log's content hash, so the same log is
  never triaged twice.
- **Done, decided by code:** at least one finding, and every finding names an existing line in an
  existing file of the repo.
- **Missing log:** a structured block with a checkable release condition.

The gate, loop, runner, state, lessons, findings store, router and model adapter are unchanged
except for the two seams below.

**Kernel finding 1: verify could not see the attempt's structured output.** `Workflow.verify`
took `(item, output_dir)`. That was enough for migration, whose result is files on disk, but
triage's result is its findings. It now takes `(item, output_dir, findings)`, where the findings
are copies of what the sink accepted in that attempt. Migration ignores them. The split was
wrong: verify should see everything the attempt produced, not only the filesystem.

**Kernel finding 2: `RunPaths.baseline` was a migration concept in the kernel.** It is now
`RunPaths.store(name)`, a plain folder under the runs root (names with separators or `..` are
refused). The migration profile asks for `store("baseline")`. The CLI's profile builders now take
the task file path instead of prose, and each profile decides how to use it: migration passes
PLAN.md through the agent's read policy, and triage hands the log to the agent's read tools
without reading it into the prompt. That change is in `main.py`, not the kernel.

**Known limitation: findings are stored relative to the first root.** The sink refuses a finding
whose file is in a second root (for triage, the log folder), with "inside the workspace". Triage
wants repo locations, so this is acceptable now. A profile that needs findings in several roots
needs the sink to store a root label with each path.

## After the first real run

The first supervised run with a real model showed three gaps. None of them was a model failure
that a better prompt would fix, so each fix is code.

**Workspace pre-check before every attempt.** IntelliJ opened the sandbox during a run and wrote
`.idea/`. Two items then failed `diff_scope` on files the agent never touched, used up both
attempts, and ended blocked with a misleading reason. `Workflow.workspace_check(item)` now runs
before each attempt. A `Block` stops the item for a human without spending an attempt or a model
call; a check that raises also blocks for a human. Migration's check is "files changed against
the reference, minus this item's write scope". Its release condition `workspace_clean` is
checkable, so the item resumes by itself once the folder is gone.

**Characterization tests may use only the public API (`test_shape`).** Two characterization tests
read the private `client` field by reflection and cast it to `OldClient`. They passed every check,
but would fail after a correct migration, so they could never be locked. A new check runs second
for characterize items. It strips comments and strings, removes the item's `test_allow` patterns,
then fails on any `test_forbid` token (reflection calls, `java.lang.reflect`, `OldClient`,
`com.sandbox.legacy`). Both lists are plan data. Only OrderService allows the old API: its public
constructor takes an `OldClient`, and the allowed shape is exactly the one the migrate item's
rewrite maps later, so anything else would also break `locked_tests` then. Each match is replaced
by a space, so removing it cannot join two halves of a token. The prompt says "public API only"
too, but the check does not depend on it.

**Human reset (`reset <item> --note`).** A human who rejects a "successful" item needs a way back.
The kernel refuses an unknown item, an empty note, an item under a live hold, and an item whose
dependants already succeeded. It calls the profile's `reset` hook, which puts the files back or
refuses with ValueError, and only then sets the record to pending and stores the note as a lesson
("Human review: ..."). A profile with a write scope and no reset hook cannot reset. Migration's
hook checks every file before changing any: it deletes files that are not in the baseline, restores
baseline tests from the stored copies, and leaves unchanged files alone. It refuses locked tests,
and production files that differ from the baseline, because there is no trusted copy of those
(the repo's `.git` is untrusted). Then it removes the files from `accepted`.


**Seeing what a run does.** The third real run showed four gaps, all about visibility.
- *Progress.* The runner printed nothing until the end, so a run of several minutes looked frozen.
  `run_plan(progress=...)` now reports each attempt's start (with the chosen model), its outcome and
  failed check, and every new block. Lines are built from ids, counts, check names and block reasons,
  never from model text. They are redacted with the profile's patterns and cleaned of control
  characters. A broken callback never stops the run.
- *A failed attempt's files.* Rollback threw away what the agent wrote, and the log keeps only the
  first 300 characters of tool arguments, so nobody could see why a test failed `test_shape`. Before
  rolling back, the runner now copies the item's scope to `runs/<id>/<item>-aN-after/`. The copy is for
  humans; the runner never reads it back.
- *Missing build tools.* Without Maven, every attempt failed `build_and_tests` and used up attempts on
  a fault the agent cannot fix. The migration precondition now resolves the build tools the same way
  the build check does, and blocks with the checkable condition `build_tools` before any model call.
- *A useful `test_shape` failure.* It said only "uses OldClient". It now gives line numbers and
  tokens (never the agent's code, because the summary becomes a lesson in later prompts) plus the
  item's `test_allow_hint`, a one-line description of the one allowed old-API use, which is also in
  the task text. To keep line numbers right, `strip_java` now keeps the newlines of the comments and
  text blocks it removes, and so does the removal of allowed patterns.

**Bug found by the fifth real run: an accepted, locked call site could never change.** The normal
flow is: a characterize item succeeds, so its test is *accepted*; a human *locks* it; the migrate
item then rewrites its call sites. `locked_tests` applied the "accepted files must not change" rule
before the call-site rule, so the mapped rewrite was always rejected, and a correct OrderService
migration failed twice. A call site of the current item is now always compared with its stored copy
plus the mapped rewrites (assertions still may not change). Every other accepted file must still
match its accepted hash exactly. Tests cover both rules, and a mutation check confirms each is needed.

**Plan gap found by the fresh run: an unmappable construction.** The fresh run's OrderService
characterization test had `new OrderService(null, "host-1")`. It has no `OldClient`, so `test_shape`
passed it, but no rewrite maps it to the one-argument constructor, so OrderService-migrate could never
pass `locked_tests`. OrderService-characterize now also forbids `new OrderService` and
`OrderService::new`. The allowed form is removed before the scan, so any other construction fails
`test_shape` at characterize time, not two items later. A lock given in error can now be taken back
with `unlock <item>` (human-only; refused once a migrate item relying on that lock has succeeded).

## Usability

The real runs showed that the human spent more time working around the tool than deciding. The
changes below are all in the CLI or are read-only hooks; the gate, the checks and what the agent
sees are unchanged.

- **Short run.** `PLAN.md` in the repo is the default task file and `keel.cmd` forwards to
  `main.py`, so `.\keel` runs the migration.
- **Next steps.** `next_steps(profile, paths)` in the kernel turns stored state into numbered
  instructions: release or reset for human blocks (with the folder of the last attempt's files),
  re-checks that stopped, unverified findings, "run again", "all done". Profiles explain their own
  block conditions through `Workflow.hint`. Printed after every run and by `status`.
  `Workflow.success_hint` covers steps still open after a success: a characterization test that
  passed but is not locked is listed ("review, then lock or reset") even before a migrate item
  blocks on it, in the same words as that block's hint so it shows once. Printed `--note` examples
  use single quotes, because PowerShell drops embedded double quotes.
- **Printed commands repeat this invocation's flags.** The first real triage run printed
  `python main.py findings list`, which shows the migration's findings. `command_prefix(args)` in
  the CLI rebuilds `--profile`, `--repo`, `--task-file` and `--runs-root` when they differ from
  the defaults (PowerShell-safe single quotes), and every printed command uses it. The kernel's
  texts keep the plain `python main.py`; the CLI swaps it in, so the kernel knows no flags.
- **Heartbeat paths are short.** Models pass absolute paths; a path inside a root is shown relative
  to it. Display only: string work on the model's argument, no file access, still cleaned and capped.
- **doctor.** Generic checks (model, API key present, SDK) plus `Workflow.checks` from the profile
  (migration: build tools, baseline, foreign workspace changes; triage: the CI log). `run` runs the
  same checks first and stops before any model call. The key's value is never printed.
- **review / lock / unlock by item.** `review` lists passed but unlocked characterization tests with
  their test count and test-shape result. `lock` and `unlock` take an item id.
- **Heartbeat.** `run_task(on_tool=...)` reports each tool call (tool, path or argv, ok/error/denied).
  These are model-chosen arguments, so the runner redacts, cleans and caps them; the model's prose
  is still never shown.
- **status** is a table in plan order: Done, Needs you, Runs next, Waiting.
- **start-over** archives the runs folder, resets the repo to the baseline tag and records a new
  baseline, after listing what it discards and a typed `y`. Refused if HEAD moved past the tag.
- **Settings in .env.** Only `AGENT_MODEL` and the `KEEL_*` tool paths are read from `.env` by the
  CLI; the environment wins. The API key stays with the adapter's loader and never enters the
  process environment, so child processes cannot inherit it.

**Security fix found while building start-over: git runs programs named in a repo's config.** The
sandbox's `.git` is untrusted (build-time test code can rewrite it), and `core.fsmonitor`, filter
drivers, aliases and includes all name programs git will run. `baseline record` already called
`git status` there. Every git call now first checks `.git/config` against an allowlist (basic
`core.*` keys, `remote.*.url/fetch`, `branch.*.remote/merge`) and refuses `commondir` and
`config.worktree` redirects.

**LLM vendor seam: the kernel never names a vendor.** The loop talks only to the `LLM` protocol
(system prompt, neutral messages, neutral tool schemas -> `LLMReply`). `agentkit/llm.py` picks the
adapter: `KEEL_LLM` names a backend from a fixed list (default `anthropic`); unknown names fail
closed and the setting is never imported or used as a path. A backend owns its setup checks (shown
by `doctor`, never a secret value) and its secrets: `connect()` returns the model factory and the
strings the CLI must redact. Every adapter passes one contract test (text, tool calls, a round trip
through the loop, and an unreadable token count reported as None, never 0, so the budget fails
closed; the Anthropic adapter used to count missing usage as 0). `LLMReply.raw` is read back only by
the adapter that wrote it; models change only at the start of an attempt, so one adapter owns a
conversation. A new vendor (e.g. a local Ollama model) is one module plus one contract subclass.

**Ollama adapter: a local model, loopback only.** `KEEL_LLM=ollama` talks to Ollama's `/api/chat`
with the standard library. The request carries repo content, so `KEEL_OLLAMA_URL` must be
localhost, 127.0.0.1 or [::1] with no user info or path; environment proxies are ignored and
redirects refused, so nothing can route it to another host. No key exists, so nothing is redacted
for it. Replies are size-capped; an error, an unfinished reply or any stop other than "stop"
(e.g. "length", a cut-off tool call) is an LLMError. Ollama sends no tool-call ids, so the adapter
makes unique ones; string arguments are parsed, and anything that is not an object reaches
`validate_args` and is refused there. Missing token counts are None, so the budget fails closed;
if a local server omits counts, runs stop on the budget rather than run unmetered. `doctor` asks
the server for its model list (read-only) and says `ollama pull <model>` when it is missing.
Ollama's default context can be 4096 tokens and it cuts longer prompts silently, so the adapter
sends `num_ctx` (`KEEL_OLLAMA_CTX`, default 16384) and treats a prompt that filled the window as
cut off (LLMError), rather than letting the model act on a task it only partly saw.

**Groq adapter: hosted, free tier, address fixed in code.** `KEEL_LLM=groq` uses
`agentkit/llm_openai_compat.py`, a stdlib OpenAI-compatible adapter; `llm_groq.py` fixes the
address (`https://api.groq.com/openai/v1`) and key name (`GROQ_API_KEY`). The address is code, not
a setting, because the request carries repo content and the key: no setting can send them elsewhere.
https only, certificate checks on, environment proxies ignored, redirects refused (the
Authorization header must not follow one), replies capped at 4 MB, 120 s timeout. Only
`finish_reason` stop / tool_calls is accepted; "length" or a filter means nothing runs. HTTP 429/503
are retried 3 times, waiting Retry-After capped at 60 s; other errors are not retried. The key is
read like the Anthropic key, never shown by `doctor`, and returned for redaction. Another provider
is a three-line module.

**LLM errors: show our own reasons, retry transient faults.** Each adapter's `LLMError` subclasses
the kernel's `LLMCallError`, meaning "worded by us on purpose". For those the loop shows the reason
(redacted, one line, capped) in the result, the run log and the heartbeat; any other exception is
shown by type name only, because library text can carry anything, and if redaction itself fails the
type name is shown instead. The reason is not put in the item's outcome or lessons, so it never
reaches the model's prompt. The OpenAI-compatible adapter retries HTTP 500/502/504 and network
failures (timeout, reset, DNS) with the same cap as rate limits (3 retries); a TLS certificate
failure, a refused redirect, or any other status is not retried. Worst case is four 120 s timeouts.

**A provider failure is nobody's attempt.** Adapters raise `LLMUnavailable` (a kernel class) only for
failures they recognise as the provider's: an HTTP error status, rate limit or server fault after
retries, network or TLS failure, a refused redirect, an Ollama server error, an Anthropic SDK
connection or status error (shown by status code and class name only). The loop ends the run
`unavailable`; `decide_outcome` never verifies it; the runner rolls the workspace back as for any
failure, gives the attempt back, adds no lesson, leaves the item pending with the reason, and stops
the whole run (the provider is likely down for every item; the rest are `not_started`, exit 5).
A model-side failure (cut off, filtered, unreadable reply) and any unrecognised exception still
count, so this can only ever stop a run for a human, never retry by itself.

**Gemini: same adapter, opaque signature replayed.** `KEEL_LLM=gemini` is `llm_gemini.py`: Google's
OpenAI-compatible address and `GEMINI_API_KEY`, nothing else new. Gemini 3 attaches an opaque
`extra_content` (a thought signature) to each tool call and refuses the next request without it, so
the adapter keeps it in `LLMReply.raw` (the existing replay seam, never logged) and sends it back on
the call with the same id; only a JSON object is carried, and nothing in it is read or executed. It
goes back only to the provider that produced it. Gemini's error body is a one-item list, so the
error text reads either shape; that is how the 404 for retired models became readable.

**close: a finished run is handed over.** After the migration, `doctor` flagged the human's own F1
fix as "changed outside the agent", and `unlock` was refused because a finished migrate item relied
on the lock; the only way out was `reset`, which throws good work away. `close` (human-only, no
agent tool) archives the runs folder as `<runs>-closed-<time>/` with `CLOSED.json` (note, items,
unverified findings, the profile's facts) and never touches the repo. Refused unless every item
succeeded, nothing is held, and `Workflow.close_check` agrees; a check that raises refuses. Migration
refuses until the result is committed past the baseline tag with nothing uncommitted, so no later
`start-over` can delete it. Afterwards next steps say "No active run", and `lock`/`unlock` refuse.
Changes from then on are ordinary commits. Not chosen: `unlock --after-done`, which would keep Keel
judging a repo it has finished with and weaken what a lock means.

**The agent is told the exact call-site form the check enforces.** `locked_tests` compares a call
site with its stored copy plus the item's regex `rewrites`, exactly. PLAN.md's mapping table shows a
two-statement form, and a model that followed it failed both attempts. A migrate item with rewrites
now needs a one-line `rewrite_hint` (validated like `test_allow_hint`), and the task text adds it
with "in place, on the same line". A test applies the real rewrites to the hint's old form and
requires the result in the hint, so the hint and the check cannot drift apart.

**Reset puts a migrate item's locked call sites back from their locked copy.** A migrate item may
edit the locked characterization test it relies on (its call sites), so `reset` refused that item
outright, and the reviewer could not give it a lesson after it made the same mistake twice. Now a
locked file in `requires_locked` goes back to the stored locked copy, the lock stays, and nothing
else about the lock changes; a symlink there is replaced, never followed. Every other locked test
is still refused with the `unlock` command to run first, so a characterize item cannot wipe a test
a human locked. All files are still checked before any is changed. Not chosen: unlocking on reset,
which would drop the human's review without asking.

**The heartbeat says "bad arguments" apart from "denied".** A malformed call (wrong type, missing
argument) and a crashed tool both carry a deny decision, so the heartbeat printed `-> denied` and a
harmless model slip read like the gate stopping something. Only the printed word changed:
`bad arguments` and `error`; the decision, the log and the tool result are the same as before.
`denied` now means only that the gate or a human said no.

**Optional pacing between LLM calls (`KEEL_LLM_MIN_INTERVAL`).** Gemini's free tier answered HTTP 429
every few items. It sends no rate-limit headers to pace from, so the operator sets a minimum gap in
seconds (0 to 60, off by default). One pacer per backend connection spans every item of a run;
every request counts, retries and failures too. A bad value fails closed: doctor says FIX and the
run does not start. Not chosen: pacing from `x-ratelimit-*` headers, which only Groq sends and
which would need the transport to return headers; nor a default gap, which would slow paid tiers.
`doctor` also lost a duplicate "model" line the hosted backends added.

**Triage findings must go beyond the failing test lines.** On `labs/airport` (a planted bug in
`Flight.setDistance` breaking two tests in other packages), two runs reported only
`MilageTest.java:48` and `StatisticsTest.java:52`, the lines the log's Surefire summary already
names, and code called it done because those lines exist. The prompt already said "root cause, not
the first error line"; only code can hold that. If every finding sits on a summary entry
(`[ERROR]   FooTest.method:48`, `Run N:` and nested classes included), the attempt fails with a
lesson to read the code those tests call; one finding elsewhere is enough. Stack frames are not
counted, because a frame can be the cause (an exception thrown in production code); compile-error
locations are not summary entries either. A log without a Surefire summary, or unreadable, changes
nothing. Trade-off: a test with a genuinely wrong expected value is pushed elsewhere and blocks
after two attempts for a human to read and `release`.

**Room to read, advice after a limit, and which quota ran out.** On `labs/airport`, gemini-3.5-flash
read `Flight.java` on its 7th call and hit triage's 15-turn cap before reporting. Triage now has 25
turns and 25 tool calls, like migration. The lesson after a stop at a limit said only the status, so
the next attempt explored the same way; `decide_outcome` now adds, from code, which limit it reached
and "explore less, act on what you have found and finish sooner" (stuck and error stops are not
given this advice). Gemini's 429 said "You exceeded your current quota" and the cut hid whether a
minute's wait would help; the kind comes from `google.rpc.QuotaFailure` (`quotaId` with `PerDay` or
`PerMinute`, per-day winning, `quotaValue` shortened) and goes first in the message, for a 429 only.

**`unhold`: a dead run's hold, cleared only when code sees it is dead.** A run killed mid-attempt
(its terminal closed) cannot run its `finally`, so its hold stayed for two hours; the next run said
only "held" and next steps showed an older message. A hold now also records the process id and
machine name (optional fields, so older state files stay valid). `unhold <item>` (human-only CLI)
clears it only when that process is gone on this machine (`agentkit/process.py`: signal 0 on POSIX,
`OpenProcess`/`GetExitCodeProcess` via ctypes on Windows, never `os.kill` there because it would end
the process). Anything it cannot check fails closed: a hold without a process, another machine, an
odd pid or an error while checking all count as alive. The killed attempt stays counted, and files
it wrote stay as they are, as after an expired hold. Next steps name the run, the expiry time and
the command. Not chosen: `unhold --force`, which would let two live runs write the same item.

**One key name for every hosted backend.** `read_key` takes the provider's own variable first and
`KEEL_API_KEY` second, so a new user sets one name and an existing setup is unchanged. The specific
name wins so a generic key left over from another provider never overrides a right one. The key is
returned for redaction exactly as before, and its name still matches the secret-name pattern.
