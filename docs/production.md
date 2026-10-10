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
- **credentialed** — any user, with their *own* account: AWS, GitHub, Google, Notion, Outlook, Render, Trello, GoDaddy. Safe because the process environment and token files are isolated per user. An interactive `login` that would open a browser on the server is refused; users connect from the desktop app's Connectors tab.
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

The Connectors tab lists eight services a user signs into with their own account: **Google** (Gmail, Calendar, Meet), **Outlook**, **Notion**, **Trello**, **GitHub**, **Render**, **GoDaddy** and **AWS**. Everything else (research helpers, WhatsApp/Teams/Contacts/meetings on the user's own computer, Zerodha) is a tool, not a connector, and does not appear there. The platform's model keys appear as a Models card for the server's owner only.

| Connector | What a user does | Asked for | Sign-in |
|---|---|---|---|
| Google | click **Connect** | nothing | paste-back via the operator's Google app |
| Outlook | click **Connect** | nothing | paste-back via the operator's Microsoft app |
| Notion, Trello, GitHub, Render, GoDaddy | paste their own API token | the token(s) | none; stored encrypted in their vault |
| AWS | paste an access key (any number of named accounts) | key id + secret per account | none; stored encrypted in their vault |

**Google and Outlook use ONE OAuth app that the operator registers**, so users never create a cloud project or see a client secret. Set these in the server's `.env` (they are platform credentials: visible to every user's requests, never user-settable, never in the vault):

    GOOGLE_CLIENT_ID=...        GOOGLE_CLIENT_SECRET=...        # GOOGLE_REDIRECT_URI optional
    OUTLOOK_PLATFORM_CLIENT_ID=...                              # OUTLOOK_PLATFORM_CLIENT_SECRET / _REDIRECT_URI optional

Register `http://localhost:8080/callback` as the redirect URI in both apps. Sign-in is paste-back: the user approves, their browser lands on an address that does not load, and they paste it back; that address only has to be a registered redirect URI, so it works against any server. For Microsoft, register a multi-tenant app ("accounts in any organizational directory and personal Microsoft accounts") with delegated `User.Read`, `Mail.Read`, `Calendars.Read` and `offline_access`; leave the secret unset for a public client. Until the operator sets an app the card reads "Sign-in isn't enabled on this server yet" and offers no button. Each user's tokens live under `~/.aanya/users/<user-id>/`, never in the shared `.env`. (Google may require its app verification before more than a handful of users can grant Gmail scopes.)

The token connectors need nothing from the operator. The owner's own accounts (named `OUTLOOK_<ACCOUNT>_*`, `AWS_<ACCOUNT>_*`, and so on in `.env`) keep working exactly as in dev.

## Limits

See `docs/multi_user_limits.md`. Per-user limits are off by default: no daily allowance, no request rate, no in-flight cap, no per-user task cap, no task time limit. Usage is still metered (cost units: uncached input ×1, cached ×0.1, output ×5) and the whole server still runs at most 32 background tasks at once. Each limit comes back by setting its env var (`AANYA_QUOTA_DAILY_UNITS`, `AANYA_RATE_ASK_PER_MIN`, `AANYA_MAX_INFLIGHT_PER_USER`, `AANYA_MAX_WORKERS_PER_USER`, `AANYA_WORKER_MAX_SECONDS`). The owner and admins are always exempt. `GET /usage` shows a user their own numbers; `GET /admin/usage` shows everyone.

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
- Platform OAuth apps for the Connectors tab: `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET`, `OUTLOOK_PLATFORM_CLIENT_ID`/secret, Notion's OAuth app vars. Without them non-owners cannot connect those services.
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
