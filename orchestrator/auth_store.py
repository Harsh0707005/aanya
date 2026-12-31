"""Durable users + sessions store (Postgres) — the account/session-token
identity layer beneath the legacy single `AANYA_API_TOKEN` bearer.

Self-migrating and best-effort, matching `memory/store.py`'s pattern exactly:
idempotent `CREATE TABLE IF NOT EXISTS` / `ADD COLUMN IF NOT EXISTS` DDL, a
`_schema_ready` flag guarding against re-running the multi-statement DDL
block on every connection (the real deadlock that pattern exists to avoid —
see `memory/store.py`'s own incident writeup), and the SAME shared
`pg_advisory_xact_lock` key every self-migrating module in this project
reuses on purpose.

**Password hashing is argon2id, and ONLY for passwords.** Session tokens are
a completely different mechanism: a high-entropy opaque random string
(`secrets.token_urlsafe(32)`) handed to the caller exactly once, with only its
deterministic SHA-256 hash ever stored — that's what makes "look this token up
by its hash" possible without ever keeping the raw, replayable secret at rest.
Hashing a session token with argon2 (slow, salted, non-deterministic by
design) would make every single authenticated request pay a deliberately
expensive KDF AND would prevent the direct hash-equality lookup this store
relies on — the two mechanisms solve different problems and must not be
conflated.

**The built-in "owner" identity.** A fixed row (`user_scope.OWNER_USER_ID`)
with an EMPTY `password_hash` — meaning password login is disabled for it —
upserted idempotently during schema init so every `user_id` column has a real
user to reference from the moment the schema first migrates. This is who the
legacy `AANYA_API_TOKEN` master-token bearer resolves to (see
`owner_resolved_user()`), and who pre-existing NULL-`user_id` rows are
effectively owned by (see `user_scope.py`'s scope-clause semantics). Its
email comes from `AANYA_OWNER_EMAIL` (default `owner@aanya.local`). The owner
is always the bootstrap admin (`is_admin = TRUE`); schema init promotes that
flag idempotently and never demotes it.

**Account statuses.** `'pending'` (awaiting invite approval — the default for
new signups), `'active'` (can log in; `resolve_session` only returns these),
`'declined'` (invite rejected), and `'suspended'` (pre-existing inactive
state). `AANYA_ADMIN_EMAILS` (comma-separated) emails are auto-created /
promoted as active admins at signup / schema init so an operator can never
lock themselves out.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import secrets
import sys
import threading
import uuid
from datetime import datetime, timedelta, timezone

try:
    import psycopg
except ImportError:
    psycopg = None

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHash, VerifyMismatchError

from . import db
from . import user_scope

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id UUID PRIMARY KEY,
    email TEXT NOT NULL,
    password_hash TEXT NOT NULL DEFAULT '',
    display_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    is_admin BOOLEAN NOT NULL DEFAULT false,
    approved_at TIMESTAMPTZ,
    approved_by UUID,
    declined_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Case-insensitive uniqueness, matching entities_name_lower_idx's pattern in
-- memory/store.py (a UNIQUE table-constraint can't use an expression).
CREATE UNIQUE INDEX IF NOT EXISTS users_email_lower_idx ON users (lower(email));

-- Additive columns for installs that already had the pre-admin users table.
ALTER TABLE users ADD COLUMN IF NOT EXISTS is_admin BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE users ADD COLUMN IF NOT EXISTS approved_at TIMESTAMPTZ;
ALTER TABLE users ADD COLUMN IF NOT EXISTS approved_by UUID;
ALTER TABLE users ADD COLUMN IF NOT EXISTS declined_at TIMESTAMPTZ;
-- Optional details a person chooses to give about themselves (Settings > Account).
ALTER TABLE users ADD COLUMN IF NOT EXISTS profile JSONB NOT NULL DEFAULT '{}'::jsonb;

CREATE TABLE IF NOT EXISTS sessions (
    id UUID PRIMARY KEY,
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL,
    user_agent TEXT,
    ip TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    revoked_at TIMESTAMPTZ,
    last_seen_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS sessions_token_hash_idx ON sessions (token_hash);
CREATE INDEX IF NOT EXISTS sessions_user_id_idx ON sessions (user_id);

-- One-time links for setting or resetting a password. Only a SHA-256 of the
-- token is stored, so a copy of this table cannot be used to take an account.
CREATE TABLE IF NOT EXISTS password_tokens (
    id UUID PRIMARY KEY,
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL,
    purpose TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    used_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS password_tokens_hash_idx ON password_tokens (token_hash);
CREATE INDEX IF NOT EXISTS password_tokens_user_idx ON password_tokens (user_id);
"""

