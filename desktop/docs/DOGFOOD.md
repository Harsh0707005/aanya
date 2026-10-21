# Dogfooding aanya as a stranger

`scripts/dogfood-stranger.js` uses the real dev app the way a brand-new person
would, against a real server running in **production mode** on a scratch
database, on an isolated profile. It writes a screenshot of every screen,
every reply with how long it took, what each surface showed, and a list of
problems, to a report folder. Nothing is stubbed except opening a browser
window for an app sign-in (recorded instead, so no window pops up).

## The server

Production mode is what a stranger meets: a non-owner account, per-user
credentials, confirmations on, the device link carrying Mac tools, and the
plain-language addendum. Run one locally on a scratch database with its own
token and vault key, email sending off, and a different port:

```bash
createdb aanya_stranger && psql -d aanya_stranger -c "CREATE EXTENSION IF NOT EXISTS vector"
export AANYA_DEPLOYMENT=production DATABASE_URL=postgresql://localhost:5432/aanya_stranger
export AANYA_PORT=8012 AANYA_API_TOKEN=$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')
export AANYA_VAULT_KEY=$(.venv/bin/python -c 'from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())')
export AANYA_OWNER_EMAILS=<your owner email> RESEND_API_KEY= RESEND_DOITAANYA_API_KEY=
.venv/bin/aanya-server
```

The token must differ from the repo's `.env` token: a dev launch of the app
fills in the repo token, this server rejects it, and the app lands on its
sign-in screen exactly as a packaged install does.

## The account

Sign-up is invite-only, so create the account the way the website does and
approve it with the master token (the emails are off, so nothing is sent):

```bash
echo '{"email":"maya.stranger@example.test","password":"...","display_name":"Maya Okafor"}' > /tmp/acct.json
curl -s -X POST http://127.0.0.1:8012/auth/signup -H 'Content-Type: application/json' -d @/tmp/acct.json
curl -s "http://127.0.0.1:8012/admin/users?status=pending" -H "Authorization: Bearer $AANYA_API_TOKEN"
curl -s -X POST http://127.0.0.1:8012/admin/users/<id>/approve -H "Authorization: Bearer $AANYA_API_TOKEN"
```

## The walk

```bash
cd desktop
node scripts/dogfood-stranger.js --home /tmp/df-home --server http://127.0.0.1:8012 \
     --account /tmp/acct.json --out /tmp/df-out [--theme dark] [--only signin,setup,chat,surfaces,again]
```

1. **Sign in**: the sign-in screen, a wrong password first (the error must
   show), then the real one; the profile chip must name the person.
2. **First-run setup**: every step, with the real app catalogue; Connect on
   the first app (the real sign-in link is recorded, the row must reach
   "Waiting for you", then Cancel); the starter prompt it offers lands in the
   composer; the "what you need" answer must be in Memory.
3. **Chat**: the starter prompt sent for real, then "what can you do", a file
   count on the Mac (routed over the device link), a `remember`, "what do you
   know about me", an email with no mail app connected (she must ask to
   connect one, not send), the time in Tokyo. Each is timed.
4. **Surfaces**: Memory (the two facts, the tabs), Connectors (the list, a
   search), Monitors, Teach aanya, Settings (account line, device line), and
   the device link's status.
5. **Again**: sign out, sign in again — no setup the second time, the earlier
   chats still listed.

`report.json` has every step and reply; screenshots are numbered in order.
Read the screenshots, not only the problem list: the first walks on
2026-10-21 (gpt-5 as the judgment model) reported no functional problem, and
the pictures still showed a sign-in link mangled by the answer scrubber and
dead "Waiting for you" accounts left behind by a cancelled Connect. Reply
time was the other finding, 13–61 s per answer, 6–25 s after the
reasoning-effort hint.

Placeholders in requests use fictional names on the reserved `example.test`
domain. Never put a real contact's name or address in a scenario, even a
stubbed one.
