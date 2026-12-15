#!/usr/bin/env bash
# deploy/setup.sh — one-command provisioning of a fresh Ubuntu server to run
# aanya end-to-end: system packages, Postgres, the app + venv, a systemd
# service, Caddy with automatic HTTPS (real domain or DuckDNS), and ufw.
#
# Safe to re-run: every step checks current state before acting, so running
# this again (e.g. after a `git pull`, or to pick up a new secret) updates
# what changed and leaves everything else alone.
#
# Usage:
#   sudo bash deploy/setup.sh --domain aanya.example.com \
#       MODEL_PROVIDER=claude ANTHROPIC_API_KEY=sk-... AANYA_API_TOKEN=...
#
#   sudo bash deploy/setup.sh --duckdns-subdomain myaanya --duckdns-token abcd1234 \
#       --env-file /root/aanya-secrets.env
#
# Secrets are never hardcoded here. Provide them as KEY=VALUE arguments (set
# only for this invocation, no shell export needed), as environment variables
# already exported in the calling shell, or via --env-file pointing at an
# existing .env-shaped file. See --help for the full flag list.
set -euo pipefail

# ---------------------------------------------------------------------------
# Constants / defaults (overridable via flags)
# ---------------------------------------------------------------------------
APP_DIR="/opt/aanya"
APP_USER="aanya"
SERVICE_NAME="aanya-server"
DB_NAME="agent"
DB_ROLE="aanya"
REPO_URL=""
BRANCH="main"
DOMAIN=""
DUCKDNS_SUBDOMAIN=""
DUCKDNS_TOKEN=""
LE_EMAIL=""
ENV_FILE_ARG=""
FORCE_SELF_SIGNED="0"
PURGE_NGINX="0"
SKIP_FIREWALL="0"

# KEY=VALUE pairs given as bare positional args, applied on top of any
# --env-file / already-exported environment variables.
declare -a INLINE_ENV_ARGS=()

# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
_C_GREEN=$'\033[1;32m'; _C_YELLOW=$'\033[1;33m'; _C_RED=$'\033[1;31m'; _C_RESET=$'\033[0m'

log()  { printf '%s==>%s %s\n' "$_C_GREEN" "$_C_RESET" "$*"; }
warn() { printf '%s==> WARNING:%s %s\n' "$_C_YELLOW" "$_C_RESET" "$*" >&2; }
die()  { printf '%s==> FATAL:%s %s\n' "$_C_RED" "$_C_RESET" "$*" >&2; exit 1; }

on_error() {
    local line=$1
    printf '%s==> setup.sh failed at line %s. Nothing after that point ran.%s\n' \
        "$_C_RED" "$line" "$_C_RESET" >&2
    printf '    Re-running this script is safe — completed steps are skipped.\n' >&2
}
trap 'on_error $LINENO' ERR

usage() {
    cat <<'EOF'
deploy/setup.sh — provision a fresh Ubuntu server to run aanya.

  --domain HOST                 Use a real domain (Caddy gets a cert via HTTP-01).
  --duckdns-subdomain NAME      Use https://NAME.duckdns.org (no real domain needed).
  --duckdns-token TOKEN         Token for the above (from https://www.duckdns.org).
  --email EMAIL                 Contact email Let's Encrypt/Caddy uses for the cert.
  --self-signed                 Skip ACME entirely; generate a self-signed cert.
  --repo-url URL                Git URL to clone if this isn't already a checkout.
  --branch NAME                 Branch to deploy (default: main).
  --app-dir DIR                 Install location (default: /opt/aanya).
  --app-user NAME                Linux user the service runs as (default: aanya).
  --env-file PATH                Existing .env-shaped file to seed secrets from.
  --purge-nginx                  Fully remove any pre-existing nginx instead of
                                  just stopping/disabling it.
  --skip-firewall                 Don't touch ufw.
  -h, --help                      Show this help.

Anything else on the command line must look like KEY=VALUE (e.g.
MODEL_PROVIDER=claude ANTHROPIC_API_KEY=sk-...) and is applied as an .env
value, taking priority over --env-file and any already-deployed .env, but
below environment variables already exported in the calling shell.

If neither --domain nor --duckdns-subdomain/--duckdns-token are given (and
--self-signed isn't passed either), the script falls back to a self-signed
certificate automatically and prints a loud warning — browsers will show a
security interstitial until real DNS is configured and this is re-run.
EOF
}

# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------
while [[ $# -gt 0 ]]; do
    case "$1" in
        --domain) DOMAIN="$2"; shift 2 ;;
        --duckdns-subdomain) DUCKDNS_SUBDOMAIN="$2"; shift 2 ;;
        --duckdns-token) DUCKDNS_TOKEN="$2"; shift 2 ;;
        --email) LE_EMAIL="$2"; shift 2 ;;
        --self-signed) FORCE_SELF_SIGNED="1"; shift ;;
        --repo-url) REPO_URL="$2"; shift 2 ;;
        --branch) BRANCH="$2"; shift 2 ;;
        --app-dir) APP_DIR="$2"; shift 2 ;;
        --app-user) APP_USER="$2"; shift 2 ;;
        --env-file) ENV_FILE_ARG="$2"; shift 2 ;;
        --purge-nginx) PURGE_NGINX="1"; shift ;;
        --skip-firewall) SKIP_FIREWALL="1"; shift ;;
        -h|--help) usage; exit 0 ;;
        *=*) INLINE_ENV_ARGS+=("$1"); shift ;;
        *) die "Unrecognized argument: '$1' (use --help for usage)" ;;
    esac
done

[[ -n "$DOMAIN" && -n "$DUCKDNS_SUBDOMAIN" ]] && die "Pass either --domain or --duckdns-subdomain, not both."

# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------
require_root() {
    [[ $EUID -eq 0 ]] || die "Run this with sudo/root — it installs system packages and writes systemd units."
}

require_ubuntu() {
    [[ -f /etc/os-release ]] || { warn "Cannot detect OS (no /etc/os-release) — continuing, but this script targets Ubuntu."; return; }
    # shellcheck disable=SC1091
    . /etc/os-release
    if [[ "${ID:-}" != "ubuntu" && "${ID_LIKE:-}" != *debian* ]]; then
        warn "This looks like '${ID:-unknown}', not Ubuntu/Debian — apt-based steps may fail."
    fi
}

require_root
require_ubuntu

