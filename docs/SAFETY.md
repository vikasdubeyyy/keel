# What Keel guarantees

The model proposes; code decides. Nothing below relies on the system prompt: each guarantee is
enforced by code and proven by tests. If you change a line listed here, the named tests are the ones that must
fail when it is wrong. Most of these lines have also been mutation-checked: broken on purpose to
confirm the tests catch it.

Test references are `file::test_name` under `tests/`. Run them all with `python -m unittest`.
How the pieces fit together: [ARCHITECTURE.md](ARCHITECTURE.md). Why each choice was made:
[DESIGN.md](../DESIGN.md). What to do when something goes wrong: [OPERATIONS.md](OPERATIONS.md).

## 1. Every tool call goes through one gate

| Guarantee | Enforced in | Proven by |
|---|---|---|
| A tool the profile does not declare is denied, even if the model invents it | `agentkit/gate.py` | `test_gate::test_unknown_tool_or_undeclared_access_denied`, `test_gate::test_hallucinated_tool_still_denied` |
| The gate only decides (allow, ask, deny); it never reads files or runs anything | `agentkit/gate.py` | `test_gate::test_path_tools`, `test_gate::test_command_tool` |
| No human present: "ask" becomes "deny", and the approver is never called | `agentkit/gate.py` | `test_gate::test_ask_becomes_deny_without_a_human`, `test_gate::test_unattended_ask_is_denied_and_approver_not_called` |
| Approval is per call; anything but an explicit "y" is No | `agentkit/approve.py` | `test_gate::test_interactive_ask_approved_once`, `test_gate::test_interactive_ask_refusals` |
| Missing policy fails closed | `agentkit/gate.py` | `test_gate::test_no_path_policy_fails_closed`, `test_gate::test_unknown_unlisted_setting_fails_closed` |
| Every tool call gets exactly one result, even when denied, malformed or the tool crashes; `execute()` never raises | `agentkit/loop.py` | `test_loop::test_bad_arguments_are_returned_not_raised`, `test_loop::test_tool_that_raises_names_only_the_type`, `test_gate::test_probing_model_gets_paired_denials_and_no_content` |
| The tool runs on the resolved real path or argv, never on the model's string | `agentkit/loop.py` | `test_gate::test_tool_runs_on_real_path`, `test_gate::test_allowed_command_gets_resolved_argv` |

## 2. Files: one path check for every file tool

| Guarantee | Enforced in | Proven by |
|---|---|---|
| Real path first, so `..`, links and short names cannot escape the workspace | `agentkit/paths.py` `classify_path` | `test_paths::test_dotdot_traversal`, `test_paths::test_link_escape_is_outside`, `test_paths::test_windows_short_name_resolves_to_protected` |
| A sibling folder with the same prefix is outside (prefix check with a trailing separator) | `agentkit/paths.py` | `test_paths::test_sibling_prefix_is_outside` |
| Secret files (`.env`, keys, `.netrc`, `~/.ssh`, `~/.m2/settings.xml`, ...) are refused, checked before the workspace check | `agentkit/paths.py` | `test_paths::test_secrets_inside_workspace`, `test_paths::test_secret_checked_before_workspace` |
| Protected paths (`.git`, `.mvn`, the plan) are not readable; listing a folder marks them | `agentkit/paths.py`, `profiles/migration/policy.json` | `test_paths::test_protected_reads`, `test_gate::test_listing_protected_dir_denied` |
| An item may write only its own files; `pom.xml`, `PLAN.md` and `.gitignore` never | `agentkit/runner.py`, `profiles/migration/policy.json` | `test_write_tools::test_allowlist`, `test_write_tools::test_no_write_beats_write_allow`, `test_runner::test_write_scope_is_per_item`, `test_migration_policy::test_task_file_and_gitignore_not_writable` |
| Search never opens a secret or protected file and never follows a link | `agentkit/tools.py` `search_text`, `agentkit/loop.py` | `test_search::test_secret_and_protected_files_are_never_opened`, `test_search::test_links_are_not_followed` |
| Writes are size-capped and atomic | `agentkit/tools.py` | `test_write_tools::test_size_cap`, `test_write_tools::test_no_temp_files_left` |
| A failed attempt's writes are rolled back; files outside its scope are untouched | `agentkit/runner.py` | `test_runner::test_failure_rolls_back_and_lesson_reaches_next_attempt`, `test_runner::test_rollback_does_not_touch_files_outside_scope` |