# DDL run at most once per process, not on every connection — see
# memory/store.py's _ensure_schema for the deadlock this pattern avoids.
_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001

# 30 days — long enough that a logged-in device/app doesn't get silently
# booted, short enough that a leaked token doesn't stay valid forever.
_DEFAULT_SESSION_TTL_SECONDS = int(
    os.environ.get("AANYA_SESSION_TTL_SECONDS", str(60 * 60 * 24 * 30))
)

# Sliding renewal: a session that is used within this window of its expiry
# is pushed back out to a full TTL from now, so someone who opens the app
# regularly is never signed out — while one that sits unused still dies on
# schedule. Capped at an absolute lifetime from creation so a leaked token
# that keeps being used cannot live forever.
_SESSION_RENEW_WITHIN_SECONDS = int(
    os.environ.get("AANYA_SESSION_RENEW_WITHIN_SECONDS", str(60 * 60 * 24 * 7))
)
_SESSION_MAX_LIFETIME_SECONDS = int(
    os.environ.get("AANYA_SESSION_MAX_LIFETIME_SECONDS", str(60 * 60 * 24 * 365))
)

_hasher = PasswordHasher()

# Memoized after the first successful DB read (see owner_resolved_user()) —
# the owner row's email/display_name/status essentially never change at
# runtime, and the master-token auth path (used on every request today, with
# ZERO DB dependency) must not gain a per-request DB round trip just to
# report a nicer /auth/whoami. Falls back to env-derived defaults if the DB
# was unreachable the first time this was needed.
_owner_cache: dict | None = None
_owner_cache_lock = threading.Lock()

_VALID_STATUSES = frozenset({"pending", "active", "declined", "suspended"})


class StoreUnavailable(Exception):
    """The auth store could not be reached (or a query on it failed). Distinct
    from "this session does not exist": a caller must answer 503 (try again),
    never 401 (which makes a client sign the person out)."""


class EmailTakenError(Exception):
    """Raised by create_user() when the (case-insensitive) email is already
    registered — the caller maps this to HTTP 409."""


@dataclasses.dataclass
class ResolvedUser:
    """The concrete identity a request authenticated as — returned by the
    dependency in server.py that resolves EITHER the legacy master token
    (owner) or a valid session token."""

    user_id: uuid.UUID
    email: str
    display_name: str
    status: str
    is_owner: bool
    auth_method: str  # "master" | "session"
    is_admin: bool = False
    session_id: uuid.UUID | None = None
    created_at: object | None = None
    # {"id","created_at","expires_at","last_seen_at","user_agent","ip"} or
    # None for a master-token caller (there is no session to describe).
    session: dict | None = None


def _owner_email() -> str:
    return (os.environ.get("AANYA_OWNER_EMAIL") or "owner@aanya.local").strip().lower()


def _admin_emails() -> set[str]:
    """Emails listed in AANYA_ADMIN_EMAILS (comma-separated), trimmed and
    lowercased. Blanks ignored."""
    raw = os.environ.get("AANYA_ADMIN_EMAILS") or ""
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def _ensure_schema(conn) -> None:
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
            cur.execute(_SCHEMA)
            # Idempotent: the owner row is created once, ever; re-running
            # this on every process start must never touch it again (a
            # signed-in owner may have changed display_name/status since).
            cur.execute(
                "INSERT INTO users (id, email, password_hash, display_name, status, is_admin) "
                "VALUES (%s, %s, '', 'owner', 'active', TRUE) "
                "ON CONFLICT (id) DO NOTHING",
                (user_scope.OWNER_USER_ID, _owner_email()),
            )
            # Promote owner to admin without ever demoting; rescue pending only.
            cur.execute(
                "UPDATE users SET is_admin = TRUE "
                "WHERE id = %s AND is_admin IS NOT TRUE",
                (user_scope.OWNER_USER_ID,),
            )
            cur.execute(
                "UPDATE users SET status = 'active' "
                "WHERE id = %s AND status = 'pending'",
                (user_scope.OWNER_USER_ID,),
            )
            # AANYA_ADMIN_EMAILS: promote any EXISTING matching users.
            admin_emails = sorted(_admin_emails())
            if admin_emails:
                cur.execute(
                    "UPDATE users SET is_admin = TRUE "
                    "WHERE lower(email) = ANY(%s) AND is_admin IS NOT TRUE",
                    (admin_emails,),
                )
                cur.execute(
                    "UPDATE users SET status = 'active', "
                    "approved_at = COALESCE(approved_at, now()) "
                    "WHERE lower(email) = ANY(%s) AND status = 'pending'",
                    (admin_emails,),
                )
        conn.commit()
        _schema_ready = True


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
        _ensure_schema(conn)
        return conn
    except Exception as exc:
        print(f"[auth_store] warning: store unavailable: {exc}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    if not password_hash:
        # The owner row (and any account with login disabled) has an empty
        # hash — never a match, never even attempted against argon2.
        return False
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHash):
        return False
    except Exception:
        return False


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------


