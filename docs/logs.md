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

`status` is `ok | error | refused | asked | info` (`asked`: an outward action held for the person's go-ahead — see `orchestrator/confirmations.py`). Every tool row also carries `summary`, a plain-words line ("Gmail: sent an email", "Ran a command on your Mac") the app shows by default; `tool`/`args_preview` are for Developer mode. `tool` is `null` for `info` lines,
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

## What the desktop app does

The desktop app's **Live** tab *is* the command log (it used to show the server
brain's thinking lines). Everything goes through the Electron main process — the
renderer's CSP is `connect-src 'none'` — via `window.aanya.logsStart / logsStop /
onLogsEvent` → `desktop/lib/logs.js`:

1. `GET /logs/stream?scope=<scope>&limit=200` (SSE, `Authorization: Bearer
   <session token>`). The stream's own backfill supplies the initial tail, so no
   separate `/logs/events` call is needed. On a dropped connection it reconnects
   with `&after_id=<largest id seen>` and exponential backoff (1 s → 15 s).
2. **Scope switch.** A normal user gets a static "This device" caption and always
   streams `scope=device`. An **admin** gets a "This device | Server" segmented
   control and defaults to `server` (in local, non-remote mode every call is
   logged as `scope=server`, so the owner keeps seeing everything).
3. `scope=server` is refused in main *before* any request when the signed-in user
   is not an admin (`{started:false,status:403}`), in addition to the server's
   own 403. The client deliberately does **not** use `lib/api.js request()`:
   that layer marks 401 *and* 403 as auth-failed and would sign a normal user
   out on the expected 403.
4. A 404 (older server without `/logs`) or 403 is terminal — a quiet inline note,
   no toast, no retry loop.

Do **not** request `scope=server` for a non-admin account — it is a hard 403.

### Local-dev unified Live (`AANYA_DEV_LOGS`)

For local development only, set `AANYA_DEV_LOGS=1` (also accepts `true` /
`yes` / `on`) in the **repo-root `.env`**. `aanya-desktop` loads that file
and forwards the key into the Electron **main** process (along with a small
whitelist of other non-secret desktop toggles). An already-exported shell
variable takes precedence over `.env`. Main surfaces it as
`settings.devLogs` on `settings:get` / `settings:changed`.

A **full app restart** is required after changing the flag — a renderer /
window reload does **not** pick it up, because `main.js` reads
`process.env.AANYA_DEV_LOGS` once in the main process at startup. To confirm
it took effect: in the desktop app console (or via CDP)
`window.aanya.settingsGet()` should report `devLogs: true`.

When the flag is **off** (default — every real user, production, packaged
app): behaviour is unchanged — device-only command log with the static
caption for normal users; admins keep the This device | Server toggle;
`/ws` `activity` + `task_log` stay admin-only and do **not** feed the Live
tab.

When the flag is **on**: the Live tab becomes a single unified list — `/ws`
brain `activity` / `task_log` lines merged with authorised command-log rows,
and the scope bar is hidden. The command-log stream is forced to
`scope=device` (the unified view never requests `scope=server`).

**Authz (this is not a bypass):** the flag is read client-side and only
chooses which view the local app renders. It does not add any
scope/parameter that bypasses the server. A non-admin on a remote/
production brain still gets 401/403 from `logs._authorize` and no
`activity`/`task_log` from `ws_hub` (`_ADMIN_ONLY_EVENTS`). The office
agent-chat view similarly only ever shows lines the server already sent on
the admin-gated `/ws` stream.

### `/ws` and `/ask/stream` are not this surface

`/ws` `activity` and `task_log` events are the server brain's internal thinking
and every user's task logs; they come from process-wide publishers with no
caller identity. They are therefore **admin-only** on `/ws` (`ws_hub.WsConnection`
carries `user_id` + `is_admin`, default non-admin). `task` lifecycle events go to
an admin, or to the user who owns the task (same owner semantics as
`tasks.runner.task_visible_to_caller`; an unknown task is denied unless the
connection explicitly subscribed to its id), and the handshake snapshot's
`activity_backfill` is empty for a non-admin. `hello`, `snapshot`, `aanya`,
ping/pong and `error` go to everyone. The desktop still feeds the per-message
thoughts panel and task cards from the caller's own `/ask/stream` events.

## Notes

- Storage is best-effort: rows are queued to one daemon writer thread; a full
  queue drops rows rather than block the agent loop, and a Postgres outage only
  costs persistence (`tail` falls back to this process's 2000-row ring buffer).
- Caddy: `/logs/*` must be in the `@api path` matcher of **both** host blocks in
  `deploy/Caddyfile`, otherwise it falls through to the static file server and
  returns an empty HTTP 200.