log "aanya server setup starting (app dir: $APP_DIR, app user: $APP_USER)"

# ---------------------------------------------------------------------------
# Step 1 — system packages
# ---------------------------------------------------------------------------
log "Step 1/9 — installing system packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends \
    python3 python3-venv python3-pip python3-dev \
    build-essential pkg-config libssl-dev libffi-dev libpq-dev \
    postgresql postgresql-contrib \
    git curl ca-certificates gnupg lsb-release rsync \
    ufw \
    libportaudio2 \
    openssl \
    poppler-utils fonts-noto-core fonts-noto-color-emoji fonts-liberation \
    libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 \
    libreoffice-calc-nogui libreoffice-impress-nogui libreoffice-writer-nogui
# What people's own scripts use in the sandbox (it sees /usr read-only): without these every
# spreadsheet or deck was assembled by hand from raw XML.
pip3 install --break-system-packages -q openpyxl python-docx python-pptx matplotlib pandas reportlab \
    weasyprint markdown pypdf pypdfium2 beautifulsoup4 qrcode onnxruntime numpy lxml || warn "document libraries were not installed"
# Cutting people out of photos (edit_file remove_background): BiRefNet-lite, MIT licence.
# cutout-small (DIS/ISNet, Apache 2.0) stands in when memory is short.
get_model() {  # name, sha256, url
    local f="/usr/share/aanya/models/$1"
    [ -s "$f" ] && return 0
    mkdir -p "$(dirname "$f")"
    curl -fsSL -o "$f.part" "$3" && echo "$2  $f.part" | sha256sum -c - && mv "$f.part" "$f" && chmod 644 "$f" \
        || warn "background removal model $1 was not installed"
}
get_model cutout.onnx 5600024376f572a557870a5eb0afb1e5961636bef4e1e22132025467d0f03333 \
    https://huggingface.co/onnx-community/BiRefNet_lite-ONNX/resolve/de15b22ba131738a16dff04aab8bdf8dc32e3ac1/onnx/model.onnx
get_model cutout-small.onnx 60920e99c45464f2ba57bee2ad08c919a52bbf852739e96947fbb4358c0d964a \
    https://github.com/danielgatis/rembg/releases/download/v0.0.0/isnet-general-use.onnx
log "System packages installed."

# pgvector powers the indexed memory retrieval (a few ms per query instead of
# loading every embedding into Python). Best-effort: without it retrieval falls
# back to the slower full scan and everything still works.
PGVER="$(ls /usr/lib/postgresql 2>/dev/null | sort -V | tail -1 || true)"
if [[ -n "$PGVER" ]]; then
    apt-get install -y --no-install-recommends "postgresql-${PGVER}-pgvector" >/dev/null 2>&1 \
        && log "pgvector installed for PostgreSQL ${PGVER}." \
        || warn "pgvector package not available for PostgreSQL ${PGVER} — memory retrieval will use the slower full scan."
fi

# ---------------------------------------------------------------------------
# Step 2 — deactivate any old nginx occupying 80/443
# ---------------------------------------------------------------------------
log "Step 2/9 — checking for a pre-existing nginx (old deployment) on ports 80/443"
if systemctl list-unit-files 2>/dev/null | grep -q '^nginx\.service'; then
    if systemctl is-active --quiet nginx 2>/dev/null; then
        log "nginx is running — stopping it so Caddy can bind 80/443."
        systemctl stop nginx
    fi
    if systemctl is-enabled --quiet nginx 2>/dev/null; then
        systemctl disable nginx
    fi
    systemctl mask nginx 2>/dev/null || true
    log "nginx stopped, disabled and masked (its config under /etc/nginx is left in place)."
    if [[ "$PURGE_NGINX" == "1" ]]; then
        log "--purge-nginx given: removing the nginx packages entirely."
        apt-get purge -y nginx nginx-common nginx-core 2>/dev/null || true
        apt-get autoremove -y || true
    fi
else
    log "No nginx unit found — nothing to disable."
fi
# Belt-and-suspenders: whatever is holding 80/443, name it so the operator
# isn't left guessing if Caddy fails to bind later.
for port in 80 443; do
    line="$(ss -ltnp 2>/dev/null | awk -v pat=":${port}\$" '$4 ~ pat {print; exit}')"
    if [[ -n "$line" ]] && [[ "$line" != *caddy* ]]; then
        warn "Something is still listening on port $port before Caddy starts: $line"
    fi
done

# ---------------------------------------------------------------------------
# Step 3 — application Linux user
# ---------------------------------------------------------------------------
log "Step 3/9 — application user"
if ! id "$APP_USER" &>/dev/null; then
    useradd --system --create-home --home-dir "/home/$APP_USER" --shell /usr/sbin/nologin "$APP_USER"
    log "Created system user '$APP_USER'."
else
    log "User '$APP_USER' already exists."
fi
# Coding-agent installs drop binaries under ~/.local/bin; ensure that exists
# even when the user already existed from a previous run without a home.
install -d -o "$APP_USER" -g "$APP_USER" -m 755 "/home/$APP_USER"
install -d -o "$APP_USER" -g "$APP_USER" -m 755 "/home/$APP_USER/.local/bin"

# ---------------------------------------------------------------------------
# Step 4 — Node.js + Claude Code + Cursor CLI (coding-agent backends)
# ---------------------------------------------------------------------------
# cursor_agent / claude_code shell out to these binaries. Idempotent: each
# helper skips when the tool is already present and usable.
log "Step 4/9 — Node.js, Claude Code, and Cursor CLI"

node_major_version() {
    if ! command -v node >/dev/null 2>&1; then
        printf '0'
        return 0
    fi
    # node -v → "v22.11.0"; tolerate weird prefixes, fall back to 0.
    local major
    major="$(node -v 2>/dev/null | sed -E 's/^v?([0-9]+).*/\1/' || true)"
    [[ "$major" =~ ^[0-9]+$ ]] || major=0
    printf '%s' "$major"
}

ensure_nodejs() {
    local major
    major="$(node_major_version)"
    if [[ "$major" -ge 20 ]]; then
        log "Node.js $(node -v) already present (>= v20) — skipping."
        return 0
    fi
    log "Installing Node.js 22 LTS via NodeSource (current major: ${major})."
    curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
    apt-get install -y nodejs
    command -v node >/dev/null 2>&1 || die "Node.js install finished but 'node' is not on PATH."
    log "Node.js $(node -v) installed."
}

