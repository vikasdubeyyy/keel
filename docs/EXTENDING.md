# Other agents

## CI triage (second profile)

```
python main.py --profile triage --repo <repo> --task-file <ci.log> --unattended
python main.py --profile triage --repo <repo> findings list
```

Read-only: it reports root causes as findings for a human to verify. It reads files, lists folders
and searches the code for a name or error message. It never changes files or runs commands. An
attempt whose findings all sit on failing test lines the log's Surefire summary already names
fails, with a lesson to read the code those tests call.

## A new agent

A new agent is a new `AgentProfile` (tools, path and command policy, limits, stuck hooks and,
for plan runs, a `Workflow`), not a kernel change. See `profiles/migration/workflow.py`.
