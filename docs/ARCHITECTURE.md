# How Keel works

Five pictures, from the outside in. Each one has a short "read it like this" note. The reasons
behind each rule are in [DESIGN.md](../DESIGN.md); the commands are in [README.md](../README.md);
what to do when something goes wrong is in [OPERATIONS.md](OPERATIONS.md); the guarantees and the
tests that prove them are in [SAFETY.md](SAFETY.md).

1. [Architecture](#1-architecture): the parts and who may touch what.
2. [One run](#2-one-run-flow): what `.\keel` does, item by item.
3. [One tool call](#3-one-tool-call-sequence): what happens between "the model asks" and "the model gets an answer".
4. [Your part](#4-your-part-flow): the human commands and where each one sends an item.
5. [The LLM layer](#5-the-llm-layer-flow): how a model call reaches a provider, and what happens when it fails.

The one idea behind all four: **the model proposes, code decides.** The model only ever sees tool
results. Code decides what runs, what counts as done, and what goes into the state files.

---

## 1. Architecture

```mermaid
flowchart TB
    you(["You (terminal)"])

    subgraph cli["main.py / keel.cmd (CLI)"]
        runcmd["run, status, doctor"]
        human["human-only: review, lock, unlock,<br/>release, reset, start-over,<br/>findings verify / reject, baseline"]
    end

    subgraph kernel["agentkit/ (generic kernel: no Maven, no Java, no migration)"]
        runner["runner.py<br/>plan items, attempts, blocks,<br/>snapshot and rollback, next steps"]
        loop["loop.py<br/>model loop, execute()"]
        gate["paths.py + commands.py + gate.py<br/>classify_path, command shapes,<br/>allow / ask / deny"]
        tools["tools.py<br/>read, list, search, write, edit, run_command"]
        guard["output.py + redact.py + stuck.py<br/>caps, redaction, stuck detector"]
        stores["state.py, findings.py, lessons.py, log.py<br/>files only code writes"]
        router["router.py<br/>StaticRouter: AGENT_MODEL"]
        verifyk["verify.py<br/>decide_outcome"]
    end

    subgraph profile["profiles/migration/ (rules and data, handed to the kernel as one AgentProfile)"]
        plan["plan.json<br/>10 items: characterize, migrate"]
        policy["policy.json<br/>paths, allowed commands"]
        hooks["workflow.py<br/>precondition, workspace check,<br/>hints, reset, verify"]
        checks["verify.py<br/>the done-checks"]
        base["baseline.py + maven.py<br/>baseline tag manifest, locks,<br/>offline build, JaCoCo"]
    end

    triage["profiles/triage/<br/>read-only CI triager<br/>(another AgentProfile,<br/>same kernel)"]

    llm[["LLM provider<br/>(llm.py picks the adapter:<br/>anthropic, gemini, groq, ollama)"]]
    sandbox[("sandbox/<br/>Java repo, git tag baseline")]
    runs[("runs/migration-sandbox/<br/>state, findings, lessons,<br/>logs, snapshots, baseline")]

    you --> runcmd
    you --> human
    runcmd --> runner
    human --> base
    human --> stores
    runner --> router
    runner --> loop
    loop <-->|"messages and tool schemas only"| llm
    loop --> gate --> tools
    tools --> guard
    tools -->|"inside the write scope only"| sandbox
    runner -->|"no LLM"| verifyk --> checks
    checks --> base --> sandbox
    runner --> stores --> runs
```

**Read it like this**

- The **kernel** is the same for every agent. A new agent is a new profile, not a kernel change
  (`profiles/triage/` is the proof).
- The **profile** feeds the kernel rules and data: which paths, which commands, which items, how to
  check "done".
- The **model** sits behind one arrow: it gets messages and tool schemas, and answers with text or
  tool calls. It cannot reach the sandbox, the state files or the network on its own.
- **Only code writes `runs/`**: state, findings, lessons, logs. The agent never marks anything done.
- The **human-only commands** (lock, release, reset, ...) have no agent tool at all.
- The build runs **offline with empty Maven settings** (`mvn -o -s <empty> -gs <empty>`). No
  credentials exist where test code runs.

---

## 2. One run (flow)

What `.\keel` (= `python main.py run`) does.

```mermaid
flowchart TD
    start([".\keel"]) --> setup{"setup checks<br/>(doctor)"}
    setup -->|"a check fails"| stop2(["exit 2, before any model call"])
    setup -->|"ok"| next["next plan item"]

    next --> done{"already success?"}
    done -->|"yes"| next
    done -->|"no"| deps{"depends_on items<br/>all success?"}
    deps -->|"no"| waiting["waiting"] --> next
    deps -->|"yes"| blocked{"blocked?"}
    blocked -->|"yes"| rel{"released by a human,<br/>or release check passes?"}
    rel -->|"no"| stayblocked["stays blocked"] --> next
    rel -->|"yes"| pre
    blocked -->|"no"| pre{"precondition<br/>baseline recorded? build tools?<br/>needed tests locked?"}
    pre -->|"no"| block1["blocked for a human"] --> next
    pre -->|"yes"| ws{"workspace check<br/>files changed outside<br/>the agent?"}
    ws -->|"yes"| block2["blocked: undo those changes"] --> next
    ws -->|"no"| snap["snapshot the item's write scope"]

    snap --> model["router picks the model (AGENT_MODEL)<br/>fresh conversation: task + lessons"]
    model --> loopbox["model loop<br/>every tool call goes through execute()<br/>(picture 3)"]
    loopbox --> ended{"loop ended with 'done'?<br/>(not stuck, not over a cap)"}
    ended -->|"no"| failed
    loopbox -->|"LLM provider failed"| unav(["not counted, the run stops<br/>exit 5"])
    ended -->|"yes"| verify["done-checks, in order, stop at first failure<br/>(no LLM)"]
    verify --> ok{"all passed?"}
    ok -->|"yes"| success["success<br/>files accepted"] --> next
    ok -->|"no"| failed["failed<br/>keep a copy (-after), roll back,<br/>add a lesson"]
    failed --> more{"attempts left?<br/>(max 2)"}
    more -->|"yes"| ws
    more -->|"no"| block3["blocked: attempts exhausted<br/>a human looks"] --> next

    next -->|"no items left"| summary(["summary + Next steps<br/>exit code = outcome"])
```

**The done-checks** (profile `verify.py`), always against the `baseline` tag, never against the
agent's own history:

| characterize item | migrate item |
|---|---|
| 1. diff scope: only the allowed files changed | 1. diff scope |
| 2. test shape: public API only, no forbidden tokens | 2. old API gone, new API present |
| 3. offline build and tests green | 3. offline build and tests green |
| 4. locked tests unchanged, test count not lower | 4. locked tests unchanged, test count not lower |
| 5. coverage not lower | 5. coverage not lower |

**Outcomes stay separate:** success, failed, blocked, denied (a call needed your approval and did
not get it), unavailable (the LLM provider failed; the attempt is not counted and the run stops).
The exit code says which.

---

## 3. One tool call (sequence)

One model turn, one tool call. `execute()` never raises: every call gets exactly one result.

```mermaid
sequenceDiagram
    autonumber
    participant M as Model
    participant L as loop.py
    participant X as execute()
    participant P as preflight<br/>(classify_path, command shape)
    participant G as gate
    participant H as You (approver)
    participant T as tool
    participant S as stuck detector

    M->>L: tool call (name, args)
    L->>X: execute(call)
    X->>X: known tool? arguments match the schema?
    alt unknown tool or bad arguments
        X-->>L: error result (deny)
    else
        X->>P: path or command from the args
        Note over P: path: realpath first, secret patterns,<br/>inside the workspace, protected globs,<br/>this item's write scope<br/>command: list argv, exact allowed shape,<br/>never-tokens, executable via shutil.which
        P-->>X: verdict
        X->>G: check_permission(access, verdict)
        G-->>X: allow / ask / deny
        opt ask (an unlisted command)
            alt a human is present
                X->>H: approve? (summary is redacted)
                H-->>X: yes / no
            else --unattended
                Note over X: ask becomes deny
            end
        end
        alt allow
            X->>T: run on the checked path / argv (shell=False)
            Note over T: cap bytes while reading, timeout,<br/>keep head and tail, full output saved<br/>to a file, pointer returned
            T-->>X: result
        else deny
            Note over X: denied with a reason, tool was not run
        end
        X->>X: redact the result (one exit point)
        X-->>L: exactly one tool result
    end
    L->>S: observe(call, result)
    S-->>L: ok / warning / stuck
    L-->>M: tool result (+ warning note)
    Note over L: heartbeat line to your terminal:<br/>"write_file src/... -> ok"
```

**Read it like this**

- The **gate never reads or runs anything**. It looks only at verdicts that preflight already made,
  and it fails closed: unknown tool = deny, no human = deny.
- The tool runs on **what was checked** (the resolved real path, the checked argv), not on the
  model's original string.
- **Redaction happens before** anything goes back to the model or into a log.
- The loop stops by itself on: the model says it is done, stuck, the tool-call cap, the iteration
  cap, or the token budget. Only "done" goes on to the done-checks.

---

## 4. Your part (flow)

What needs you, and where each command sends the item. `.\keel status` and the **Next steps**
after every run tell you which of these applies.

```mermaid
flowchart TD
    c_ok["characterize item: success<br/>test written, NOT locked yet"] --> review[".\keel review<br/>test count + shape check"]
    review --> pins{"does the test pin<br/>real behaviour?"}
    pins -->|"yes"| lock[".\keel lock Item-characterize"]
    pins -->|"no"| reset1[".\keel reset Item-characterize --note 'why'<br/>files back to baseline,<br/>note becomes a lesson"]
    lock --> m_run["migrate item can run<br/>(its 'tests locked' block releases by itself)"]
    reset1 --> rerun1[".\keel writes it again"]
    lock -.->|"locked in error"| unlock[".\keel unlock Item-characterize"]

    exhausted["any item blocked:<br/>attempts exhausted"] --> look["look at what it wrote<br/>runs/.../Item-aN-after/"]
    look --> choice{"close, or wrong idea?"}
    choice -->|"try again as is"| release[".\keel release Item"]
    choice -->|"wrong idea"| reset2[".\keel reset Item --note 'why'"]
    release --> rerun2[".\keel"]
    reset2 --> rerun2

    envblock["blocked: build tools / baseline /<br/>workspace changed outside the agent"] --> fix["fix it (set KEEL_MVN, record baseline,<br/>close the IDE project and delete .idea)"]
    fix --> rerun3[".\keel re-checks by itself"]

    findings["unverified findings<br/>(problems outside the plan)"] --> flist[".\keel findings list"]
    flist --> fdecide[".\keel findings verify F1<br/>or reject F1 --note 'why'"]

    everything["want a clean slate"] --> so[".\keel start-over<br/>archives runs/, resets sandbox to the tag,<br/>records a new baseline"]
```

**Read it like this**

- **Locks are the human's signature** on a characterization test: "this pins real behaviour".
  A migrate item cannot start until the test it depends on is locked, and after that the test's
  assertions may not change.
- **release** says "try again". **reset** says "throw it away, and here is why". The note is
  given to the agent as a lesson next time.
- **Findings** are things the agent saw outside its task. The agent never fixes them and never
  verifies them. You do, through the CLI.

---

## 5. The LLM layer (flow)

What happens inside "ask the model", and who is to blame when it fails.

```mermaid
flowchart TD
    ask["loop.py asks the model<br/>messages + tool schemas"] --> pick{"llm.py: KEEL_LLM<br/>picks one adapter"}
    pick -->|"unknown name"| refused(["run refused, no model call"])
    pick -->|"anthropic"| anth["llm_anthropic.py<br/>Anthropic SDK"]
    pick -->|"gemini, groq"| compat["llm_openai_compat.py<br/>address fixed in code, https,<br/>no proxy, no redirects"]
    pick -->|"ollama"| oll["llm_ollama.py<br/>loopback address only"]
    anth --> prov[["provider"]]
    compat --> prov
    oll --> prov
    prov --> answer{"provider answered?"}
    answer -->|"429, 500, 502, 503, 504,<br/>or a network error"| retry["retry, at most 3 times<br/>wait what the server asks, max 60 s"]
    retry --> prov
    answer -->|"still failing after retries,<br/>or 400, 401, 404, TLS failure"| unav["provider unavailable<br/>attempt NOT counted, no lesson,<br/>the run stops (exit 5)"]
    answer -->|"200"| usable{"reply usable?<br/>finished normally, readable,<br/>under the size cap"}
    usable -->|"no: cut off, filtered,<br/>unreadable"| bad["error: nothing from it runs<br/>the attempt counts"]
    usable -->|"yes"| reply["text + tool calls + token counts<br/>back to the loop"]
```

**Read it like this**

- **One adapter per provider family, chosen by `KEEL_LLM`.** The model name comes from
  `AGENT_MODEL`; code never picks one. An unknown backend name stops the run before any call.
- **The address is code, not a setting.** The request carries repo content and the key, so no
  environment variable can send them elsewhere. Proxies are ignored and redirects refused.
- **Whose fault decides whether the attempt counts.** A provider that cannot be reached or refuses
  the request (bad key, retired model, rate limit, outage) is not the model's fault: the attempt is
  given back and the run stops for you to fix the cause. A reply that is cut off, filtered or
  unreadable is the model's: nothing from it runs, and the attempt counts. Anything unrecognised
  also counts (fail closed).
- **Error text:** our adapters' own reasons are shown, redacted and capped; any other exception
  only by its type name. The reason never goes into the model's prompt.
- **Opaque provider data** (Gemini's thought signature, Anthropic's thinking blocks) is sent back
  unchanged on the next turn and never read, run or logged.