def _user_row_to_dict(row) -> dict:
    """Map a SELECT id, email, display_name, status, created_at, is_admin,
    approved_at, declined_at row into the public user dict."""
    return {
        "id": row[0],
        "email": row[1],
        "display_name": row[2],
        "status": row[3],
        "created_at": row[4],
        "is_admin": bool(row[5]) if row[5] is not None else False,
        "approved_at": row[6],
        "declined_at": row[7],
    }


_USER_SELECT = (
    "id, email, display_name, status, created_at, is_admin, approved_at, declined_at"
)


def signup_needs_approval() -> bool:
    """True when new accounts must wait for an admin (AANYA_SIGNUP_APPROVAL=1).
    Off by default: anyone who signs up can use aanya straight away."""
    return (os.environ.get("AANYA_SIGNUP_APPROVAL") or "").strip().lower() in ("1", "true", "yes", "on")


def create_user(email: str, password: str, display_name: str = "") -> dict:
    """Create an account. Active at once (approved_at = now) unless
    AANYA_SIGNUP_APPROVAL is on, in which case it is `pending`; emails in
    AANYA_ADMIN_EMAILS are always active and is_admin. Raises EmailTakenError on a
    duplicate (case-insensitive) email, ConnectionError if the store is
    unreachable."""
    email_norm = (email or "").strip().lower()
    conn = _connect()
    if conn is None:
        raise ConnectionError("database unavailable")
    uid = uuid.uuid4()
    pw_hash = hash_password(password)
    is_admin_email = email_norm in _admin_emails()
    # Open sign-up: every new account is active at once. AANYA_SIGNUP_APPROVAL=1
    # brings back the approval queue (new accounts wait as `pending`).
    active = is_admin_email or not signup_needs_approval()
    status = "active" if active else "pending"
    is_admin = bool(is_admin_email)
    try:
        with conn.cursor() as cur:
            if active:
                cur.execute(
                    "INSERT INTO users (id, email, password_hash, display_name, status, "
                    "is_admin, approved_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, now()) "
                    f"RETURNING {_USER_SELECT}",
                    (uid, email_norm, pw_hash, (display_name or "").strip(), status, is_admin),
                )
            else:
                cur.execute(
                    "INSERT INTO users (id, email, password_hash, display_name, status, "
                    "is_admin) "
                    "VALUES (%s, %s, %s, %s, %s, %s) "
                    f"RETURNING {_USER_SELECT}",
                    (uid, email_norm, pw_hash, (display_name or "").strip(), status, is_admin),
                )
            row = cur.fetchone()
        conn.commit()
        user_scope.clear_owner_cache()
        return _user_row_to_dict(row)
    except psycopg.errors.UniqueViolation:
        conn.rollback()
        raise EmailTakenError(email_norm)
    finally:
        conn.close()


def provision_user(user_id, email: str, display_name: str = "") -> bool:
    """Create an ACTIVE account with a caller-supplied id, no password, no
    approval queue — for auto-provisioned WhatsApp-native users (see
    whatsapp_agent.py). Idempotent on the id; best-effort (never raises):
    returns True if a row was created, False if it already existed or the
    store is unavailable."""
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (id, email, password_hash, display_name, status, "
                "is_admin, approved_at) "
                "VALUES (%s, %s, '', %s, 'active', false, now()) "
                "ON CONFLICT (id) DO NOTHING",
                (str(user_id), (email or "").strip().lower(), (display_name or "").strip()),
            )
            created = cur.rowcount
        conn.commit()
        user_scope.clear_owner_cache()
        return bool(created)
    except Exception as exc:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"[auth_store] provision_user failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


def set_display_name(user_id, name: str) -> None:
    """Update an account's display name (best-effort). Used when a WhatsApp
    user tells aanya their name during onboarding."""
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE users SET display_name = %s, updated_at = now() WHERE id = %s",
                ((name or "").strip(), str(user_id)),
            )
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"[auth_store] set_display_name failed: {type(exc).__name__}: {exc}", file=sys.stderr)
    finally:
        conn.close()


