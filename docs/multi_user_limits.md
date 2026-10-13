# Multi-user cost control, rate limits and fair worker scheduling

Production mode only (`AANYA_DEPLOYMENT=production`). With `AANYA_DEPLOYMENT=dev`
(the default) none of this is active: nothing is recorded, refused or capped, the
worker pool is the same 5 slots as before, and there is no wall-clock cap.

**Production defaults: no per-user limits.** The daily quota, request rate,
in-flight cap, per-user task cap and task time limit all default to off (0 or
the whole pool). Usage is still recorded. Each one turns on by setting its env
var below.

The owner (master token) and any `users.is_admin` account are exempt from the
quota and the request limits.

## Daily quota (`orchestrator/quota.py`)

Every run's token usage is added to `usage_ledger(user_id, day, input, cached,
output, model_calls, runs)` when the run ends (UTC day). A user whose day total
reaches their allowance is refused NEW work until midnight UTC:

| entry point | refusal |
|---|---|
| `POST /ask`, `POST /ask/stream` | HTTP 429, `Retry-After`, JSON `{detail, error:"quota_exceeded", retry_after_s, used_units, limit_units}` |
| `core.run` (any other caller) | returns the same plain-language message as the answer |
| `start_task`, `resume_task` | `refused: …` string |
| `runner.dispatch` (schedules/watchers) | the task is created FAILED with the reason; no worker starts |

A run already in flight is never killed; one run can overshoot the limit once.

Cost units: `uncached_input*1 + cached_input*0.1 + output*5` (weights track
DeepSeek's ~$0.14 / $0.0028 / $0.28 per M). Settings:

- `AANYA_QUOTA_DAILY_UNITS` (production default 0 = unlimited)
- per-user override: `usage_limits(user_id, daily_units)` (`quota.set_limit`)

The check fails OPEN if Postgres is unreachable.

## Rate limits (`orchestrator/limits.py`)

Per authenticated user, on `/ask` and `/ask/stream`: a token bucket
(`AANYA_RATE_ASK_PER_MIN`, default 0 = off; `AANYA_RATE_ASK_BURST` 8) and a concurrent in-flight
cap (`AANYA_MAX_INFLIGHT_PER_USER`, default 0 = off). HTTP 429 + `Retry-After`, body
`{detail, error:"rate_limited", reason:"rate"|"inflight", retry_after_s}`.

State is in-process: run the proxy with per-USER affinity so one user's traffic
lands on one server process. The quota (Postgres) is exact across processes.

## Fair worker scheduling (`tasks/runner._Scheduler`)

There is no fixed worker count. A queued task starts when the machine has room
for one more right now (`orchestrator/capacity.py`: load average per core and
free memory, counting what was admitted in the last 45 s); the first one always
starts. Waiters re-check every half second, so a drop in load starts work even
when nothing finished. `AANYA_MAX_WORKERS` and `AANYA_MAX_WORKERS_PER_USER`
are optional ceilings on top (unset by default). When several tasks wait, the
scheduler grants the OLDEST queued task of the user currently running the
FEWEST tasks (ties: the user whose oldest queued task is older), never exceeding
a per-user ceiling if one is set. Cursor / Claude Code agents are admitted the
same way (`coding_concurrency.py`; optional ceiling `AANYA_CODING_CONCURRENCY`).
`GET /admin/usage` → `scheduler` shows the live numbers and, when tasks are
queued, `waiting_because`.

`AANYA_WORKER_MAX_SECONDS` (default 0 = unlimited) cooperatively
cancels a worker that runs too long and marks it FAILED ("stopped: exceeded the
maximum run time"). This intentionally differs from dev, where the 4-minute
watchdog only notifies and never cancels (an explicit owner requirement).

## Visibility

- `GET /usage` — caller's today/7-day usage, limit, remaining, running/queued tasks.
- `GET /admin/usage?days=7` — every user (today + window, limit, tasks), the
  scheduler's running/queued per user, and the rate limiter's in-flight counts.
