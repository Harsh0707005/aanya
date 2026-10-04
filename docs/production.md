# Running aanya as a shared multi-user server

aanya has two deployment modes, chosen by one explicit setting:

| | `AANYA_DEPLOYMENT=dev` (default) | `AANYA_DEPLOYMENT=production` |
|---|---|---|
| who it is for | the owner's own machine | a server many people's desktop apps connect to |
| tools that act on the host | everything on | owner-only (default-deny) |
| `run_shell` / `terminal` | local, or the owner's connected Mac | only on the user's own device; never on the server |
| integration credentials | the owner's `.env` | per-user encrypted vault; the owner's secrets are invisible to everyone else |
| quotas, rate limits | none | per-user daily cost units, request rate, in-flight cap |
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

See `docs/multi_user_limits.md`. Summary: 2,000,000 cost units per user per day (uncached input ×1, cached ×0.1, output ×5), 20 requests per minute with a burst of 8, 3 concurrent requests, 3 background tasks per user of 32 total, 6-hour wall-clock cap per task. The owner and admins are exempt. `GET /usage` shows a user their own numbers; `GET /admin/usage` shows everyone.

## Shared knowledge

What one user's aanya learns about a website, a desktop app, or how to call a tool can help everyone, without leaking anything private. Each save stays private first; a sanitized copy is promoted to a shared tier only if it passes a deterministic privacy filter (ids and emails stripped or rejected, no names, no paths, no instruction-like text) and, for free text, either two distinct users agree or a cheap model confirms it is not personal. Shared entries are shown to other users as unverified hints. Admins can hide or delete one, and three user flags hide it automatically. `AANYA_SHARED_KNOWLEDGE=0` turns it off.

Seed the tier from the owner's existing maps (dry-run first, then apply):

    python -m orchestrator.shared_knowledge seed-from-owner --dry-run
    AANYA_DEPLOYMENT=production python -m orchestrator.shared_knowledge seed-from-owner --apply

## Deploying

New server: `deploy/setup.sh` installs pgvector (indexed memory retrieval) and, with `AANYA_DEPLOYMENT=production`, generates the vault key.

Existing server (do these by hand; nothing here is automated against a live box):

1. Install pgvector for your Postgres version, then `CREATE EXTENSION vector;` in the app database as the postgres superuser. Without it retrieval still works, just slower.
2. Add to the server's `.env`: `AANYA_DEPLOYMENT=production` and `AANYA_VAULT_KEY=<generated key>`.
3. `pip install -e .` (the pool dependency) and restart. The startup log prints the mode and warns about a missing vault key.

Run **one server process** per box. The task registry, WebSocket hub and rate limiter live in process, so `uvicorn --workers N` would split a user's state across processes. One async process with a thread pool handles many mostly-idle users because the work is waiting on models and tools; grow vertically first.

## Known gaps and the next steps

- **Coding agents and file reading for other users.** `cursor_agent`, `claude_code` and `read_file` are owner-only because they run on the server. Giving users these means carrying them to the user's Mac over the device link, as screen and browser tools already are.
- **Horizontal scale-out.** Needs user-affinity routing at the proxy (each user always reaches the same process) plus filtering the scheduler to its own users. Not wired; do not enable multiple workers until it is.
- **Watchers** (push monitors) are owner-only for now: they run in a separate daemon without a per-user identity.
- **Row-level security.** Isolation is enforced in application code. Postgres row-level security would enforce it in the database too and is worth adding before many untrusted users.
- **Unmetered spend.** `consult` (several providers per call) and embeddings are not counted in the quota ledger.