# Symlink (or copy) a real binary into /usr/local/bin and the app user's
# ~/.local/bin under each requested name. Prefer symlink; fall back to
# install -m 755 if the source is on a filesystem that doesn't allow links.
link_agent_bins() {
    local src="$1"
    shift
    local name dest user_bin="/home/$APP_USER/.local/bin"
    [[ -n "$src" && -e "$src" ]] || return 1
    # Resolve to a real file so we don't create symlink chains of relative junk.
    src="$(readlink -f "$src" 2>/dev/null || printf '%s' "$src")"
    install -d -o "$APP_USER" -g "$APP_USER" -m 755 "$user_bin"
    install -d -m 755 /usr/local/bin
    for name in "$@"; do
        for dest in "/usr/local/bin/$name" "$user_bin/$name"; do
            if [[ -e "$dest" || -L "$dest" ]]; then
                # Already points at the same target — leave it alone.
                if [[ "$(readlink -f "$dest" 2>/dev/null || true)" == "$src" ]]; then
                    continue
                fi
                rm -f "$dest"
            fi
            if ln -sfn "$src" "$dest" 2>/dev/null; then
                :
            else
                install -m 755 "$src" "$dest"
            fi
            # App-user copies should be owned by the app user.
            if [[ "$dest" == "$user_bin/"* ]]; then
                chown -h "$APP_USER:$APP_USER" "$dest" 2>/dev/null || \
                    chown "$APP_USER:$APP_USER" "$dest" 2>/dev/null || true
            fi
            chmod a+x "$dest" 2>/dev/null || true
        done
    done
    return 0
}

find_on_path_or_home() {
    # Prefer an absolute executable path for any of the given names.
    local name p
    for name in "$@"; do
        for p in \
            "/usr/local/bin/$name" \
            "/home/$APP_USER/.local/bin/$name" \
            "/usr/bin/$name"; do
            if [[ -x "$p" ]]; then
                printf '%s' "$p"
                return 0
            fi
        done
        p="$(command -v "$name" 2>/dev/null || true)"
        if [[ -n "$p" && -x "$p" ]]; then
            printf '%s' "$p"
            return 0
        fi
    done
    return 1
}

ensure_claude_code() {
    local bin
    if bin="$(find_on_path_or_home claude)"; then
        link_agent_bins "$bin" claude
        log "Claude Code already installed at $bin — links ensured."
        return 0
    fi

    log "Installing Claude Code (native installer → /usr/local/bin/claude)..."
    # Native installer drops into ~/.local/bin for the invoking user. Run as
    # APP_USER so the home-dir copy lands in the right place; then link into
    # /usr/local/bin so systemd's limited PATH still finds it.
    if ! sudo -u "$APP_USER" -H bash -c 'curl -fsSL https://claude.ai/install.sh | bash'; then
        warn "Native Claude Code installer failed — trying npm global fallback."
        ensure_nodejs
        # Prefer a system-wide npm global so /usr/bin or /usr/local/bin gets it
        # without needing the app user's npm prefix.
        npm install -g @anthropic-ai/claude-code || \
            die "Failed to install Claude Code via both native installer and npm."
    fi

    bin="$(find_on_path_or_home claude)" || die "Claude Code install finished but 'claude' was not found."
    link_agent_bins "$bin" claude
    command -v claude >/dev/null 2>&1 || [[ -x /usr/local/bin/claude ]] || \
        die "claude is installed but not reachable at /usr/local/bin/claude."
    log "Claude Code ready: $(/usr/local/bin/claude --version 2>/dev/null || claude --version 2>/dev/null || echo "$bin")"
}

ensure_cursor_cli() {
    local bin
    if bin="$(find_on_path_or_home cursor-agent agent)"; then
        link_agent_bins "$bin" cursor-agent agent cursor
        log "Cursor CLI already installed at $bin — links ensured (cursor-agent/agent/cursor)."
        return 0
    fi

    log "Installing Cursor CLI (cursor.com/install → cursor-agent/agent/cursor)..."
    if ! sudo -u "$APP_USER" -H bash -c 'curl -fsSL https://cursor.com/install | bash'; then
        die "Cursor CLI installer failed."
    fi

    bin="$(find_on_path_or_home cursor-agent agent cursor)" || \
        die "Cursor CLI install finished but neither cursor-agent nor agent was found."
    link_agent_bins "$bin" cursor-agent agent cursor
    [[ -x /usr/local/bin/cursor-agent ]] || die "cursor-agent is not at /usr/local/bin/cursor-agent after install."
    [[ -x /usr/local/bin/agent ]] || die "agent is not at /usr/local/bin/agent after install."
    [[ -x /usr/local/bin/cursor ]] || die "cursor is not at /usr/local/bin/cursor after install."
    log "Cursor CLI ready: $(/usr/local/bin/agent --version 2>/dev/null || /usr/local/bin/cursor-agent --version 2>/dev/null || echo "$bin")"
}

# The coding agents run ON this server for every signed-in person, each inside
# a bubblewrap sandbox that sees only that person's own workspace folder
# (orchestrator/agent_sandbox.py). Without bwrap a non-owner's coding request
# fails closed. Ubuntu 24.04 restricts unprivileged user namespaces, so the
# stock per-binary AppArmor exception for /usr/bin/bwrap is installed too
# (the same profile Ubuntu ships with newer apparmor packages).
ensure_sandbox() {
  if ! command -v bwrap >/dev/null 2>&1; then
    log "Installing bubblewrap (per-user sandbox for the coding agents)..."
    apt-get install -y bubblewrap
  fi
  if [[ -r /proc/sys/kernel/apparmor_restrict_unprivileged_userns ]] \
     && [[ "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns)" == "1" ]] \
     && [[ ! -f /etc/apparmor.d/bwrap ]] && [[ ! -f /etc/apparmor.d/bwrap-userns-restrict ]]; then
    log "Allowing /usr/bin/bwrap to create user namespaces (AppArmor exception)..."
    cat > /etc/apparmor.d/bwrap <<'APPARMOR'
abi <abi/4.0>,
include <tunables/global>

# Ubuntu restricts unprivileged user namespaces; this per-binary exception
# lets bubblewrap sandbox each person's coding agent in its own namespace.
profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,
  include if exists <local/bwrap>
}
APPARMOR
    apparmor_parser -r /etc/apparmor.d/bwrap || warn "apparmor_parser failed — sandboxed coding agents will not start until this profile loads."
  fi
  if sudo -u "$APP_USER" -H bwrap --ro-bind /usr /usr --ro-bind /lib /lib --ro-bind /bin /bin --proc /proc --dev /dev --unshare-pid -- /bin/true 2>/dev/null; then
    log "Sandbox ready: bwrap runs as $APP_USER."
  else
    warn "bwrap could not start a sandbox as $APP_USER — non-owner coding-agent calls will fail closed until it can."
  fi
}

