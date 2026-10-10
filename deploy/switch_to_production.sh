#!/usr/bin/env bash
# Switch the aanya server box to AANYA_DEPLOYMENT=production (shared,
# multi-user). Idempotent: safe to re-run; every step checks before it acts.
#
#   sudo deploy/switch_to_production.sh --owner-emails you@example.com[,other@example.com]
#
# Run as root on the Ubuntu box, with the app at /opt/aanya. It:
#   1. pg_dumps the aanya database to /var/backups/aanya/agent_<ts>.dump and
#      verifies the archive lists (stops if it doesn't);
#   2. ensures AANYA_VAULT_KEY in /opt/aanya/.env (generates a Fernet key if
#      absent; the key is never printed);
#   3. sets AANYA_OWNER_EMAILS (from --owner-emails);
#   4. pip installs the package (psycopg[pool] for db.py's pool comes with it)
#      into /opt/aanya/.venv;
#   5. sets AANYA_DEPLOYMENT=production;
#   6. backfills file owner markers for attachments in existing conversations
#      (python -m orchestrator.file_access_backfill) so non-owners keep access;
#   7. restarts aanya-server and checks /health reports "deployment":"production".
#
# Options:
#   --owner-emails LIST   required: comma-separated emails with owner powers
#   --app-dir DIR         default /opt/aanya
#   --service NAME        default aanya-server
#   --backup-dir DIR      default /var/backups/aanya
#   --skip-backup         don't dump (only if you just took one yourself)
#
# Rolling back: set AANYA_DEPLOYMENT=dev in .env and restart the service.
# Data is never migrated or deleted by this script.
set -euo pipefail

APP_DIR=/opt/aanya
SERVICE=aanya-server
BACKUP_DIR=/var/backups/aanya
OWNER_EMAILS=""
SKIP_BACKUP=0

log()  { printf '\033[1;32m[switch]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[switch] WARNING:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[switch] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --owner-emails) OWNER_EMAILS="${2:-}"; shift 2 ;;
        --app-dir)      APP_DIR="${2:-}"; shift 2 ;;
        --service)      SERVICE="${2:-}"; shift 2 ;;
        --backup-dir)   BACKUP_DIR="${2:-}"; shift 2 ;;
        --skip-backup)  SKIP_BACKUP=1; shift ;;
        -h|--help)      sed -n '2,30p' "$0"; exit 0 ;;
        *)              die "unknown argument: $1" ;;
    esac
done

[[ $EUID -eq 0 || "${AANYA_SWITCH_ALLOW_NONROOT:-}" == "1" ]] || die "run as root (sudo)"
[[ -n "$OWNER_EMAILS" ]] || die "--owner-emails is required (the account(s) that keep owner powers)"
[[ "$OWNER_EMAILS" == *@* ]] || die "--owner-emails does not look like an email list: $OWNER_EMAILS"
ENV_FILE="$APP_DIR/.env"
PY="$APP_DIR/.venv/bin/python"
PIP="$APP_DIR/.venv/bin/pip"
[[ -f "$ENV_FILE" ]] || die "$ENV_FILE not found"
[[ -x "$PY" ]] || die "$PY not found — run deploy/setup.sh first"
APP_USER="$(stat -c %U "$APP_DIR")"
id "$APP_USER" >/dev/null 2>&1 || die "cannot determine the app user (owner of $APP_DIR)"

# Read / write .env with python-dotenv semantics. Values never appear in argv
# or on stdout (env_set takes the value on stdin).
ENV_GET_PY='
import sys
from dotenv import dotenv_values
print(dotenv_values(sys.argv[1]).get(sys.argv[2]) or "")
'
ENV_SET_PY='
import os, re, sys
path, key = sys.argv[1], sys.argv[2]
value = sys.stdin.read().strip()
with open(path, encoding="utf-8") as fh:
    lines = fh.read().splitlines()
line = f"{key}={value}"
pat = re.compile(r"^\s*(export\s+)?" + re.escape(key) + r"\s*=")
for i, existing in enumerate(lines):
    if pat.match(existing):
        lines[i] = line
        break
else:
    lines.append(line)
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as fh:
    fh.write("\n".join(lines) + "\n")
st = os.stat(path)
os.chmod(tmp, st.st_mode & 0o777)
try:
    os.chown(tmp, st.st_uid, st.st_gid)
except PermissionError:
    pass
os.replace(tmp, path)
'
env_get() { "$PY" -c "$ENV_GET_PY" "$ENV_FILE" "$1"; }
env_set() { "$PY" -c "$ENV_SET_PY" "$ENV_FILE" "$1"; }

# --- 1. backup --------------------------------------------------------------
DB_URL="$(env_get DATABASE_URL)"
[[ -n "$DB_URL" ]] || die "DATABASE_URL is not set in $ENV_FILE"
if [[ "$SKIP_BACKUP" == "1" ]]; then
    warn "skipping the database backup (--skip-backup)"