def find_user_for_login(email: str) -> dict | None:
    """Full row (including password_hash) for a login attempt. Never expose
    password_hash beyond this module."""
    email_norm = (email or "").strip().lower()
    if not email_norm:
        return None
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, email, password_hash, display_name, status, created_at, "
                "is_admin, approved_at, declined_at "
                "FROM users WHERE lower(email) = %s",
                (email_norm,),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return {
            "id": row[0],
            "email": row[1],
            "password_hash": row[2],
            "display_name": row[3],
            "status": row[4],
            "created_at": row[5],
            "is_admin": bool(row[6]) if row[6] is not None else False,
            "approved_at": row[7],
            "declined_at": row[8],
        }
    except Exception as exc:
        print(f"[auth_store] warning: failed to look up user: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


# Optional details a person may give about themselves. All free text, all
# optional, each capped; nothing here is required to use aanya.
PROFILE_FIELDS = ("gender", "country", "city", "timezone", "language")
_PROFILE_MAX = 80


def clean_profile(values: dict | None) -> dict:
    """Keep only known fields, as short trimmed text; an empty value clears it."""
    out: dict = {}
    for key in PROFILE_FIELDS:
        if values is None or key not in values:
            continue
        v = values.get(key)
        out[key] = "" if v is None else " ".join(str(v).split())[:_PROFILE_MAX]
    return out


def get_profile(user_id) -> dict | None:
    """Name, email and the optional details for one account; None if there is
    no such account (or the store is down)."""
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT email, display_name, profile FROM users WHERE id = %s", (str(user_id),))
            row = cur.fetchone()
        if not row:
            return None
        stored = row[2] if isinstance(row[2], dict) else {}
        out = {"email": row[0], "display_name": row[1] or ""}
        for key in PROFILE_FIELDS:
            out[key] = str(stored.get(key) or "")
        return out
    except Exception as exc:  # noqa: BLE001
        print(f"[auth_store] warning: failed to read profile {user_id}: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def update_profile(user_id, *, display_name: str | None = None, values: dict | None = None) -> dict | None:
    """Change the name and/or the optional details. Only the fields given are
    touched. Returns the profile as it now stands, or None when nothing could
    be saved (no such account, or the store is down)."""
    import json as _json

    cleaned = clean_profile(values)
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            if display_name is not None:
                cur.execute(
                    "UPDATE users SET display_name = %s, updated_at = now() WHERE id = %s",
                    (" ".join(str(display_name).split())[:_PROFILE_MAX], str(user_id)),
                )
            if cleaned:
                cur.execute(
                    "UPDATE users SET profile = COALESCE(profile, '{}'::jsonb) || %s::jsonb, updated_at = now() WHERE id = %s",
                    (_json.dumps(cleaned), str(user_id)),
                )
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"[auth_store] update_profile failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()
    return get_profile(user_id)


def get_user(user_id: uuid.UUID) -> dict | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_USER_SELECT} FROM users WHERE id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        return _user_row_to_dict(row) if row else None
    except Exception as exc:
        print(f"[auth_store] warning: failed to fetch user {user_id}: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def find_user_by_email(email: str) -> dict | None:
    """Look up a user by email (case-insensitive). Best-effort; None on miss
    or store failure."""
    email_norm = (email or "").strip().lower()
    if not email_norm:
        return None
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_USER_SELECT} FROM users WHERE lower(email) = %s",
                (email_norm,),
            )
            row = cur.fetchone()
        return _user_row_to_dict(row) if row else None
    except Exception as exc:
        print(f"[auth_store] warning: failed to look up email: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def _admin_list_row(row) -> dict:
    return {
        "id": row[0],
        "email": row[1],
        "display_name": row[2],
        "status": row[3],
        "is_admin": bool(row[4]) if row[4] is not None else False,
        "created_at": row[5],
        "updated_at": row[6],
        "last_active_at": row[7],
        "session_count": int(row[8] or 0),
    }


def list_users(limit: int = 50, offset: int = 0, status: str | None = None) -> list[dict]:
    """Admin listing: newest created first. Optional status filter.
    Best-effort — returns [] on store failure."""
    conn = _connect()
    if conn is None:
        return []
    try:
        limit = max(0, int(limit))
        offset = max(0, int(offset))
        clauses: list[str] = []
        params: list = []
        if status:
            clauses.append("u.status = %s")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.extend([limit, offset])
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT u.id, u.email, u.display_name, u.status, u.is_admin,
                       u.created_at, u.updated_at,
                       MAX(s.last_seen_at) AS last_active_at,
                       COUNT(s.id) AS session_count
                FROM users u
                LEFT JOIN sessions s ON s.user_id = u.id
                {where}
                GROUP BY u.id, u.email, u.display_name, u.status, u.is_admin,
                         u.created_at, u.updated_at
                ORDER BY u.created_at DESC
                LIMIT %s OFFSET %s
                """,
                params,
            )
            return [_admin_list_row(r) for r in cur.fetchall()]
    except Exception as exc:
        print(f"[auth_store] warning: failed to list users: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def count_users(status: str | None = None) -> int:
    """Total users, optionally filtered by status. Best-effort — 0 on failure."""
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            if status:
                cur.execute("SELECT COUNT(*) FROM users WHERE status = %s", (status,))
            else:
                cur.execute("SELECT COUNT(*) FROM users")
            return int(cur.fetchone()[0])
    except Exception as exc:
        print(f"[auth_store] warning: failed to count users: {exc}", file=sys.stderr)
        return 0
    finally:
        conn.close()


def get_user_detail(user_id: uuid.UUID) -> dict | None:
    """Full admin row (list_users fields plus approved_at/approved_by/
    declined_at). Best-effort — None on miss or store failure."""
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT u.id, u.email, u.display_name, u.status, u.is_admin,
                       u.created_at, u.updated_at,
                       MAX(s.last_seen_at) AS last_active_at,
                       COUNT(s.id) AS session_count,
                       u.approved_at, u.approved_by, u.declined_at
                FROM users u
                LEFT JOIN sessions s ON s.user_id = u.id
                WHERE u.id = %s
                GROUP BY u.id, u.email, u.display_name, u.status, u.is_admin,
                         u.created_at, u.updated_at, u.approved_at,
                         u.approved_by, u.declined_at
                """,
                (user_id,),
            )
            row = cur.fetchone()
        if row is None:
            return None
        detail = _admin_list_row(row[:9])
        detail["approved_at"] = row[9]
        detail["approved_by"] = row[10]
        detail["declined_at"] = row[11]
        return detail
    except Exception as exc:
        print(f"[auth_store] warning: failed to fetch user detail: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def set_user_status(
    user_id: uuid.UUID, status: str, actor_id: uuid.UUID | None = None
) -> dict | None:
    """Set a user's status. When becoming active, stamps approved_at /
    approved_by and clears declined_at; when declined, stamps declined_at.
    Non-active statuses also revoke live sessions. Returns the updated
    detail row, or None on failure / unknown user."""
    if status not in _VALID_STATUSES:
        return None
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            if status == "active":
                cur.execute(
                    "UPDATE users SET status = %s, updated_at = now(), "
                    "approved_at = now(), approved_by = %s, declined_at = NULL "
                    "WHERE id = %s",
                    (status, actor_id, user_id),
                )
            elif status == "declined":
                cur.execute(
                    "UPDATE users SET status = %s, updated_at = now(), "
                    "declined_at = now() WHERE id = %s",
                    (status, user_id),
                )
            else:
                cur.execute(
                    "UPDATE users SET status = %s, updated_at = now() WHERE id = %s",
                    (status, user_id),
                )
            if cur.rowcount == 0:
                conn.rollback()
                return None
            if status != "active":
                cur.execute(
                    "UPDATE sessions SET revoked_at = now() "
                    "WHERE user_id = %s AND revoked_at IS NULL",
                    (user_id,),
                )
        conn.commit()
        user_scope.clear_owner_cache()
        return get_user_detail(user_id)
    except Exception as exc:
        print(f"[auth_store] warning: failed to set user status: {exc}", file=sys.stderr)
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    finally:
        conn.close()