ensure_nodejs
ensure_claude_code
ensure_cursor_cli
ensure_sandbox
# Make sure the just-linked bins are visible to subsequent steps in THIS shell.
export PATH="/usr/local/bin:/home/$APP_USER/.local/bin:$PATH"
log "Coding-agent CLIs installed (claude, cursor-agent/agent/cursor)."

# ---------------------------------------------------------------------------
# Step 5 — get the app onto the box at $APP_DIR
# ---------------------------------------------------------------------------
log "Step 5/9 — deploying application code to $APP_DIR"

detect_source_repo() {
    local d
    d="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
    if [[ -f "$d/pyproject.toml" ]] && grep -q '^name = "orchestrator"' "$d/pyproject.toml" 2>/dev/null; then
        printf '%s' "$d"
    fi
}
SOURCE_REPO="$(detect_source_repo || true)"

if [[ -d "$APP_DIR/.git" ]]; then
    log "Existing git checkout at $APP_DIR — pulling latest '$BRANCH'."
    git config --global --add safe.directory "$APP_DIR" 2>/dev/null || true
    git -C "$APP_DIR" fetch --all --quiet
    git -C "$APP_DIR" checkout "$BRANCH" --quiet
    git -C "$APP_DIR" pull --ff-only --quiet
elif [[ -n "$REPO_URL" ]]; then
    log "Cloning $REPO_URL (branch $BRANCH) into $APP_DIR."
    git clone --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
elif [[ -n "$SOURCE_REPO" && "$SOURCE_REPO" != "$APP_DIR" ]]; then
    log "Running from a local checkout at $SOURCE_REPO — copying it into $APP_DIR."
    mkdir -p "$APP_DIR"
    rsync -a --delete \
        --exclude '.venv' --exclude '__pycache__' --exclude '*.pyc' \
        --exclude '.env' \
        "$SOURCE_REPO"/ "$APP_DIR"/
elif [[ -d "$APP_DIR" && -f "$APP_DIR/pyproject.toml" ]]; then
    log "$APP_DIR already contains the app (not a git repo) — leaving code as-is."
else
    die "No source found. Pass --repo-url <git-url>, or run this script from inside a checkout of the aanya repo."
fi

chown -R "$APP_USER:$APP_USER" "$APP_DIR"
log "Application code in place."

# ---------------------------------------------------------------------------
# Step 5 — Postgres: ensure service is up, role + database exist
# ---------------------------------------------------------------------------
log "Step 6/9 — Postgres"
systemctl enable --now postgresql
# Wait briefly for postgres to accept connections after a fresh install.
for _ in $(seq 1 15); do
    sudo -u postgres pg_isready -q && break
    sleep 1
done
sudo -u postgres pg_isready -q || die "Postgres did not become ready in time."

# ---------------------------------------------------------------------------
# Step 6 — .env: merge existing target .env < --env-file < inline KEY=VALUE
# args < already-exported shell environment variables (highest priority).
# ---------------------------------------------------------------------------
log "Step 7/9 — writing $APP_DIR/.env"

declare -A ENV_VALUES

