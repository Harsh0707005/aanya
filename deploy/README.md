# Deploying aanya to a server

Server-only deployment: aanya runs entirely on the box, reachable over HTTPS
from a phone or any device. No Mac involvement — local/device tools come later.

What you get: all API-based tools (AWS, GitHub, Google, Outlook, Trello,
Render, web search), memory, background tasks, `create_tool` self-extension,
coding agents (`cursor_agent` / `claude_code` — Node.js, Cursor CLI, and
Claude Code are installed by `deploy/setup.sh`), and — the main reason for a
server — **schedules that fire 24/7** instead of only while a laptop happens
to be awake.

**Auto-deploy:** push to `main` can pull and reload the server automatically
(idle-gated webhook). Setup and ops: [`docs/autodeploy.md`](../docs/autodeploy.md).

`screen_capture` is auto-excluded on a headless host (there's no screen), so it
fails clearly instead of erroring mid-task. Voice is not wired up server-side.

---

## Quick path: one-command setup

`deploy/setup.sh` automates everything in sections 1-8 below (packages,
Postgres, the venv, `.env`, the systemd service, Caddy + HTTPS, ufw) into a
single idempotent script — safe to re-run to pick up a new secret or a code
update. On a fresh Ubuntu box, after getting the repo onto it (e.g.
`git clone <your-repo-url> ~/aanya-src && cd ~/aanya-src`):

```bash
# with a real domain (DNS A record already pointed at the box):
sudo bash deploy/setup.sh --domain aanya.yourdomain.com \
    MODEL_PROVIDER=claude ANTHROPIC_API_KEY=sk-... CURSOR_API_KEY=...

# no domain? use a free DuckDNS name instead:
sudo bash deploy/setup.sh --duckdns-subdomain myaanya --duckdns-token <token> \
    MODEL_PROVIDER=claude ANTHROPIC_API_KEY=sk-... CURSOR_API_KEY=...
```

It also detects and disables a pre-existing nginx occupying ports 80/443 (from
an older deployment), and falls back to a self-signed certificate (with a loud
warning) if neither a domain nor DuckDNS credentials are supplied. Secrets are
never hardcoded in the script — pass them as `KEY=VALUE` arguments, already-
exported environment variables, or `--env-file <path>`. Run
`sudo bash deploy/setup.sh --help` for the full flag list.

The rest of this document walks through the same steps by hand, for anyone
who wants to customize the setup or understand what the script does.

---

## 1. Server + DNS

An `t3.small` (2 GB RAM) is comfortable; `t3.micro` works if you're not running
coding agents on the box. Ubuntu 22.04/24.04.

**AWS security group — inbound:**

| Port | Source | Why |
|-----|--------|-----|
| 22 | your IP only | SSH |
| 80 | 0.0.0.0/0 | Let's Encrypt HTTP-01 challenge |
| 443 | 0.0.0.0/0 | the API |

Do **not** open 5432 (Postgres) or 8080 (the app) to the world — Caddy is the
only thing that should reach the app, over localhost.

Point a DNS A record (e.g. `aanya.yourdomain.com`) at the instance's Elastic IP.
Use an Elastic IP, or the address changes on every stop/start and breaks TLS.

## 2. System packages

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip git postgresql postgresql-contrib curl
```

## 3. Postgres

```bash
sudo -u postgres createuser --pwprompt aanya      # choose a strong password
sudo -u postgres createdb -O aanya agent
```

Leave Postgres on its default `localhost`-only binding. The app connects over
loopback; nothing external ever should.

## 4. Application

```bash
sudo mkdir -p /opt/aanya && sudo chown $USER /opt/aanya
git clone <your-repo-url> /opt/aanya
cd /opt/aanya
python3 -m venv .venv
.venv/bin/pip install -e .
```

## 5. Configuration

```bash
cp .env.example .env
chmod 600 .env          # it holds API keys — not world-readable
```

Generate the API token:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

Required in `.env`:

```
MODEL_PROVIDER=openai
OPENAI_API_KEY=...
ANTHROPIC_API_KEY=...
DATABASE_URL=postgresql://aanya:<password>@localhost:5432/agent
AANYA_API_TOKEN=<the token you just generated>
AANYA_HOST=127.0.0.1     # bind loopback only; Caddy fronts it
AANYA_PORT=8080
```

Optional: `AANYA_AUTH_LOCKOUT=1` turns on the auth-failure lockout (429 + `Retry-After` after repeated bad tokens/logins). Default **off** — see `docs/auth_lockout.md` for the security tradeoff.

The server **refuses to start** without `AANYA_API_TOKEN` — an unset token must
never silently mean "no auth" on a public, shell-capable endpoint.

## 6. Services

```bash
sudo cp deploy/aanya-server.service /etc/systemd/system/
sudo sed -i "s/__USER__/$USER/g" /etc/systemd/system/aanya-server.service
sudo systemctl daemon-reload
sudo systemctl enable --now aanya-server
sudo systemctl status aanya-server
```

The scheduler runs **inside** this service (a background thread), so there's no
separate scheduler unit to manage. `aanya-scheduler` still exists if you ever
want it as its own process — `claim_due()` uses `SELECT … FOR UPDATE SKIP
LOCKED`, so running both never double-fires a job.

## 7. HTTPS

```bash
sudo apt install -y debian-keyring debian-archive-keyring apt-transport-https
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
  | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
  | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo apt update && sudo apt install -y caddy

sudo cp deploy/Caddyfile /etc/caddy/Caddyfile
sudo sed -i "s/aanya.example.com/aanya.yourdomain.com/" /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

Caddy obtains and renews the certificate automatically. TLS is not optional
here: a bearer token sent over plain HTTP is sniffable in transit, which would
defeat the whole auth model.

## 8. Verify

```bash
curl https://aanya.yourdomain.com/health
# {"status":"ok","platform":"linux","excluded_tools":["screen_capture"],...}

curl -X POST https://aanya.yourdomain.com/ask \
  -H "Authorization: Bearer $AANYA_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"text":"what is 47 times 3? just the number"}'

curl -o /dev/null -w "%{http_code}\n" -X POST https://aanya.yourdomain.com/ask \
  -H "Content-Type: application/json" -d '{"text":"hi"}'   # expect 401
```

## 9. Phone

Open `https://aanya.yourdomain.com` in Safari/Chrome — this serves the real
PWA client (`client/`, mounted by `orchestrator/server.py`): chat with
streamed live activity (tool calls, task progress — tap the waveform icon to
open the drawer), push-to-talk (tap the mic, tap again to stop and send), and
saved conversation threads. Paste the token when prompted (stored in
`localStorage`, never baked into the page), then **Add to Home Screen** for
an installable, standalone app-like launcher (manifest + service worker +
icons are all served with no auth required, same reasoning as the token never
being embedded in the page — see `orchestrator/pwa.py`'s module docstring).

---

## Operating

```bash
sudo systemctl restart aanya-server
journalctl -u aanya-server -f          # live logs
```

Deploy an update:

```bash
cd /opt/aanya && git pull && .venv/bin/pip install -e . && sudo systemctl restart aanya-server
```

## Security notes

This endpoint can run shell commands and holds cloud credentials, so treat the
token like a root password:

- Rotate by changing `AANYA_API_TOKEN` and restarting; every client re-enters it.
- Built in already: constant-time token comparison, 30 req/min per IP, and a
  15-minute lockout after 5 bad tokens from one IP (brute force is expensive
  here, since each call costs real API spend).
- Every tool call is recorded in the `actions` table — that's your audit log.
- Keep port 22 restricted to your own IP.

## Thin client from a Mac (optional)

Once `aanya-server` is up, a local Mac can keep its own surfaces
(`aanya` / `aanya-chat` / `aanya-voice` / `aanya-tui` — wake word, HUD, STT/TTS)
and send only the "thinking" step to the remote brain. In that Mac's `.env`:

```bash
AANYA_MODE=server
AANYA_SERVER_URL=https://aanya.yourdomain.com
AANYA_API_TOKEN=<same token as on the server>
```

`AANYA_MODE=local` (the default) is today's behavior — brain runs on the Mac,
`AANYA_SERVER_URL` is ignored. `AANYA_MODE` has no effect on `aanya-server`
itself. Schedules still fire on the server (the Mac thin client does not start
a local scheduler).

**If the server is on the self-signed-cert fallback** (no domain arranged —
see above), the Mac's thin client will fail every request with
`SSLCertVerificationError: self-signed certificate` — `requests` correctly
refuses an untrusted cert by default, and deliberately can't be told to just
skip verification here (that would trust *anyone's* certificate on this
connection, not just this one server's — the connection carries
`AANYA_API_TOKEN` and everything you say to aanya). Pin the client to that one
specific certificate instead:

```bash
echo | openssl s_client -connect YOUR_SERVER_IP:443 -servername YOUR_SERVER_IP 2>/dev/null \
  | openssl x509 -outform PEM > ~/.aanya/aanya_server_ca.pem
```

then add to the Mac's `.env`:

```bash
AANYA_SERVER_CA_CERT=~/.aanya/aanya_server_ca.pem
```

Leave `AANYA_SERVER_CA_CERT` unset once the server has a real domain and a
Let's Encrypt certificate — normal verification against the system trust
store takes over automatically, nothing to unwind.

## Elastic IP self-association (spot instances)

If aanya-server runs on a spot instance (as this deployment does, on a
persistent spot request for cost — AWS relaunches a replacement automatically
on interruption), the replacement gets a fresh instance-id and a fresh
ephemeral public IP every time. Nothing re-attaches your known Elastic IP to
it automatically, so the server silently becomes unreachable at its known
address until someone notices.

`aanya-associate-eip.py` + `aanya-eip-associate.service` close that gap: a
systemd oneshot service that runs on every boot (`After=network-online.target`)
and associates a fixed Elastic IP with whatever instance it's running on,
using the instance's own IAM role credentials (no keys on disk). Idempotent —
a no-op if already correctly associated.

**One-time setup on a box that will run on spot:**
1. Allocate an Elastic IP in the console/CLI and note it.
2. Edit the `EIP = "..."` constant at the top of `aanya-associate-eip.py` to
   your Elastic IP.
3. Attach an inline policy to the instance's IAM role granting at least
   `ec2:AssociateAddress` and `ec2:DescribeAddresses` on `Resource: "*"`
   (scope further to the specific EIP's ARN if you prefer).
4. Copy both files onto the instance and enable the service:
   ```bash
   sudo cp aanya-associate-eip.py /usr/local/bin/aanya-associate-eip.py
   sudo chmod 755 /usr/local/bin/aanya-associate-eip.py
   sudo cp aanya-eip-associate.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now aanya-eip-associate.service
   ```
5. Verify: `systemctl status aanya-eip-associate.service` and
   `journalctl -u aanya-eip-associate.service` should show a successful
   association. Re-running (`systemctl restart`) at any time is safe.

This only needs to be set up once per instance image/AMI if you bake it in;
otherwise repeat step 4 after any manual re-provision.

## Known gaps (deliberate, for now)

- **Background tasks are in-memory** — a restart loses their status/results.
  Schedules are durable (Postgres); tasks aren't yet.
- **Memory starts empty.** Migrating your Mac's Postgres is a separate step.
- **OAuth integrations** (Google/Outlook) open a browser to sign in, which a
  headless box can't do — those need a device-code flow or a token copied over.
- **No local/device tools** — `run_shell` etc. operate on the *server*, not
  your Mac. Thin-client mode (`AANYA_MODE=server` on a Mac) already routes
  thinking remotely; a future device-agent split would let the server also
  call tools that run on the Mac.