def set_user_admin(user_id: uuid.UUID, is_admin: bool) -> dict | None:
    """Set/clear the is_admin flag. Returns the updated detail row, or None
    on failure / unknown user."""
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE users SET is_admin = %s, updated_at = now() WHERE id = %s",
                (bool(is_admin), user_id),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return None
        conn.commit()
        return get_user_detail(user_id)
    except Exception as exc:
        print(f"[auth_store] warning: failed to set user admin: {exc}", file=sys.stderr)
        try:
            conn.rollback()
        except Exception:
            pass
        return None
    finally:
        conn.close()


# ---------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------


def create_session(
    user_id: uuid.UUID,
    user_agent: str = "",
    ip: str = "",
    ttl_seconds: int | None = None,
) -> tuple[str, dict] | None:
    """Create a session, returning (raw_token, session_dict) — the raw token
    is returned to the caller exactly once and never stored anywhere."""
    conn = _connect()
    if conn is None:
        return None
    raw_token = secrets.token_urlsafe(32)
    token_hash = _hash_token(raw_token)
    sid = uuid.uuid4()
    ttl = ttl_seconds if ttl_seconds is not None else _DEFAULT_SESSION_TTL_SECONDS
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=max(1, ttl))
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO sessions (id, user_id, token_hash, user_agent, ip, expires_at) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id, created_at, expires_at",
                (sid, user_id, token_hash, (user_agent or "")[:500], (ip or "")[:100], expires_at),
            )
            row = cur.fetchone()
        conn.commit()
        return raw_token, {"id": row[0], "created_at": row[1], "expires_at": row[2]}
    except Exception as exc:
        print(f"[auth_store] warning: failed to create session: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def resolve_session(raw_token: str) -> ResolvedUser | None:
    """Resolve a raw session token to its user, iff the session is neither
    revoked nor expired and the owning account is active. Updates
    last_seen_at as a side effect, and slides the expiry forward when the
    session is close to it (see _SESSION_RENEW_WITHIN_SECONDS).

    Returns None ONLY for a genuine miss (unknown token, revoked, expired,
    inactive account). Raises StoreUnavailable when the store is configured
    but unreachable / the query fails — the caller must answer 503, because
    a 401 makes the desktop app sign the person out. With no DATABASE_URL at
    all no session can exist, so that is an ordinary miss (None)."""
    raw_token = (raw_token or "").strip()
    if not raw_token:
        return None
    if not os.environ.get("DATABASE_URL") or psycopg is None:
        return None
    conn = _connect()
    if conn is None:
        raise StoreUnavailable("auth store unreachable")
    try:
        token_hash = _hash_token(raw_token)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT s.id, s.user_id, s.created_at, s.expires_at, s.user_agent, s.ip, "
                "u.email, u.display_name, u.status, u.created_at, u.is_admin "
                "FROM sessions s JOIN users u ON u.id = s.user_id "
                "WHERE s.token_hash = %s AND s.revoked_at IS NULL AND s.expires_at > now() "
                "AND u.status = 'active'",
                (token_hash,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            sid = row[0]
            new_expiry = _renewed_expiry(row[2], row[3])
            if new_expiry is not None:
                cur.execute(
                    "UPDATE sessions SET last_seen_at = now(), expires_at = %s WHERE id = %s",
                    (new_expiry, sid),
                )
                row = (*row[:3], new_expiry, *row[4:])
            else:
                cur.execute("UPDATE sessions SET last_seen_at = now() WHERE id = %s", (sid,))
        conn.commit()
        (
            sid,
            uid,
            created_at,
            expires_at,
            user_agent,
            ip,
            email,
            display_name,
            status,
            user_created_at,
            is_admin,
        ) = row
        return ResolvedUser(
            user_id=uid,
            email=email,
            display_name=display_name,
            status=status,
            is_owner=user_scope.is_owner(uid),
            auth_method="session",
            # An account listed in AANYA_OWNER_EMAILS has owner powers, which
            # include everything an admin may do.
            is_admin=bool(is_admin) or user_scope.is_owner(uid),
            session_id=sid,
            created_at=user_created_at,
            session={
                "id": str(sid),
                "created_at": created_at,
                "expires_at": expires_at,
                "last_seen_at": datetime.now(timezone.utc),
                "user_agent": user_agent,
                "ip": ip,
            },
        )
    except Exception as exc:
        print(f"[auth_store] warning: failed to resolve session: {exc}", file=sys.stderr)
        try:
            conn.rollback()
        except Exception:
            pass
        raise StoreUnavailable("auth store query failed") from exc
    finally:
        conn.close()


def _renewed_expiry(created_at, expires_at):
    """The new expiry for a session used now, or None to leave it alone."""
    if expires_at is None:
        return None
    now = datetime.now(timezone.utc)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if (expires_at - now).total_seconds() > _SESSION_RENEW_WITHIN_SECONDS:
        return None
    target = now + timedelta(seconds=max(1, _DEFAULT_SESSION_TTL_SECONDS))
    if created_at is not None:
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        cap = created_at + timedelta(seconds=max(1, _SESSION_MAX_LIFETIME_SECONDS))
        target = min(target, cap)
    if target <= expires_at:
        return None
    return target


def user_ids_for_emails(emails) -> frozenset | None:
    """Ids of ACTIVE accounts whose email (case-insensitive) is in `emails`.
    None when the store is unreachable (callers keep their last answer).
    Used by user_scope to resolve AANYA_OWNER_EMAILS."""
    wanted = sorted({(e or "").strip().lower() for e in emails if (e or "").strip()})
    if not wanted:
        return frozenset()
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM users WHERE lower(email) = ANY(%s) AND status = 'active'",
                (wanted,),
            )
            return frozenset(r[0] for r in cur.fetchall())
    except Exception as exc:
        print(f"[auth_store] warning: failed to resolve owner emails: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def find_session_by_token(raw_token: str) -> dict | None:
    """Look up a session by its raw token's hash, WITHOUT filtering on
    revoked/expiry state. Used ONLY by /auth/logout, so a repeat logout call
    with an already-revoked token still identifies a real session (and can
    therefore return 200/idempotent) instead of looking exactly like an
    unknown/garbage token. Never used for ordinary request authentication —
    resolve_session() is the strict version that everything else goes
    through."""
    raw_token = (raw_token or "").strip()
    if not raw_token:
        return None
    conn = _connect()
    if conn is None:
        return None
    try:
        token_hash = _hash_token(raw_token)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, user_id, revoked_at FROM sessions WHERE token_hash = %s",
                (token_hash,),
            )
            row = cur.fetchone()
        return {"id": row[0], "user_id": row[1], "revoked_at": row[2]} if row else None
    except Exception as exc:
        print(f"[auth_store] warning: failed to look up session: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def revoke_session(raw_token: str) -> int:
    """Revoke the session for this raw token. Idempotent: revoking an
    already-revoked (or unknown/master) token just returns 0. Returns the
    number of sessions revoked (0 or 1)."""
    raw_token = (raw_token or "").strip()
    if not raw_token:
        return 0
    conn = _connect()
    if conn is None:
        return 0
    try:
        token_hash = _hash_token(raw_token)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE sessions SET revoked_at = now() "
                "WHERE token_hash = %s AND revoked_at IS NULL",
                (token_hash,),
            )
            n = cur.rowcount
        conn.commit()
        return n
    except Exception as exc:
        print(f"[auth_store] warning: failed to revoke session: {exc}", file=sys.stderr)
        return 0
    finally:
        conn.close()


# ---------------------------------------------------------------------
# Password links (set a password / reset a forgotten one)
# ---------------------------------------------------------------------

# A link someone asked for themselves is short-lived. A link we send to
# somebody we have just invited gets longer, since we can't know when they
# will open the email.
_PASSWORD_TOKEN_TTL = {
    "reset": int(os.environ.get("AANYA_PASSWORD_RESET_TTL_SECONDS", str(60 * 60))),
    "welcome": int(os.environ.get("AANYA_PASSWORD_WELCOME_TTL_SECONDS", str(60 * 60 * 48))),
}


def _can_use_password_link(user_id, status: str) -> bool:
    """Only a normal, active account may set a password through a link. The
    owner row has login switched off on purpose, and declined or suspended
    accounts must not get back in this way."""
    return status == "active" and str(user_id) != str(user_scope.OWNER_USER_ID)


def create_password_token(user_id, purpose: str = "reset") -> str | None:
    """Make a one-time link token for this account and return the RAW token
    (the only place it ever exists in the clear; the caller puts it in an
    email). Earlier unused tokens for the same account stop working, so only
    the newest link is live. None when the account can't use one."""
    if purpose not in _PASSWORD_TOKEN_TTL:
        raise ValueError(f"unknown purpose: {purpose}")
    conn = _connect()
    if conn is None:
        return None
    raw = secrets.token_urlsafe(32)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM users WHERE id = %s", (user_id,))
            row = cur.fetchone()
            if not row or not _can_use_password_link(user_id, row[0]):
                conn.rollback()
                return None
            cur.execute(
                "UPDATE password_tokens SET used_at = now() "
                "WHERE user_id = %s AND used_at IS NULL",
                (user_id,),
            )
            cur.execute(
                "DELETE FROM password_tokens WHERE expires_at < now() - interval '7 days'"
            )
            cur.execute(
                "INSERT INTO password_tokens (id, user_id, token_hash, purpose, expires_at) "
                "VALUES (%s, %s, %s, %s, now() + make_interval(secs => %s))",
                (uuid.uuid4(), user_id, _hash_token(raw), purpose, _PASSWORD_TOKEN_TTL[purpose]),
            )
        conn.commit()
        return raw
    except Exception as exc:
        conn.rollback()
        print(f"[auth_store] warning: could not create password token: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def peek_password_token(raw_token: str) -> dict | None:
    """Is this link still good? Returns who it is for without using it up.
    None for anything unknown, used, expired, or for an account that can no
    longer use one: the caller must not say which."""
    raw_token = (raw_token or "").strip()
    if not raw_token or len(raw_token) > 200:
        return None
    conn = _connect()
    if conn is None:
        raise StoreUnavailable("database unavailable")
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT t.user_id, t.purpose, t.expires_at, u.email, u.display_name, u.status "
                "FROM password_tokens t JOIN users u ON u.id = t.user_id "
                "WHERE t.token_hash = %s AND t.used_at IS NULL AND t.expires_at > now()",
                (_hash_token(raw_token),),
            )
            row = cur.fetchone()
        if not row or not _can_use_password_link(row[0], row[5]):
            return None
        return {"user_id": row[0], "purpose": row[1], "expires_at": row[2],
                "email": row[3], "display_name": row[4]}
    except Exception as exc:
        print(f"[auth_store] warning: could not check password token: {exc}", file=sys.stderr)
        raise StoreUnavailable(str(exc))
    finally:
        conn.close()


def set_password_with_token(raw_token: str, new_password: str) -> dict | None:
    """Use the link: set the new password, end every signed-in session for the
    account, and make the link (and any other open links) unusable, all in one
    transaction. Returns {"user_id","email","display_name","purpose"} or None
    when the link is not valid. The claim of the token is a single UPDATE, so
    two requests racing on the same link cannot both succeed."""
    raw_token = (raw_token or "").strip()
    if not raw_token or len(raw_token) > 200:
        return None
    conn = _connect()
    if conn is None:
        raise StoreUnavailable("database unavailable")
    pw_hash = hash_password(new_password)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE password_tokens SET used_at = now() "
                "WHERE token_hash = %s AND used_at IS NULL AND expires_at > now() "
                "RETURNING user_id, purpose",
                (_hash_token(raw_token),),
            )
            claimed = cur.fetchone()
            if not claimed:
                conn.rollback()
                return None
            user_id, purpose = claimed
            cur.execute("SELECT email, display_name, status FROM users WHERE id = %s", (user_id,))
            user = cur.fetchone()
            if not user or not _can_use_password_link(user_id, user[2]):
                conn.rollback()
                return None
            cur.execute(
                "UPDATE users SET password_hash = %s, updated_at = now() WHERE id = %s",
                (pw_hash, user_id),
            )
            cur.execute(
                "UPDATE sessions SET revoked_at = now() "
                "WHERE user_id = %s AND revoked_at IS NULL",
                (user_id,),
            )
            cur.execute(
                "UPDATE password_tokens SET used_at = now() "
                "WHERE user_id = %s AND used_at IS NULL",
                (user_id,),
            )
        conn.commit()
        return {"user_id": user_id, "email": user[0], "display_name": user[1], "purpose": purpose}
    except Exception as exc:
        conn.rollback()
        print(f"[auth_store] warning: could not set password: {exc}", file=sys.stderr)
        raise StoreUnavailable(str(exc))
    finally:
        conn.close()


def owner_resolved_user() -> ResolvedUser:
    """The identity the legacy AANYA_API_TOKEN master-token bearer resolves
    to. Deliberately does at most ONE DB read ever per process (memoized) —
    this is on the hot path of every authenticated request today (via the
    scoping middleware in server.py), and that path must keep its existing
    zero-steady-state-DB-dependency reliability characteristics. The owner
    is always the bootstrap admin (`is_admin=True`)."""
    global _owner_cache
    if _owner_cache is None:
        with _owner_cache_lock:
            if _owner_cache is None:
                row = get_user(user_scope.OWNER_USER_ID)
                _owner_cache = row or {
                    "id": user_scope.OWNER_USER_ID,
                    "email": _owner_email(),
                    "display_name": "owner",
                    "status": "active",
                    "created_at": None,
                    "is_admin": True,
                }
    row = _owner_cache
    return ResolvedUser(
        user_id=row["id"],
        email=row["email"],
        display_name=row["display_name"],
        status=row["status"],
        is_owner=True,
        auth_method="master",
        is_admin=True,
        session_id=None,
        created_at=row.get("created_at"),
        session=None,
    )