load_env_file_into() {
    local f="$1"
    [[ -f "$f" ]] || return 0
    while IFS='=' read -r k v; do
        [[ "$k" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || continue
        ENV_VALUES["$k"]="$v"
    done < <(grep -E '^[A-Za-z_][A-Za-z0-9_]*=' "$f" || true)
}

KNOWN_KEYS=(
    MODEL_PROVIDER
    ANTHROPIC_API_KEY ANTHROPIC_MODEL
    OPENAI_API_KEY OPENAI_MODEL
    DEEPSEEK_API_KEY DEEPSEEK_BASE_URL DEEPSEEK_MODEL
    DEEPSEEK_TEMPERATURE DEEPSEEK_TOP_P DEEPSEEK_MAX_TOKENS DEEPSEEK_STOP DEEPSEEK_SEED
    DATABASE_URL
    AANYA_API_TOKEN AANYA_HOST AANYA_PORT AANYA_HEADLESS
    AANYA_DEPLOYMENT AANYA_VAULT_KEY
    AANYA_DB_POOL_MIN AANYA_DB_POOL_MAX AANYA_QUOTA_DAILY_UNITS
    AANYA_MAX_WORKERS AANYA_MAX_WORKERS_PER_USER AANYA_RATE_ASK_PER_MIN
    ANTHROPIC_MAX_TOKENS
    VISION_PROVIDER VISION_MODEL
    VOICE_TTS_VOICE VOICE_STT_LANGUAGE
    AANYA_CAPTURE_FLASH
    CURSOR_API_KEY
)

# Priority, lowest to highest (each later load overwrites matching keys):
load_env_file_into "$APP_DIR/.env"          # 1. whatever is already deployed
[[ -n "$ENV_FILE_ARG" ]] && load_env_file_into "$ENV_FILE_ARG"   # 2. --env-file
for pair in "${INLINE_ENV_ARGS[@]}"; do     # 3. KEY=VALUE args on the command line
    k="${pair%%=*}"; v="${pair#*=}"
    [[ "$k" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || die "Bad KEY=VALUE argument: '$pair'"
    ENV_VALUES["$k"]="$v"
done
for k in "${KNOWN_KEYS[@]}"; do             # 4. already-exported shell env vars, highest priority
    v="${!k:-}"
    [[ -n "$v" ]] && ENV_VALUES["$k"]="$v"
done

# --- AANYA_API_TOKEN: generate one if none was supplied by any source ---
GENERATED_TOKEN="0"
if [[ -z "${ENV_VALUES[AANYA_API_TOKEN]:-}" ]]; then
    ENV_VALUES[AANYA_API_TOKEN]="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
    GENERATED_TOKEN="1"
fi

# --- DATABASE_URL: reuse if already set, else provision a local DB ---
if [[ -z "${ENV_VALUES[DATABASE_URL]:-}" ]]; then
    # Reuse the role's password across re-runs by deriving it from a
    # previously-generated one if this exact role already exists; otherwise
    # generate a fresh one. Stored nowhere except the resulting DATABASE_URL.
    if sudo -u postgres psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='$DB_ROLE'" | grep -q 1; then
        die "Postgres role '$DB_ROLE' already exists but no DATABASE_URL was found anywhere (existing .env, --env-file, args, environment). Pass DATABASE_URL=postgresql://$DB_ROLE:<password>@localhost:5432/$DB_NAME explicitly."
    fi
    DB_PASS="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
    sudo -u postgres psql -c "CREATE ROLE $DB_ROLE LOGIN PASSWORD '$DB_PASS';" >/dev/null
    log "Created Postgres role '$DB_ROLE'."
    ENV_VALUES[DATABASE_URL]="postgresql://$DB_ROLE:$DB_PASS@localhost:5432/$DB_NAME"
else
    log "DATABASE_URL already provided — skipping local role creation."
fi

# Create the database if it doesn't exist yet, regardless of where the role
# came from (idempotent either way).
if ! sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='$DB_NAME'" | grep -q 1; then
    owner="$DB_ROLE"
    sudo -u postgres psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='$owner'" | grep -q 1 || owner="postgres"
    sudo -u postgres psql -c "CREATE DATABASE $DB_NAME OWNER $owner;" >/dev/null
    log "Created database '$DB_NAME' (owner: $owner)."
else
    log "Database '$DB_NAME' already exists."
fi

# pgvector extension in the app database (needs the superuser, hence postgres).
sudo -u postgres psql -d "$DB_NAME" -c "CREATE EXTENSION IF NOT EXISTS vector;" >/dev/null 2>&1 \
    && log "pgvector extension enabled in '$DB_NAME'." \
    || warn "Could not enable the pgvector extension (indexed retrieval stays off; full scan is used)."

# --- defaults for anything still unset ---
[[ -z "${ENV_VALUES[MODEL_PROVIDER]:-}" ]] && ENV_VALUES[MODEL_PROVIDER]="claude"
[[ -z "${ENV_VALUES[ANTHROPIC_MODEL]:-}" ]] && ENV_VALUES[ANTHROPIC_MODEL]="claude-sonnet-5"
[[ -z "${ENV_VALUES[OPENAI_MODEL]:-}" ]] && ENV_VALUES[OPENAI_MODEL]="gpt-4o"
[[ -z "${ENV_VALUES[DEEPSEEK_BASE_URL]:-}" ]] && ENV_VALUES[DEEPSEEK_BASE_URL]="https://api.deepseek.com"
[[ -z "${ENV_VALUES[DEEPSEEK_MODEL]:-}" ]] && ENV_VALUES[DEEPSEEK_MODEL]="deepseek-chat"
[[ -z "${ENV_VALUES[AANYA_HOST]:-}" ]] && ENV_VALUES[AANYA_HOST]="127.0.0.1"
[[ -z "${ENV_VALUES[AANYA_PORT]:-}" ]] && ENV_VALUES[AANYA_PORT]="8080"
# Production (shared multi-user server) needs the credential-vault key: generate
# one if the operator selected production and did not supply it. 32 random bytes,
# url-safe base64 = a valid Fernet key. Never printed.
if [[ "${ENV_VALUES[AANYA_DEPLOYMENT]:-}" == "production" && -z "${ENV_VALUES[AANYA_VAULT_KEY]:-}" ]]; then
    ENV_VALUES[AANYA_VAULT_KEY]="$(head -c 32 /dev/urandom | base64 | tr '+/' '-_')"
    log "Generated AANYA_VAULT_KEY for the per-user credential vault (stored in .env; back it up — losing it makes stored user credentials unreadable)."
fi
# AANYA_HEADLESS deliberately left unset unless the operator overrides it —
# the app auto-detects "not darwin" as headless.

write_env_file() {
    local out="$APP_DIR/.env"
    local tmp; tmp="$(mktemp)"
    {
        echo "# Generated/updated by deploy/setup.sh — edit by hand as needed."
        echo "# This file holds secrets: mode 600, not committed, not printed by this script."
        echo
        echo "MODEL_PROVIDER=${ENV_VALUES[MODEL_PROVIDER]}"
        echo
        echo "ANTHROPIC_API_KEY=${ENV_VALUES[ANTHROPIC_API_KEY]:-}"
        echo "ANTHROPIC_MODEL=${ENV_VALUES[ANTHROPIC_MODEL]}"
        [[ -n "${ENV_VALUES[ANTHROPIC_MAX_TOKENS]:-}" ]] && echo "ANTHROPIC_MAX_TOKENS=${ENV_VALUES[ANTHROPIC_MAX_TOKENS]}"
        echo
        echo "OPENAI_API_KEY=${ENV_VALUES[OPENAI_API_KEY]:-}"
        echo "OPENAI_MODEL=${ENV_VALUES[OPENAI_MODEL]}"
        echo
        echo "DEEPSEEK_API_KEY=${ENV_VALUES[DEEPSEEK_API_KEY]:-}"
        echo "DEEPSEEK_BASE_URL=${ENV_VALUES[DEEPSEEK_BASE_URL]}"
        echo "DEEPSEEK_MODEL=${ENV_VALUES[DEEPSEEK_MODEL]}"
        for k in DEEPSEEK_TEMPERATURE DEEPSEEK_TOP_P DEEPSEEK_MAX_TOKENS DEEPSEEK_STOP DEEPSEEK_SEED; do
            [[ -n "${ENV_VALUES[$k]:-}" ]] && echo "$k=${ENV_VALUES[$k]}"
        done
        echo
        [[ -n "${ENV_VALUES[VISION_PROVIDER]:-}" ]] && echo "VISION_PROVIDER=${ENV_VALUES[VISION_PROVIDER]}"
        [[ -n "${ENV_VALUES[VISION_MODEL]:-}" ]] && echo "VISION_MODEL=${ENV_VALUES[VISION_MODEL]}"
        echo
        echo "DATABASE_URL=${ENV_VALUES[DATABASE_URL]}"
        echo
        echo "# ---- Server mode (aanya-server) ----"
        echo "AANYA_API_TOKEN=${ENV_VALUES[AANYA_API_TOKEN]}"
        echo "AANYA_HOST=${ENV_VALUES[AANYA_HOST]}"
        echo "AANYA_PORT=${ENV_VALUES[AANYA_PORT]}"
        echo "AANYA_HEADLESS=${ENV_VALUES[AANYA_HEADLESS]:-}"
        for k in AANYA_DEPLOYMENT AANYA_VAULT_KEY AANYA_DB_POOL_MIN AANYA_DB_POOL_MAX AANYA_QUOTA_DAILY_UNITS AANYA_MAX_WORKERS AANYA_MAX_WORKERS_PER_USER AANYA_RATE_ASK_PER_MIN; do
            [[ -n "${ENV_VALUES[$k]:-}" ]] && echo "$k=${ENV_VALUES[$k]}"
        done
        echo
        [[ -n "${ENV_VALUES[VOICE_TTS_VOICE]:-}" ]] && echo "VOICE_TTS_VOICE=${ENV_VALUES[VOICE_TTS_VOICE]}"
        [[ -n "${ENV_VALUES[VOICE_STT_LANGUAGE]:-}" ]] && echo "VOICE_STT_LANGUAGE=${ENV_VALUES[VOICE_STT_LANGUAGE]}"
        [[ -n "${ENV_VALUES[AANYA_CAPTURE_FLASH]:-}" ]] && echo "AANYA_CAPTURE_FLASH=${ENV_VALUES[AANYA_CAPTURE_FLASH]}"
        echo
        # Headless auth for cursor_agent / Cursor CLI (no browser login on a server).
        # Always emit the key line when set so re-runs don't silently drop it.
        [[ -n "${ENV_VALUES[CURSOR_API_KEY]:-}" ]] && echo "CURSOR_API_KEY=${ENV_VALUES[CURSOR_API_KEY]}"

        # Pass through everything else. write_env_file only knows how to emit
        # the fixed KNOWN_KEYS above — but ENV_VALUES (loaded from the
        # existing deployed .env) can hold ANY key at all: every per-service
        # integration a tool reads via os.environ (AWS_*, GODADDY_*,
        # COMPOSIO_*, GEMINI_*, etc.),
        # none of which this script knows the name of in advance. Without
        # this, a re-run silently DROPS every such key from the written
        # .env — a real incident: re-running for a domain/TLS change alone
        # wiped GITHUB_WEBHOOK_SECRET (breaking auto-deploy) plus every
        # other integration credential that had been added by hand after
        # the initial setup, with no error or warning.
        declare -A _known_key_set=()
        for k in "${KNOWN_KEYS[@]}"; do _known_key_set["$k"]=1; done
        _extra_keys=()
        for k in "${!ENV_VALUES[@]}"; do
            [[ -n "${_known_key_set[$k]:-}" ]] && continue
            _extra_keys+=("$k")
        done
        if [[ ${#_extra_keys[@]} -gt 0 ]]; then
            echo
            echo "# ---- Passed through as-is (not a key this script hardcodes) ----"
            IFS=$'\n' _extra_keys_sorted=($(sort <<<"${_extra_keys[*]}")); unset IFS
            for k in "${_extra_keys_sorted[@]}"; do
                echo "$k=${ENV_VALUES[$k]}"
            done
        fi
    } > "$tmp"
    install -o "$APP_USER" -g "$APP_USER" -m 600 "$tmp" "$out"
    rm -f "$tmp"
}
write_env_file
log "$APP_DIR/.env written (mode 600, owned by $APP_USER)."

if [[ -z "${ENV_VALUES[ANTHROPIC_API_KEY]:-}" && -z "${ENV_VALUES[OPENAI_API_KEY]:-}" && -z "${ENV_VALUES[DEEPSEEK_API_KEY]:-}" ]]; then
    warn "No model provider API key was supplied (ANTHROPIC_API_KEY / OPENAI_API_KEY / DEEPSEEK_API_KEY all empty)."
    warn "The service will start but every request will fail until you add one to $APP_DIR/.env and 'systemctl restart $SERVICE_NAME'."
fi
if [[ -z "${ENV_VALUES[CURSOR_API_KEY]:-}" ]]; then
    warn "CURSOR_API_KEY is unset — cursor_agent will fail auth on this headless host until you add one to $APP_DIR/.env (from https://cursor.com/dashboard/api) and restart."
fi

# ---------------------------------------------------------------------------
# Step 7 — Python venv + install the app
# ---------------------------------------------------------------------------
log "Step 8/9 — Python virtualenv"
if [[ ! -x "$APP_DIR/.venv/bin/python" ]]; then
    sudo -u "$APP_USER" python3 -m venv "$APP_DIR/.venv"
fi
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/pip" install --quiet -e "$APP_DIR"
log "Application installed into $APP_DIR/.venv."

# ---------------------------------------------------------------------------
# Step 8 — Caddy: reverse proxy + HTTPS
# ---------------------------------------------------------------------------
log "Step 9/9 — Caddy reverse proxy + HTTPS"

install_stock_caddy() {
    if command -v caddy >/dev/null 2>&1 && [[ "${1:-}" != "force" ]]; then
        return 0
    fi
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
        | gpg --yes --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
        | tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
    apt-get update -y
    apt-get install -y caddy
}

# For DuckDNS (DNS-01 challenge) Caddy needs the caddy-dns/duckdns plugin
# compiled in, which the stock apt package doesn't have. Get a custom static
# build from Caddy's own official build-download service (no local Go
# toolchain needed — this is what `xcaddy build --with
# github.com/caddy-dns/duckdns` produces, just built for us on Caddy's
# servers). Falls back to installing Go + running xcaddy locally if that
# service is unreachable.
install_duckdns_caddy() {
    local url="https://caddyserver.com/api/download?os=linux&arch=amd64&p=github.com%2Fcaddy-dns%2Fduckdns"
    local tmp; tmp="$(mktemp)"
    log "Fetching a Caddy build with the DuckDNS DNS-01 plugin..."
    if curl -fsSL "$url" -o "$tmp" && [[ -s "$tmp" ]] && chmod +x "$tmp" && "$tmp" version >/dev/null 2>&1; then
        systemctl stop caddy 2>/dev/null || true
        install -m 755 -o root -g root "$tmp" /usr/bin/caddy
        rm -f "$tmp"
        # Prevent apt from silently overwriting this custom binary with the
        # plugin-less stock package on a future `apt upgrade`.
        apt-mark hold caddy 2>/dev/null || true
        log "Installed custom Caddy build (with duckdns plugin) to /usr/bin/caddy."
        return 0
    fi
    rm -f "$tmp"
    warn "Caddy's build-download API was unreachable — falling back to building with xcaddy + Go."
    apt-get install -y golang-go
    export GOPATH="/root/go"
    export PATH="$PATH:$GOPATH/bin"
    go install github.com/caddyserver/xcaddy/cmd/xcaddy@latest
    systemctl stop caddy 2>/dev/null || true
    (cd /tmp && "$GOPATH/bin/xcaddy" build --with github.com/caddy-dns/duckdns --output /usr/bin/caddy)
    apt-mark hold caddy 2>/dev/null || true
    log "Built custom Caddy with xcaddy."
}

# Ensure the caddy system user + base service unit exist (from the stock
# package) even when we're about to swap in a custom binary for DuckDNS.
install_stock_caddy

USE_MODE="self-signed"
if [[ "$FORCE_SELF_SIGNED" != "1" && -n "$DOMAIN" ]]; then
    USE_MODE="domain"
elif [[ "$FORCE_SELF_SIGNED" != "1" && -n "$DUCKDNS_SUBDOMAIN" && -n "$DUCKDNS_TOKEN" ]]; then
    USE_MODE="duckdns"
fi

CADDY_SITE=""
PUBLIC_URL=""

case "$USE_MODE" in
domain)
    CADDY_SITE="$DOMAIN"
    PUBLIC_URL="https://$DOMAIN"
    log "Using real domain: $DOMAIN (Caddy will obtain a cert via HTTP-01)."
    cat > /etc/caddy/Caddyfile <<EOF
$([[ -n "$LE_EMAIL" ]] && printf '{\n\temail %s\n}\n\n' "$LE_EMAIL")$DOMAIN {
	encode zstd gzip

	reverse_proxy 127.0.0.1:${ENV_VALUES[AANYA_PORT]} {
		header_up X-Forwarded-For {remote_host}
	}


	header {
		Strict-Transport-Security "max-age=31536000; includeSubDomains"
		X-Content-Type-Options "nosniff"
		X-Frame-Options "DENY"
		Referrer-Policy "no-referrer"
	}
}
EOF
    ;;

duckdns)
    install_duckdns_caddy
    CADDY_SITE="${DUCKDNS_SUBDOMAIN}.duckdns.org"
    PUBLIC_URL="https://${CADDY_SITE}"

    log "Pointing $CADDY_SITE at this server's public IP via DuckDNS."
    if ! curl -fsS "https://www.duckdns.org/update?domains=${DUCKDNS_SUBDOMAIN}&token=${DUCKDNS_TOKEN}&ip=" | grep -q OK; then
        warn "DuckDNS update call did not return OK — check the subdomain/token. Continuing anyway."
    fi

    install -d -m 700 /etc/caddy
    printf 'DUCKDNS_TOKEN=%s\n' "$DUCKDNS_TOKEN" > /etc/caddy/duckdns.env
    chmod 600 /etc/caddy/duckdns.env

    mkdir -p /etc/systemd/system/caddy.service.d
    cat > /etc/systemd/system/caddy.service.d/duckdns.conf <<EOF
[Service]
EnvironmentFile=/etc/caddy/duckdns.env
EOF

    # Keep the DuckDNS A record fresh in case the box's public IP changes.
    cat > /usr/local/bin/aanya-duckdns-update.sh <<EOF
#!/usr/bin/env bash
curl -fsS "https://www.duckdns.org/update?domains=${DUCKDNS_SUBDOMAIN}&token=${DUCKDNS_TOKEN}&ip=" >/dev/null
EOF
    chmod 755 /usr/local/bin/aanya-duckdns-update.sh
    cat > /etc/systemd/system/aanya-duckdns.service <<'EOF'
[Unit]
Description=Refresh the aanya DuckDNS A record

[Service]
Type=oneshot
ExecStart=/usr/local/bin/aanya-duckdns-update.sh
EOF
    cat > /etc/systemd/system/aanya-duckdns.timer <<'EOF'
[Unit]
Description=Periodically refresh the aanya DuckDNS A record

[Timer]
OnBootSec=1min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
EOF
    systemctl daemon-reload
    systemctl enable --now aanya-duckdns.timer

    cat > /etc/caddy/Caddyfile <<EOF
$([[ -n "$LE_EMAIL" ]] && printf '{\n\temail %s\n}\n\n' "$LE_EMAIL")${CADDY_SITE} {
	encode zstd gzip

	tls {
		dns duckdns {env.DUCKDNS_TOKEN}
	}

	reverse_proxy 127.0.0.1:${ENV_VALUES[AANYA_PORT]} {
		header_up X-Forwarded-For {remote_host}
	}


	header {
		Strict-Transport-Security "max-age=31536000; includeSubDomains"
		X-Content-Type-Options "nosniff"
		X-Frame-Options "DENY"
		Referrer-Policy "no-referrer"
	}
}
EOF
    ;;

self-signed)
    warn "########################################################################"
    warn "# No --domain or --duckdns-subdomain/--duckdns-token given (or         #"
    warn "# --self-signed was requested) — falling back to a SELF-SIGNED cert.   #"
    warn "# Phone/browser will show an untrusted-certificate warning until this  #"
    warn "# is re-run with a real domain or DuckDNS credentials.                 #"
    warn "########################################################################"
    install -d -m 755 /etc/caddy/tls
    if [[ ! -f /etc/caddy/tls/self-signed.crt ]]; then
        server_ip="$(curl -fsS --max-time 5 https://api.ipify.org || hostname -I | awk '{print $1}')"
        openssl req -x509 -nodes -newkey rsa:2048 -days 825 \
            -keyout /etc/caddy/tls/self-signed.key \
            -out /etc/caddy/tls/self-signed.crt \
            -subj "/CN=${server_ip:-aanya-server}" \
            -addext "subjectAltName=IP:${server_ip:-127.0.0.1}" 2>/dev/null
        chmod 600 /etc/caddy/tls/self-signed.key
    fi
    # The stock caddy systemd unit runs as the "caddy" user; it must be able
    # to read the key or startup fails with "permission denied". Applied on
    # every run so re-runs also fix a pre-existing root-owned cert.
    if id caddy >/dev/null 2>&1; then
        chown caddy:caddy /etc/caddy/tls/self-signed.key /etc/caddy/tls/self-signed.crt
    fi
    PUBLIC_URL="https://$(curl -fsS --max-time 5 https://api.ipify.org || hostname -I | awk '{print $1}')"
    cat > /etc/caddy/Caddyfile <<EOF
:443 {
	tls /etc/caddy/tls/self-signed.crt /etc/caddy/tls/self-signed.key
	encode zstd gzip

	reverse_proxy 127.0.0.1:${ENV_VALUES[AANYA_PORT]} {
		header_up X-Forwarded-For {remote_host}
	}

}

:80 {
	redir https://{host}{uri} permanent
}
EOF
    ;;
esac

systemctl enable caddy
systemctl restart caddy
log "Caddy configured and (re)started."

# ---------------------------------------------------------------------------
# systemd service for the app itself
# ---------------------------------------------------------------------------
log "Installing systemd service '$SERVICE_NAME'"
sed "s/__USER__/$APP_USER/g; s#/opt/aanya#$APP_DIR#g" "$APP_DIR/deploy/aanya-server.service" \
    > "/etc/systemd/system/${SERVICE_NAME}.service"
systemctl daemon-reload
systemctl enable "$SERVICE_NAME"
systemctl restart "$SERVICE_NAME"
log "Service '$SERVICE_NAME' (re)started."

# ---------------------------------------------------------------------------
# Firewall
# ---------------------------------------------------------------------------
if [[ "$SKIP_FIREWALL" != "1" ]]; then
    log "Configuring ufw"
    if command -v ufw >/dev/null 2>&1; then
        ufw allow 22/tcp  >/dev/null
        ufw allow 80/tcp  >/dev/null
        ufw allow 443/tcp >/dev/null
        if ufw status | grep -q "Status: active"; then
            log "ufw already active — rules ensured."
        else
            # --force so a non-interactive run never hangs on the confirmation
            # prompt; port 22 is allowed above BEFORE enabling, so this can't
            # lock out the current SSH session.
            ufw --force enable >/dev/null
            log "ufw enabled (22, 80, 443 open)."
        fi
    else
        warn "ufw not found — skipping firewall configuration."
    fi
else
    log "Skipping firewall configuration (--skip-firewall)."
fi

# ---------------------------------------------------------------------------
# Healthcheck
# ---------------------------------------------------------------------------
log "Running healthcheck"

wait_for_health() {
    local url="$1" tries="${2:-20}"
    for _ in $(seq 1 "$tries"); do
        if curl -fsSk --max-time 5 "$url" >/dev/null 2>&1; then
            return 0
        fi
        sleep 2
    done
    return 1
}

LOCAL_HEALTH_URL="http://127.0.0.1:${ENV_VALUES[AANYA_PORT]}/health"
if wait_for_health "$LOCAL_HEALTH_URL" 20; then
    log "Local healthcheck OK: $LOCAL_HEALTH_URL"
    LOCAL_HEALTH="OK"
else
    warn "Local healthcheck FAILED at $LOCAL_HEALTH_URL — check: journalctl -u $SERVICE_NAME -n 50"
    LOCAL_HEALTH="FAILED"
fi

PUBLIC_HEALTH="SKIPPED"
if [[ -n "$PUBLIC_URL" ]]; then
    if wait_for_health "${PUBLIC_URL}/health" 20; then
        log "Public HTTPS healthcheck OK: ${PUBLIC_URL}/health"
        PUBLIC_HEALTH="OK"
    else
        warn "Public HTTPS healthcheck FAILED at ${PUBLIC_URL}/health — cert issuance can take a minute; check: journalctl -u caddy -n 50"
        PUBLIC_HEALTH="FAILED"
    fi
fi

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
echo
log "==================== aanya server setup complete ===================="
echo "  App directory:       $APP_DIR"
echo "  Service:              systemctl status $SERVICE_NAME"
echo "  Logs:                 journalctl -u $SERVICE_NAME -f"
echo "  Caddy logs:            journalctl -u caddy -f"
echo "  Local healthcheck:      $LOCAL_HEALTH  ($LOCAL_HEALTH_URL)"
echo "  Public healthcheck:      $PUBLIC_HEALTH  (${PUBLIC_URL:-n/a}/health)"
echo "  URL:                      ${PUBLIC_URL:-<none configured>}"
if [[ "$GENERATED_TOKEN" == "1" ]]; then
    echo
    echo "  A new API token was generated for you (needed to use the web UI/API):"
    echo "    ${ENV_VALUES[AANYA_API_TOKEN]}"
    echo "  It is saved in $APP_DIR/.env — keep it secret, it grants full shell/tool access."
fi
if [[ -z "${ENV_VALUES[ANTHROPIC_API_KEY]:-}" && -z "${ENV_VALUES[OPENAI_API_KEY]:-}" && -z "${ENV_VALUES[DEEPSEEK_API_KEY]:-}" ]]; then
    echo
    echo "  STILL NEEDED — no model provider key is set. Add one of:"
    echo "    ANTHROPIC_API_KEY=... (with MODEL_PROVIDER=claude)"
    echo "    OPENAI_API_KEY=...    (with MODEL_PROVIDER=openai)"
    echo "    DEEPSEEK_API_KEY=...  (with MODEL_PROVIDER=deepseek)"
    echo "  to $APP_DIR/.env, then: systemctl restart $SERVICE_NAME"
fi
if [[ -z "${ENV_VALUES[CURSOR_API_KEY]:-}" ]]; then
    echo
    echo "  OPTIONAL but needed for cursor_agent on this server:"
    echo "    CURSOR_API_KEY=...  (https://cursor.com/dashboard/api)"
    echo "  to $APP_DIR/.env, then: systemctl restart $SERVICE_NAME"
fi
if [[ "$USE_MODE" == "self-signed" ]]; then
    echo
    echo "  NOTE: running on a self-signed certificate — re-run with --domain or"
    echo "  --duckdns-subdomain/--duckdns-token for a trusted certificate."
fi
echo
echo "  Test it:"
echo "    curl ${PUBLIC_URL:-http://127.0.0.1:8080}/health"
echo "    curl -X POST ${PUBLIC_URL:-http://127.0.0.1:8080}/ask \\"
echo "      -H \"Authorization: Bearer \$AANYA_API_TOKEN\" \\"
echo "      -H 'Content-Type: application/json' \\"
echo "      -d '{\"text\":\"what is 47 times 3? just the number\"}'"
echo "========================================================================"