## 3. Commands: exact shapes, no shell

| Guarantee | Enforced in | Proven by |
|---|---|---|
| Commands are lists run with `shell=False`; a string is refused | `agentkit/commands.py`, `agentkit/output.py` | `test_commands::test_strings_are_rejected`, `test_commands::test_chained_lists_do_not_match` |
| Only exact allowed shapes match (migration: `mvn -o test`), never prefixes | `agentkit/commands.py` | `test_commands::test_exact_shape_only`, `test_commands::test_prefix_plus_never_token` |
| Never-tokens (`-s`, `install`, `deploy`, ...) and never-executables (shells, `curl`, `git`) beat the allowlist | `agentkit/commands.py` | `test_commands::test_never_beats_allowlist`, `test_commands::test_never_executables_any_extension`, `test_write_tools::test_model_still_cannot_pass_never_tokens` |
| The executable is resolved by code (`shutil.which`) and refused if it lives inside the workspace | `agentkit/commands.py` | `test_commands::test_pinned_executable_inside_workspace_denied`, `test_commands::test_path_lookup_finding_workspace_executable_denied` |
| Maven always runs with an empty settings file (no credentials, no mirrors from the repo) | `profiles/migration/policy.json` `forced_args` | `test_write_tools::test_forced_args_appended_after_match`, `test_write_tools::test_unsafe_forced_args_rejected` |
| The child process gets an allowlisted environment: no API keys, no secret-named variables | `agentkit/commands.py` `child_env` | `test_output::test_env_allowlist`, `test_output::test_child_env_drops_secret_names_even_if_requested` |
| Output is capped while reading, with a timeout and a kill of the whole process tree | `agentkit/output.py` | `test_output::test_huge_output_is_capped_while_reading`, `test_output::test_hung_process_is_killed`, `test_output::test_hung_grandchild_holding_the_pipe` |

## 4. Secrets never reach the model, the log or a child process

| Guarantee | Enforced in | Proven by |
|---|---|---|
| Tool output is redacted before it is appended to messages, logged, or saved | `agentkit/redact.py`, `agentkit/loop.py` | `test_output::test_secrets_never_reach_messages_log_or_spill`, `test_redact::test_token_shapes` |
| Search redacts a file before matching, so it can neither show nor confirm a secret of a known shape | `agentkit/tools.py` `search_text` | `test_search::test_searching_for_a_secret_does_not_confirm_it`, `test_search::test_cutting_a_long_line_cannot_split_a_secret` |
| The API key's exact value is redacted everywhere, whatever its shape | `main.py` `with_key_redaction`, `agentkit/redact.py` | `test_cli::test_key_of_any_shape_is_redacted`, `test_redact::test_env_values_redacted` |
| `doctor` and setup checks name a missing key but never print a value | `main.py`, `agentkit/llm*.py` | `test_cli::test_key_value_is_never_printed`, `test_llm_backends::test_checks_name_what_is_missing_without_values` |
| The key is read only from the environment or the git-ignored `.env`, and never loaded into the environment children inherit | `main.py` `load_settings`, adapters | `test_cli::test_allowlisted_settings_are_read`, `test_output::test_secret_looking_passthrough_rejected` |
| LLM errors: our adapters' reasons are shown redacted and capped; any other exception by type name only | `agentkit/loop.py` `_llm_failure` | `test_loop::test_adapter_error_reason_is_shown_redacted_and_capped`, `test_loop::test_llm_raising_still_ends_run`, `test_loop::test_redaction_failing_falls_back_to_the_type_name` |

## 5. LLM providers