else
    command -v pg_dump >/dev/null || die "pg_dump not found (apt install postgresql-client)"
    install -d -m 700 "$BACKUP_DIR"
    TS="$(date -u +%Y%m%d_%H%M%S)"
    DUMP="$BACKUP_DIR/agent_${TS}.dump"
    log "dumping the database to $DUMP"
    # The app's role may not be able to read every table (other roles own
    # some), so a local database is dumped as the postgres superuser when
    # that works, and through the app's URL otherwise.
    DB_NAME="$(python3 -c 'import sys,urllib.parse as u; print(u.urlsplit(sys.argv[1]).path.lstrip("/"))' "$DB_URL")"
    if [[ -n "$DB_NAME" ]] && id postgres >/dev/null 2>&1 \
        && sudo -u postgres psql -Atqc 'select 1' -d "$DB_NAME" >/dev/null 2>&1; then
        sudo -u postgres pg_dump --format=custom --no-owner -d "$DB_NAME" > "$DUMP"
    else
        PGCONNECT_TIMEOUT=10 pg_dump --format=custom --no-owner --file="$DUMP" "$DB_URL"
    fi
    chmod 600 "$DUMP"
    TABLES="$(pg_restore --list "$DUMP" | grep -c ' TABLE ' || true)"
    [[ "$TABLES" -gt 0 ]] || die "backup $DUMP does not list any tables — not continuing"
    for t in exchanges users sessions; do
        pg_restore --list "$DUMP" | grep -Eq " TABLE public $t( |\$)" || die "backup is missing table '$t' — not continuing"
    done
    log "backup ok: $TABLES table entries, $(du -h "$DUMP" | cut -f1)"
fi

# --- 2. vault key ------------------------------------------------------------
if [[ -n "$(env_get AANYA_VAULT_KEY)" ]]; then
    log "AANYA_VAULT_KEY already set (left unchanged)"
else
    "$PY" -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())' | env_set AANYA_VAULT_KEY
    log "generated AANYA_VAULT_KEY (not shown). Keep a copy somewhere safe: losing it loses every user's stored credentials."
fi

# --- 3. owner emails ---------------------------------------------------------
NORMALISED="$(printf '%s' "$OWNER_EMAILS" | tr 'A-Z' 'a-z' | tr -d ' ')"
printf '%s' "$NORMALISED" | env_set AANYA_OWNER_EMAILS
log "AANYA_OWNER_EMAILS=$NORMALISED"

# --- 4. install --------------------------------------------------------------
log "installing the package into $APP_DIR/.venv"
sudo -u "$APP_USER" -H "$PIP" install -q -e "$APP_DIR"
sudo -u "$APP_USER" -H "$PY" -c 'import psycopg_pool, cryptography, orchestrator.server' \
    || die "the package does not import after install"

# --- 5. mode -----------------------------------------------------------------
printf 'production' | env_set AANYA_DEPLOYMENT
log "AANYA_DEPLOYMENT=production"

# --- 6. file owner markers ---------------------------------------------------
log "backfilling file owner markers (runs as $APP_USER, whose ~/.aanya holds them)"
(cd "$APP_DIR" && sudo -u "$APP_USER" -H "$PY" -m orchestrator.file_access_backfill)

# --- 7. restart + verify -----------------------------------------------------
PORT="$(env_get AANYA_PORT)"; PORT="${PORT:-8080}"
log "restarting $SERVICE"
systemctl restart "$SERVICE"
ok=0
for _ in $(seq 1 30); do
    sleep 2
    body="$(curl -fsS --max-time 5 "http://127.0.0.1:${PORT}/health" 2>/dev/null || true)"
    [[ -z "$body" ]] && continue
    mode="$(printf '%s' "$body" | "$PY" -c 'import json,sys; print(json.load(sys.stdin).get("deployment",""))' 2>/dev/null || true)"
    if [[ "$mode" == "production" ]]; then ok=1; break; fi
done
[[ "$ok" == "1" ]] || die "/health did not report \"deployment\":\"production\" (journalctl -u $SERVICE -n 100)"
log "/health reports deployment=production"

# --- reminders (not done by this script) -------------------------------------
cat <<'EOF'

Done. Still worth checking by hand:
  * The owner account(s) in AANYA_OWNER_EMAILS must already be registered and
    ACTIVE (approved) — sign in with that email in the desktop app and confirm
    /auth/whoami reports is_owner=true.
  * Platform OAuth apps for the Connectors tab: GOOGLE_CLIENT_ID /
    GOOGLE_CLIENT_SECRET, the Outlook/Microsoft app vars, NOTION_* — without
    them non-owners cannot connect those services.
  * pgvector is optional (memory search falls back to a full scan without it).
  * Caddy: deploy/Caddyfile must be the one in /etc/caddy (monitors*,
    connectors*, usage routed; 404 for unknown API-host paths). Reload with
    `caddy validate --config /etc/caddy/Caddyfile && systemctl reload caddy`.
  * Run ONE server process (no `uvicorn --workers N`).
EOF
