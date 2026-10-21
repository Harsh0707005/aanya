# Running aanya as a shared multi-user server

aanya has two deployment modes, chosen by one explicit setting:

| | `AANYA_DEPLOYMENT=dev` (default) | `AANYA_DEPLOYMENT=production` |
|---|---|---|
| who it is for | the owner's own machine | a server many people's desktop apps connect to |
| tools that act on the host | everything on | owner-only (default-deny) |
| `run_shell` / `terminal` | local, or the owner's connected Mac | only on the user's own device; never on the server |
| integration credentials | the owner's `.env` | per-user encrypted vault; the owner's secrets are invisible to everyone else |
| quotas, rate limits | none | none by default; per-user daily cost units, request rate and in-flight cap can be switched on |
| background workers | 5 slots, FIFO | 32 global, 3 per user, fair across users |
| database connections | one per call | pooled |
| site/app/lesson knowledge | private | private + a sanitized shared tier |
| auto-deploy | waits until fully idle | waits up to 15 minutes, then deploys |

`production` is never inferred from the platform or a URL. Set it deliberately; an unrecognised value means `dev`.

## What runs where

Every tool belongs to one class (`orchestrator/tools/policy.py`):

- **platform** — any user: memory, notes, tasks, schedules, workflows, web search, public lookups, `wait_for` (each check runs on the user's device).
- **credentialed** — any user, with their *own* account: AWS, GoDaddy, and the Composio tools (Slack, Gmail, Notion, GitHub and the rest). Safe because the process environment and token files are isolated per user. An interactive `login` that would open a browser on the server is refused; users connect from the desktop app's Connectors tab.
- **device** — runs on the user's own Mac through the desktop app (shell, terminal, browser, screen, desktop control, local chats). With no device connected the call is refused; it never falls back to the server.
- **owner-only** — acts on the server itself or spends unmetered platform money: server file tools, `create_tool`, the coding agents, watchers, Zerodha, image/Instagram harvesters, captcha solving, `entity_research`, `device_remote`.

A tool not listed in `policy.py`, including any created at runtime, is **owner-only until classified**. The model is not even offered tools it cannot use.

The owner is `user_scope.is_owner()`, not "an admin": being an admin of the product is not being an operator of the host.

### Who is the owner

In production two identities have owner powers:

- the master token (`AANYA_API_TOKEN`), which resolves to the built-in owner pseudo-user;
- any signed-in account whose email is listed in `AANYA_OWNER_EMAILS` (comma-separated, case-insensitive), so the operator keeps owner powers when he signs into the desktop app with his email.

Owner **powers** are everything `is_owner()` governs: tool policy (server-side tools allowed), reading the process environment and the owner's token files instead of the vault, quota/rate-limit exemption, watchers, admin-only logs, legacy unmarked files. Owner **data scope** is unchanged: a listed account still sees and writes only its own conversations, memories, tasks and schedules, keyed by its own user id. Its rows are not merged into the master token's (`user_id IS NULL` / owner) scope. Files saved by either owner identity can be read by the other.

The listed account must already exist and be **active** — register and approve it first, then add the email. A pending or declined account never gets owner powers. Emails are resolved to user ids on first use and cached for a minute, so `is_owner()` stays a set lookup; a store outage keeps the last good answer.

Admin approve/decline/demote endpoints still refuse to act on the built-in owner pseudo-user only (`user_scope.is_owner_identity`).

## Per-user credentials

`orchestrator/credentials.py`: an encrypted vault (`user_credentials`, Fernet, key in `AANYA_VAULT_KEY`) plus an isolated view of `os.environ` installed at server start. A non-owner who asks for an integration credential gets their own vault value or "not set", never the owner's, including in child processes and in cached OAuth tokens. OAuth token files live under `~/.aanya/users/<user-id>/` for everyone but the owner.

Generate the key once and back it up (losing it makes every stored user credential unreadable):

    python -m orchestrator.credentials generate-key

### Connectors

The Connectors tab lists every app a person can connect, about 1,500 (`orchestrator/composio_link.py`, routes `/connectors/apps*`). About 220 are **sign-in** apps (Gmail, Google Calendar/Drive/Sheets/Docs, Slack, Outlook, Teams, Notion, GitHub, Linear, Jira, Trello, HubSpot, Salesforce…): the user clicks **Connect** and approves on the app's own page. The rest are **API-key** apps: the tab says so up front ("You'll need an API key from X"), and Composio's connect page asks for the key. aanya's app never has a key field and never sees the key. A person can connect several accounts of one app (up to 10), each under a name they choose ("Work", "Personal"), and rename or remove each one; aanya acts on the account the user names and asks when it is unclear. Apps that would need the operator to register an OAuth app with that company (Twitter/X, Xero, DocuSign…) are not listed. The operator sets `COMPOSIO_API_KEY` once, and each aanya user is a separate Composio user, so one person's accounts are never visible to another.

AWS, GoDaddy and Zerodha are not in the tab. They read keys from the owner's `.env`, as in dev.

## Limits

See `docs/multi_user_limits.md`. Per-user limits are ON by default (since 2026-10-21): a daily allowance of 2,000,000 units, 20 requests a minute, 3 in flight, 3 background tasks at once, a 6-hour cap per task. Usage is metered (cost units: uncached input ×1, cached ×0.1, output ×5) and background tasks start as the server has room for them (live CPU load and free memory), not up to a fixed count. Each limit turns off with `0` in its env var (`AANYA_QUOTA_DAILY_UNITS`, `AANYA_RATE_ASK_PER_MIN`, `AANYA_MAX_INFLIGHT_PER_USER`, `AANYA_MAX_WORKERS_PER_USER`, `AANYA_WORKER_MAX_SECONDS`). Outward actions (send, post, pay, delete) are put to the person before they run — `orchestrator/confirmations.py`, `AANYA_CONFIRM_ACTIONS=0` disables. The owner and admins are always exempt. `GET /usage` shows a user their own numbers; `GET /admin/usage` shows everyone.

## Shared knowledge

What one user's aanya learns about a website, a desktop app, or how to call a tool can help everyone, without leaking anything private. Each save stays private first; a sanitized copy is promoted to a shared tier only if it passes a deterministic privacy filter (ids and emails stripped or rejected, no names, no paths, no instruction-like text) and, for free text, either two distinct users agree or a cheap model confirms it is not personal. Shared entries are shown to other users as unverified hints. Admins can hide or delete one, and three user flags hide it automatically. `AANYA_SHARED_KNOWLEDGE=0` turns it off.

### Global memory (shared general know-how)

`orchestrator/global_memory/` holds general know-how that every user's aanya reads: how to work (verify before saying done, ask before outward actions, task shape), how tools must be called, how common websites behave, and generic procedures. It was distilled from the owner's months of use and reviewed so it contains nothing personal. Users cannot write to it.

- Source of truth: `orchestrator/global_memory/seed.json`, built by `python -m orchestrator.global_memory.build_seed <review-dir>` from the reviewed lists. It keeps only confident items: nothing that takes a side in an open conflict, nothing already in the system prompt, nothing seen only once.
- At server start (production), `sync_from_seed` upserts the seed into the `global_memory` table, deactivates rows no longer in it, and embeds new rows (needs `OPENAI_API_KEY`).
- Every run gets a fixed block of the strongest rules in the system prompt (same for everyone with the same tools, so it stays in the cached prefix) and, per request, the items closest to what is asked. The `global_knowledge` tool searches it. Items that name a tool the caller cannot use are skipped. The user's own instructions and memories win.
- `python -m orchestrator.global_memory stats|search "<q>"|core|sync`. `AANYA_GLOBAL_MEMORY=0` turns it off; `=1` turns it on in dev.

Seed the tier from the owner's existing maps (dry-run first, then apply):

    python -m orchestrator.shared_knowledge seed-from-owner --dry-run
    AANYA_DEPLOYMENT=production python -m orchestrator.shared_knowledge seed-from-owner --apply

## Deploying

New server: `deploy/setup.sh` installs pgvector (indexed memory retrieval) and, with `AANYA_DEPLOYMENT=production`, generates the vault key.

Existing server: `deploy/switch_to_production.sh --owner-emails you@example.com` (run as root on the box) does the switch in order and stops at the first problem:

1. `pg_dump`s the database to `/var/backups/aanya/agent_<ts>.dump` and checks the archive lists the core tables;
2. adds `AANYA_VAULT_KEY` to `/opt/aanya/.env` if missing (generated, never printed — back it up);
3. sets `AANYA_OWNER_EMAILS`;
4. `pip install -e .` into `/opt/aanya/.venv` (brings `psycopg[pool]` for the connection pool);
5. sets `AANYA_DEPLOYMENT=production`;
6. runs `python -m orchestrator.file_access_backfill`, which gives files referenced by existing conversations (uploads and files aanya sent back) an owner marker, so non-owners keep access to their old attachments (files claimed by two users stay owner-only);
7. restarts `aanya-server` and checks `/health` reports `"deployment":"production"`.

It is idempotent. Not done by the script, check by hand:

- pgvector (optional): install it for your Postgres version and `CREATE EXTENSION vector;` as the superuser; without it memory retrieval is a slower full scan.
- `COMPOSIO_API_KEY` is set in the server's `.env`; without it the Connectors tab shows no apps.
- `/etc/caddy/Caddyfile` must match `deploy/Caddyfile` (`/monitors*`, `/connectors*`, `/usage` routed; unknown API-host paths answer 404). `caddy validate` then reload.
- The owner account in `AANYA_OWNER_EMAILS` is registered and active; signing in with it reports `is_owner: true` from `/auth/whoami`.

Rolling back is setting `AANYA_DEPLOYMENT=dev` and restarting; the script never migrates or deletes data.

Run **one server process** per box. The task registry, WebSocket hub and rate limiter live in process, so `uvicorn --workers N` would split a user's state across processes. One async process with a thread pool handles many mostly-idle users because the work is waiting on models and tools; grow vertically first.

## Known gaps and the next steps

- **Coding agents and file reading for other users.** `cursor_agent`, `claude_code` and `read_file` are owner-only because they run on the server. Giving users these means carrying them to the user's Mac over the device link, as screen and browser tools already are.
- **Horizontal scale-out.** Needs user-affinity routing at the proxy (each user always reaches the same process) plus filtering the scheduler to its own users. Not wired; do not enable multiple workers until it is.
- **Watchers** (push monitors) are owner-only for now: they run in a separate daemon without a per-user identity.
- **Row-level security.** Isolation is enforced in application code. Postgres row-level security would enforce it in the database too and is worth adding before many untrusted users.
- **Unmetered spend.** `consult` (several providers per call) and embeddings are not counted in the quota ledger.