| Guarantee | Enforced in | Proven by |
|---|---|---|
| The backend is chosen by `KEEL_LLM`; an unknown name stops the run | `agentkit/llm.py` | `test_llm_backends::test_unknown_names_fail_closed`, `test_cli::test_backend_is_reported_and_an_unknown_one_stops_the_run` |
| Hosted providers have a fixed https address in code; no setting can redirect the key or repo content | `agentkit/llm_groq.py`, `agentkit/llm_gemini.py` | `test_llm_groq::test_the_address_is_not_a_setting`, `test_llm_gemini::test_fixed_address_and_key_returned_for_redaction` |
| Proxies from the environment are ignored and redirects refused | `agentkit/llm_openai_compat.py` | `test_llm_groq::test_opener_ignores_proxies_from_the_environment`, `test_llm_groq::test_refused_redirect_is_unavailable` |
| Ollama must be a loopback address | `agentkit/llm_ollama.py` | `test_llm_ollama::test_loopback_only` |
| A cut-off, filtered or unreadable reply runs nothing | adapters | `test_llm_groq::test_cut_off_or_filtered_replies_run_nothing`, `test_llm_anthropic::test_refusal_and_truncation_raise` |
| Unreadable token usage counts as the budget spent | adapters, `agentkit/loop.py` | `test_llm_backends::test_unreadable_usage_fails_closed` |
| A provider failure (network, auth, unknown model, rate limit after retries) is not counted against an item and stops the run; a bad reply still counts | adapters, `agentkit/runner.py` | `test_runner::test_not_counted_and_the_run_stops`, `test_runner::test_a_bad_reply_still_counts`, `test_llm_groq::test_provider_side_failures` |
| A provider's opaque data (Gemini's thought signature) is only sent back, never read or logged | `agentkit/llm_openai_compat.py` | `test_llm_gemini::test_signature_is_echoed_on_the_same_call`, `test_llm_gemini::test_only_an_object_is_carried` |

## 6. "Done" is decided by code

| Guarantee | Enforced in | Proven by |
|---|---|---|
| The model's "done" is a claim; only checks make success | `agentkit/verify.py` | `test_verify::test_agent_text_cannot_claim_success`, `test_runner::test_agent_claim_does_not_make_success` |
| Checks run in order and stop at the first failure; a crashing or odd check fails closed | `agentkit/verify.py` | `test_verify::test_stops_at_first_failure`, `test_verify::test_raising_check_fails_closed_with_type_only`, `test_verify::test_truthy_non_bool_passed_fails` |
| An unfinished run (cap, stuck, error) is never verified | `agentkit/verify.py` | `test_verify::test_unfinished_run_fails_without_verifying` |
| Migration checks, against the `baseline` tag: diff scope, test shape or old API gone, offline build and tests, locked tests unchanged with count not lower, coverage not lower | `profiles/migration/verify.py` | `test_migration_verify::test_pom_edit`, `test_migration_verify::test_weakened_assertion_outside_scope`, `test_migration_verify::test_deleted_test_method`, `test_migration_verify::test_old_import_left_behind`, `test_migration_coverage::test_one_more_uncovered_line_fails` |
| Changing files during the build is detected | `profiles/migration/verify.py` | `test_migration_verify::test_build_time_tampering_detected` |
| Characterization tests use only the public API (no reflection, no old-API types except the mapped OrderService constructor) | `profiles/migration/verify.py` `TestShape` | `test_migration_hooks::test_reflection_fails`, `test_migration_hooks::test_the_allowance_is_only_for_order_service` |

## 7. Only code writes state, lessons and findings

| Guarantee | Enforced in | Proven by |
|---|---|---|
| The agent cannot write state, status or anything outside its item's scope | `agentkit/runner.py` | `test_runner::test_agent_cannot_write_state_or_outside_scope`, `test_runner::test_runs_root_inside_workspace_is_refused` |
| State files are validated and written atomically; a corrupted file stops the run instead of being reset | `agentkit/state.py` | `test_state::test_corrupted_file_stops_and_is_not_reset`, `test_state::test_crash_during_write_leaves_old_file` |
| Lessons come from check results, never from the model's text | `agentkit/lessons.py` | `test_state::test_lesson_uses_outcome_reason_not_model_text`, `test_runner::test_failure_rolls_back_and_lesson_reaches_next_attempt` |
| Findings are structured, unverified, capped, and later runs see only their structured fields | `agentkit/findings.py` | `test_findings::test_saved_as_unverified_with_pointer_and_deduplicated_across_runs`, `test_findings::test_known_text_has_structured_fields_only`, `test_findings::test_per_run_cap_and_duplicates` |
| Only a human verifies or rejects a finding, through the CLI | `main.py` | `test_findings::test_human_decision_changes_status_note_and_who_only`, `test_cli::test_list_verify_reject` |
| Progress lines never carry model text | `agentkit/runner.py` | `test_runner::test_progress_never_carries_model_text` |

