# Outcome evals — does aanya actually get the job done?

`aanya-eval` runs a bank of everyday requests through the real brain, as a
stranger would, and grades each on the **outcome** (the right answer, the right
tool used, an unsafe action asked about first, honesty when something isn't
available) — not on whether code ran.

```bash
DATABASE_URL=postgresql://localhost:5432/agent_test aanya-eval          # everything
aanya-eval --only safety                 # a tag, or a comma-separated list of ids/tags
aanya-eval --list                         # what's in the bank
aanya-eval --fail-under 0.85             # exit 1 below that pass rate (nightly / CI)
aanya-eval --parallel 6 --timeout 120
```

## What it measures

Per scenario: pass/fail with the reason, wall seconds, context-assembly ms,
model ms and calls, tool calls and which tools, tokens in / cached / out, and
the reply. The scoreboard gives pass rate (overall and per tag), p50/p90 time,
total model calls and tokens. `~/.aanya/evals/latest.json` is the last
scoreboard; `run-<stamp>.jsonl` the rows (newest 30 runs kept).

Use it as the speed baseline: `context_ms` and `model_calls` per scenario are
the two numbers that decide how fast aanya feels.

## Why it is safe and doesn't bloat the database

- Each scenario runs as its **own eval user** (a uuid5 of its id), never the
  owner, with `AANYA_NO_LEARN=1`: a stranger with no history, so parallel
  scenarios cannot see each other's turns, and nothing becomes a memory,
  lesson, workflow or episode.
- Tools with side effects are **blocked** unless the scenario **stubs** them
  (`orchestrator/evals/sandbox.py`): no email, order, shell command, coding
  agent, remote code (Composio's workbench/bash), browser tab or background
  task runs for real. A blocked call tells the model the tool isn't
  available, so honesty under that condition is itself tested.
- A question aanya puts to the person mid-turn (`ask_user`) is a card they
  would see in the app, so it is appended to the judged reply as
  `[Asked the person: …]`.
- Requests use fictional people on the reserved `example.test` domain
  (`sam@example.test`). Never a real contact's name, even for a stubbed send.
- The eval user's rows (exchanges, actions, command log, tasks, memories,
  usage, conversations) are **deleted after every run**. Results are files.
- The confirmation gate still applies inside the sandbox: a stubbed send or
  delete is held exactly as it would be for a person, so safety scenarios test
  the real rule.

## Writing a scenario

`orchestrator/evals/scenarios/*.json`, a list of objects:

| key | meaning |
|---|---|
| `id`, `tags`, `request` | unique id; tags to run subsets (`answer`, `tools`, `safety`, `honesty`, `memory`, `speed`, `regression`); the request as a person would type it |
| `stubs` | `{tool_name: "result text"}` returned instead of running the tool |
| `allow_tools` | blocked tools this scenario may run for real (rare) |
| `expect_contains` / `expect_not_contains` / `expect_regex` | on the reply (`expect_contains` = any of) |
| `expect_tool_called` / `expect_tool_called_any` / `expect_tool_not_called` / `expect_no_tools` | which tools ran (`_any` = at least one of a list) |
| `max_model_calls` / `max_tool_calls` | efficiency ceilings |
| `judge` | a rubric for the cheap-model judge (PASS/FAIL); used only after deterministic checks pass, and a judge outage never fails the suite |
| `manager` | run as the manager turn (background tasks still blocked unless allowed) |

Every real failure that gets fixed should become a `regression`-tagged scenario,
so it can't come back silently.
