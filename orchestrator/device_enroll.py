"""Join codes and keys for machines running aanya's agent.

A person's own computer signs in with their account (the desktop app). A
server has no person at it, so it joins differently:

  1. aanya mints a ONE-TIME join code for the person who asked
     (`mint`), valid for an hour, tied to a machine name.
  2. The agent on the machine posts the code to POST /device/enroll and gets
     its own long-lived key back (`redeem`). The code is spent.
  3. The agent connects to /device/ws with that key (`resolve`). The key only
     ever opens the device link: it is not a session and cannot call the API.

The machine then appears as one of that person's devices, under the device id
the SERVER assigned (a key cannot claim another device's id). A machine
restored from a snapshot carries the old key but reports a different host id;
it is connected as a separate device so the two never collide.

Codes and keys are stored hashed. Revoking a machine (`revoke`) makes its key
useless at once; an agent silent for `STALE_DAYS` is dropped by `purge_stale`.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import sys
import threading

from . import db

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

CODE_TTL_MINUTES = 60
STALE_DAYS = 30
TOKEN_PREFIX = "adev_"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS device_enrollments (
    id BIGSERIAL PRIMARY KEY,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    code_hash TEXT,
    code_expires_at TIMESTAMPTZ,
    token_hash TEXT,
    device_id TEXT,
    platform TEXT,
    host_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    enrolled_at TIMESTAMPTZ,
    last_seen_at TIMESTAMPTZ,
    revoked_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS device_enrollments_code ON device_enrollments (code_hash);
CREATE INDEX IF NOT EXISTS device_enrollments_token ON device_enrollments (token_hash);
"""
_SCHEMA_LOCK_KEY = 727001
_schema_ready = False
_schema_lock = threading.Lock()


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    global _schema_ready
    conn = None
    try:
        conn = db.connect(dsn, connect_timeout=5)
        if not _schema_ready:
            with _schema_lock:
                if not _schema_ready:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
                        cur.execute(_SCHEMA)
                    conn.commit()
                    _schema_ready = True
        return conn
    except Exception as exc:
        print(f"[device_enroll] warning: store unavailable: {type(exc).__name__}: {exc}", file=sys.stderr)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        return None


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _new_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I
    groups = ["".join(secrets.choice(alphabet) for _ in range(5)) for _ in range(3)]
    return "AJ-" + "-".join(groups)


def mint(owner: str, name: str) -> dict | None:
    """A fresh one-time join code for `owner`'s machine `name`. Any earlier
    unused code for the same name is replaced. None when the store is down."""
    code = _new_code()
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM device_enrollments WHERE owner = %s AND lower(name) = lower(%s) AND token_hash IS NULL",
                (str(owner), name),
            )
            cur.execute(
                "INSERT INTO device_enrollments (owner, name, code_hash, code_expires_at) "
                "VALUES (%s, %s, %s, now() + make_interval(mins => %s)) RETURNING id",
                (str(owner), name, _hash(code), CODE_TTL_MINUTES),
            )
            eid = cur.fetchone()[0]
        conn.commit()
        return {"id": eid, "code": code, "minutes": CODE_TTL_MINUTES}
    except Exception as exc:
        print(f"[device_enroll] warning: mint failed: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def redeem(code: str, *, platform: str = "", host_id: str = "") -> dict | None:
    """Spend a join code. Returns {token, device_id, name, owner, id} or None
    when the code is unknown, used, or expired."""
    code = (code or "").strip().upper()
    if not code:
        return None
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE device_enrollments SET code_hash = NULL, token_hash = %s, enrolled_at = now(), "
                "last_seen_at = now(), platform = %s, host_id = %s, device_id = 'agent-' || id::text "
                "WHERE code_hash = %s AND code_expires_at > now() AND token_hash IS NULL AND revoked_at IS NULL "
                "RETURNING id, owner, name, device_id",
                (_hash(token), (platform or "")[:20], (host_id or "")[:100], _hash(code)),
            )
            row = cur.fetchone()
            if row:
                # A machine that joins again replaces its earlier key.
                cur.execute(
                    "UPDATE device_enrollments SET revoked_at = now() WHERE owner = %s AND lower(name) = lower(%s) "
                    "AND id <> %s AND revoked_at IS NULL",
                    (row[1], row[2], row[0]),
                )
        conn.commit()
    except Exception as exc:
        print(f"[device_enroll] warning: redeem failed: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()
    if not row:
        return None
    return {"id": row[0], "owner": row[1], "name": row[2], "device_id": row[3], "token": token}


def resolve(token: str, *, host_id: str = "") -> dict | None:
    """The enrollment a device key belongs to, or None (unknown / revoked).
    `restored` is True when the key arrives from a different machine than the
    one that joined (a snapshot copy)."""
    token = (token or "").strip()
    if not token.startswith(TOKEN_PREFIX):
        return None
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE device_enrollments SET last_seen_at = now() "
                "WHERE token_hash = %s AND revoked_at IS NULL RETURNING id, owner, name, device_id, host_id",
                (_hash(token),),
            )
            row = cur.fetchone()
        conn.commit()
    except Exception as exc:
        print(f"[device_enroll] warning: resolve failed: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()
    if not row:
        return None
    saved_host = (row[4] or "").strip()
    host_id = (host_id or "").strip()
    return {"id": row[0], "owner": row[1], "name": row[2], "device_id": row[3],
            "restored": bool(saved_host and host_id and saved_host != host_id), "host_id": host_id}


def is_device_token(token: str) -> bool:
    return (token or "").strip().startswith(TOKEN_PREFIX)


def for_owner(owner: str) -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, name, device_id, platform, enrolled_at, last_seen_at, "
                "(token_hash IS NULL) AS waiting, code_expires_at > now() AS code_valid "
                "FROM device_enrollments WHERE owner = %s AND revoked_at IS NULL ORDER BY id",
                (str(owner),),
            )
            return [
                {"id": r[0], "name": r[1], "device_id": r[2], "platform": r[3], "enrolled_at": r[4],
                 "last_seen_at": r[5], "waiting": bool(r[6]), "code_valid": bool(r[7])}
                for r in cur.fetchall()
            ]
    except Exception:
        return []
    finally:
        conn.close()


def revoke(owner: str, name: str) -> int:
    """Make every key and unused code for `owner`'s machine `name` useless."""
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE device_enrollments SET revoked_at = now(), code_hash = NULL "
                "WHERE owner = %s AND lower(name) = lower(%s) AND revoked_at IS NULL",
                (str(owner), name),
            )
            n = cur.rowcount
        conn.commit()
        return n
    except Exception:
        return 0
    finally:
        conn.close()


def purge_stale(days: int = STALE_DAYS) -> int:
    """Revoke agents that have not connected for `days`, and drop unused codes
    that expired. Run at server start."""
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE device_enrollments SET revoked_at = now() WHERE revoked_at IS NULL "
                "AND token_hash IS NOT NULL AND last_seen_at < now() - make_interval(days => %s)",
                (days,),
            )
            n = cur.rowcount
            cur.execute(
                "DELETE FROM device_enrollments WHERE token_hash IS NULL AND code_expires_at < now() - interval '1 day'"
            )
        conn.commit()
        return n
    except Exception:
        return 0
    finally:
        conn.close()