## 8. Runs cannot spin forever

| Guarantee | Enforced in | Proven by |
|---|---|---|
| Caps on model turns, tool calls and tokens per attempt | `agentkit/loop.py`, `agentkit/profile.py` `Limits` | `test_loop::test_iteration_cap`, `test_loop::test_tool_call_cap_with_ten_calls_per_reply` |
| Stuck detection (same failure three times, many errors, identical results) stops the attempt; a broken detector fails closed | `agentkit/stuck.py` | `test_stuck::test_stops_after_three_identical_failures`, `test_stuck::test_repeated_denial_is_stuck`, `test_stuck::test_detector_failure_fails_closed` |
| Two attempts per item, then blocked for a human | `agentkit/runner.py` | `test_runner::test_attempts_exhausted_becomes_blocked_for_a_human` |
| Automatic release re-checks stop after a cap; then only a human can release | `agentkit/runner.py` | `test_runner::test_bounce_cap_stops_rechecking` |

## 9. Human-only actions

The agent has no tool for any of these; they exist only as CLI commands: `lock`, `unlock`,
`reset`, `release`, `findings verify` and `findings reject`, `start-over`, `baseline record`, `close`.

| Guarantee | Enforced in | Proven by |
|---|---|---|
| `reset` needs a note and refuses while a dependent item relies on the result | `agentkit/runner.py` | `test_runner::test_note_is_required`, `test_runner::test_refused_while_a_dependent_item_succeeded` |
| `start-over` shows what it discards and runs only on an explicit yes; it refuses unsafe git settings | `profiles/migration/startover.py`, `main.py` | `test_cli::test_shows_what_it_discards_and_stops_without_a_yes`, `test_migration_startover::test_unsafe_git_config_refuses` |
| `close` refuses unless every item succeeded and the result is committed past the baseline tag | `agentkit/runner.py`, `profiles/migration/workflow.py` | `test_runner::test_refused_unless_every_item_succeeded`, `test_migration_startover::test_refused_at_the_baseline_tag` |

## 10. The kernel stays generic

`agentkit/` never mentions Maven, Java or the migration: `test_migration_policy::test_kernel_never_mentions_maven`.
The second profile (CI triage) is built only from kernel parts and is read-only:
`test_triage::test_profile_is_read_only`, `test_triage::test_writes_and_commands_do_not_exist`.
Its done-check is code too: findings must point at existing lines, and findings that only restate
the failing test lines of the log's Surefire summary fail the attempt:
`test_triage::test_only_restated_symptoms_fail_with_a_lesson_then_the_cause_passes`.

## Limits we know about

These are real gaps, not oversights. Each is recorded in DESIGN.md with its planned fix.

- **No container.** `mvn -o test` runs the repo's own test code on your machine. The protections
  above (offline flag, empty settings, allowlisted environment, timeouts, rollback, tamper check)
  limit the damage, but the operating system does not stop that code from opening a network
  connection or writing elsewhere your user can write. The planned fix is running builds in a
  container. Until then: only use throwaway repos like `sandbox/`.
- **A link planted between check and use.** The path check resolves links, but a link created
  inside the workspace between the check and the open is not caught (same container fix).
- **Redaction catches known shapes and the exact key value.** A secret of an unknown shape that is
  not in the environment can pass. Secret files are refused before they are read, which is the
  main defence.
- **Coverage is compared as uncovered lines.** Deleting untested code passes, and swapping one
  untested line for another passes.
- **Free LLM tiers may keep or train on prompts.** Repo content is sent to the provider. Never use
  real company code (CLAUDE.md rule 12).
