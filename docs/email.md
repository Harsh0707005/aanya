# Transactional email

Soft-fail invite / approval / decline / download emails via Resend
(`orchestrator/notify.py`). Stdlib only — no new dependencies.

## Env vars

| Variable | Purpose |
|---|---|
| `RESEND_API_KEY` | Preferred / default API key |
| `RESEND_<ACCOUNT>_API_KEY` | Per-account key (e.g. `RESEND_DOITAANYA_API_KEY`) |
| `AANYA_EMAIL_FROM` | From-address (default `aanya <hello@doitaanya.com>`) |
| `AANYA_EMAIL_REPLY_TO` | Optional Reply-To; omitted when unset |

Resolution order (`resolve_api_key`): explicit `account_name` →
`RESEND_API_KEY` → exactly one `RESEND_<ACCOUNT>_API_KEY` → otherwise
`not_configured`. Blank / whitespace values are treated as unset. Same
multi-account convention as `render_integration.py`.

This is the dedicated **doitaanya.com** Resend account. Leave keys blank
until that account exists — email is then a logged no-op.

## Soft-fail rule

A missing key, network error, HTTP error, or bad JSON **never raises** out
of `send_*` / `emit`. One `[notify]` line goes to stderr; signup and
approval still return 200. A broken email path must not break the flow it
is meant to notify about.

## Events

| Event | Template | Wired? |
|---|---|---|
| `user.signup_pending` | signup_received | yes (`auth.signup`) |
| `user.signup_auto_approved` | signup_received | yes (`auth.signup`) |
| `user.approved` | approved | yes (`admin.approve_user`) |
| `user.declined` | declined | yes (`admin.decline_user`) |
| `desktop.download_requested` | download_link | **no** (template only) |

`desktop.download_requested` is registered and unit-tested but has no
trigger. The marketing site is a static export with no server-side code,
and there is no backend event for "someone asked for the download". A
public unauthenticated send endpoint would be an open spam/abuse vector —
a follow-up needs an authenticated or verified-email flow before wiring
this.

## Templates

Warm, short, calm. Each has HTML (inline styles, no external assets) plus
a plain-text alternative. Display names are HTML-escaped; newlines are
stripped before they can reach a Subject header. The download template
points at `https://doitaanya.com/download/` (runtime manifest) — it does
not hardcode a `.dmg` name or version.

## Testing with a fake sender

```python
from orchestrator import notify

calls = []
def fake(api_key, payload):
    calls.append((api_key, payload))
    return {"id": "test_msg"}

notify.set_sender(fake)
try:
    result = notify.emit("user.signup_pending", sync=True, user={...})
finally:
    notify.reset_sender()
```

`sync=True` runs inline and returns the envelope (the default async path
uses a daemon thread so HTTP handlers never block on Resend).

## Go-live

1. Create the dedicated doitaanya.com Resend account (separate task).
2. Set `RESEND_API_KEY=` (or `RESEND_DOITAANYA_API_KEY=`) in `.env`.
3. Verify `doitaanya.com` in the Resend dashboard (DNS records they give you).
4. Optionally set `AANYA_EMAIL_FROM` / `AANYA_EMAIL_REPLY_TO`.
5. Confirm with a real pending signup of a test address you control.
