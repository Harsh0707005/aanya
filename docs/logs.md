# Command log: server vs device

aanya-server records every tool call it executes and tags it with **where it
actually ran**. Two scopes share one table (`command_log`):

| scope    | what it is                                                                                           | who may read it                          |
|----------|------------------------------------------------------------------------------------------------------|------------------------------------------|
| `device` | a call that ran on the user's **own Mac** — or was meant to (a refusal because no device is connected) | that user only; an admin may see everyone's |
| `server` | everything that ran on the aanya-server box, plus lifecycle lines (`aanya-server started`, `deploy: …`) | **admin only**                           |

The writer is `tools/registry.py::execute()`, the one choke point every tool
call funnels through, so scope comes from the real route (`device_routing.plan_route`),
not a guess. `get_tool_schema` (bookkeeping) is not logged; neither are calls
that never ran (unknown tool, invalid arguments). `args_preview` is passed
through `memory.redact.redact()` and cut to 300 chars.

## Endpoints

All accept `scope=device|server` (default `device`). Auth is per-route.

- `GET /logs/events?scope=&limit=200&after_id=0&user_id=` → `{"scope","rows":[…],"latest_id":N}`
  (rows are oldest→newest; `after_id>0` returns only rows with a larger id, so a
  client can poll cheaply; `limit` 1–1000)
- `GET /logs/stream?scope=&limit=200&after_id=0` → `text/event-stream`
- `GET /admin/logs`, `GET /admin/logs/stream` — identical aliases.

`user_id` is honoured **only for admins**; for anyone else it is silently ignored
and the query is scoped to the caller. A malformed `user_id` from an admin is 400.

### Row shape (REST rows and every streamed event)

```json
{"id": 123, "created_at": "2026-09-25T02:52:29.385199+00:00", "scope": "device",
 "tool": "run_shell", "status": "ok", "duration_ms": 412,
 "device_id": "abc", "device_name": "Harsh's MacBook Air",
 "user_id": "00000000-0000-0000-0000-000000000001",
 "source": "task:t3:...", "conversation_id": null,
 "args_preview": "command=ls -la", "message": null}
```

`status` is `ok | error | refused | info`. `tool` is `null` for `info` lines,
which carry `message`. Admin responses add `user_email` to rows that have a
`user_id`; non-admin responses never include it. `id` is microseconds-since-epoch,
strictly increasing, so it is a valid `after_id` cursor across live and stored rows.

### SSE framing

```
data: {"type":"hello","scope":"device","admin":false}      <- always first

data: {…row…, "backfill": true}                             <- up to `limit` stored rows, oldest first
data: {…row…}                                               <- then every new row as it happens
: keepalive                                                  <- comment every 15 s of silence
```

Headers: `Cache-Control: no-store`, `X-Accel-Buffering: no`, `Connection: keep-alive`.
Disconnecting unsubscribes. A client that cannot set `Authorization` on a stream
may pass `?token=` (accepted on `/logs/*` and `/admin/logs*` only) — the header is
preferred because a query-string token can land in proxy access logs.

## Authz matrix (enforced server-side, in `logs._authorize`)

| caller                      | `scope=device`                    | `scope=server` |
|-----------------------------|-----------------------------------|----------------|
| anonymous / bad token       | 401                               | 401            |
| signed-in, **non-admin**    | 200 — **own rows only**           | **403** `admin required` |
| admin / owner master token  | 200 — all users (or `user_id=`)   | 200 — all rows |

Order: resolve caller (401) → validate scope (422) → non-admin + `server` (403) →
scope the query. No query parameter can widen a non-admin's view.

## WHAT THE DESKTOP APP MUST CALL

The device-log panel shows **the user's own device activity** and nothing else:

1. Initial tail: `GET /logs/events?scope=device&limit=200`
2. Live: `GET /logs/stream?scope=device` (SSE). Send `Authorization: Bearer
   <session token>`; `?token=<session token>` is also accepted.

Do **not** call `scope=server` for a non-admin account — it is a hard 403. The
server-scope endpoints are for an admin view only.

The existing `/ws` activity feed and `/ask/stream` remain the live feed of
server-side agent activity for the current conversation. They are **not** this
surface: they are not per-scope, and they are not filtered to device commands.

## Notes

- Storage is best-effort: rows are queued to one daemon writer thread; a full
  queue drops rows rather than block the agent loop, and a Postgres outage only
  costs persistence (`tail` falls back to this process's 2000-row ring buffer).
- Caddy: `/logs/*` must be in the `@api path` matcher of **both** host blocks in
  `deploy/Caddyfile`, otherwise it falls through to the static file server and
  returns an empty HTTP 200.
