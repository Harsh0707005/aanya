# Auto-deploy pipeline

Push to `main` → GitHub webhook → idle-gated `git pull` on the server →
`aanya-reload` restarts the process on changed files. No manual SSH deploy
step for ordinary code updates.

## How it works

1. **HMAC verification** — `POST /webhook/github` checks
   `X-Hub-Signature-256` against `GITHUB_WEBHOOK_SECRET` (constant-time). No
   bearer token. Unset secret → 503; bad signature → 401.
2. **Idle gate** — a deploy only starts when there are zero in-flight `/ask`
   requests **and** zero active background tasks
   (`task_runner.registry().active()`).
3. **Pending marker** — every relevant push writes
   `~/.aanya/deploy-pending.json` (outside the watched repo tree, so the
   reloader never restarts on marker/log writes). Marker survives process
   restarts; `startup_recovery()` resumes on boot.
4. **Coalescing** — pushes while busy or mid-deploy only refresh the marker.
   One pull covers them when idle again.
5. **Detached pull** — `git pull --ff-only` runs in a `start_new_session`
   bash subprocess (`~/.aanya/deploy-once.sh`). The reloader can kill the
   server mid-pull; the script finishes and clears the marker. Log:
   `~/.aanya/deploy.log`.
6. **Single-flight lock** — the webhook, the idle watcher, and the
   marker-retry loop can all trigger a round, and two overlapping rounds
   race on the same `web/node_modules` (`npm ci` from one run can rip the
   tree out from under another mid-install). Before entering the pull loop,
   the script takes an exclusive, non-blocking `flock` (fd 9) on
   `~/.aanya/deploy.lock`, right next to the marker. A round that loses the
   race logs `"another deploy round is running"` and exits 0 **without**
   touching the marker, so the already-running round finishes cleanly and a
   later idle tick / retry picks up anything still pending — a pending
   deploy is never silently dropped.
7. **Python dep sync + import check** — immediately after a successful
   pull, **before** the web build, if `$REPO/.venv/bin/pip` exists, the
   script runs `pip install -e "$REPO" -q` (mirroring what
   `aanya-boot-update.sh` already does on every boot) so a commit that
   adds/changes a `pyproject.toml` dependency doesn't leave the service
   crash-looping on `ModuleNotFoundError` with no recovery. Ordered before
   the web build deliberately: the app being importable matters more than
   the PWA static export being fresh, and a web-build failure must never
   cause the dep sync to be skipped. A failed sync, or a post-sync
   `python -c 'import orchestrator.server'` sanity check that fails, fails
   the round the same way a failed pull does: log it, leave the marker in
   place, exit nonzero — a broken deploy is never reported as a success.

## One-time setup

```bash
# 1. Shared secret (same value on server and locally)
python -c "import secrets; print(secrets.token_hex(32))"
# Add to /opt/aanya/.env AND your laptop .env:
#   GITHUB_WEBHOOK_SECRET=<that hex>

# 2. Public URL of the webhook endpoint
# In local .env (used by the register CLI):
#   AANYA_PUBLIC_URL=https://203.0.113.10   # origin; the CLI appends /webhook/github
# Also need a GitHub token that can manage repo webhooks, e.g.:
#   GITHUB_DEFAULT_TOKEN=ghp_...   # classic: repo or admin:repo_hook
#   (a fine-grained PAT needs the "Webhooks" repository permission; without
#    it the API returns 403 "Resource not accessible by personal access token" —
#    in that case use the gh CLI token:  GH_TOKEN=$(gh auth token) aanya webhook-register --token-env GH_TOKEN)

# 3. Register / update the hook (idempotent)
aanya webhook-register
# or:
python3 scripts/register_webhook.py --url https://203.0.113.10/webhook/github
```

Restart `aanya-server` after setting `GITHUB_WEBHOOK_SECRET` on the box so
the running process picks it up.

## What happens on a push

| Server state | Result |
|---|---|
| Idle | `"deploying"` — detached pull starts immediately |
| Busy (`/ask` or background task) | `"queued"` — marker written; pull waits for idle / next startup |
| Already deploying | `"queued"` — marker refreshed; current pull loops if mtime changes |

Non-`main` refs and `deleted: true` pushes return `"ignored"`.

## Re-link when the server IP changes

1. Update `AANYA_PUBLIC_URL` to the new origin (path `/webhook/github`).
2. Re-run `aanya webhook-register` — it PATCHes the existing hook to the new
   URL (or creates one if none exist).

## Security notes

- Shared HMAC secret only in `.env` files (never committed, never logged).
- Fail-closed: missing secret → 503; wrong signature → 401.
- Self-signed cert: register with `insecure_ssl=1` (the CLI default) so
  GitHub will POST despite the untrusted cert. Tradeoff: GitHub does not
  verify the server identity — anyone who can MITM that IP could receive
  delivery attempts (payloads are still HMAC-signed; forged deliveries
  without the secret still fail verification). Prefer a real domain + Let's
  Encrypt later, then re-register with `--no-insecure-ssl`.

## Troubleshooting

```bash
# Server logs (webhook hits, startup_recovery, ask errors)
journalctl -u aanya-server -f

# Pull log
tail -f ~/.aanya/deploy.log   # on the server as user aanya

# Pending deploy?
cat ~/.aanya/deploy-pending.json
```

Force a redelivery from GitHub → repo **Settings → Webhooks →** your hook →
**Recent Deliveries → Redeliver**.
