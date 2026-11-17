"""What each person's devices said about themselves when they connected.

The live device registry (``device_registry.py``) forgets a device a minute
after it goes quiet, by design. The admin panel also wants to know, for a
person who is NOT online right now, which app version and OS they last
connected from — so every device-link hello is noted here, and the row's
``last_seen_at`` is refreshed when the link closes.

Self-migrating, best-effort (a database problem never breaks the device
link), per-user scoped. Read only by the admin API.
"""

from __future__ import annotations

import sys
import threading

from . import db

_SCHEMA = """
CREATE TABLE IF NOT EXISTS device_seen (
    user_id       UUID NOT NULL,
    device_id     TEXT NOT NULL,
    name          TEXT NOT NULL DEFAULT '',
    platform      TEXT NOT NULL DEFAULT '',
    version       TEXT NOT NULL DEFAULT '',
    os_version    TEXT NOT NULL DEFAULT '',
    arch          TEXT NOT NULL DEFAULT '',
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, device_id)
);
"""
_SCHEMA_LOCK_KEY = 727001  # shared with every self-migrating module
_schema_ready = False
_schema_lock = threading.Lock()


def _connect():
    global _schema_ready
    conn = db.connect(connect_timeout=5)
    if not _schema_ready:
        with _schema_lock:
            if not _schema_ready:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
                    cur.execute(_SCHEMA)
                conn.commit()
                _schema_ready = True
    return conn


def _warn(what: str, exc: Exception) -> None:
    print(f"[device_history] warning: {what}: {exc}", file=sys.stderr)


def note(user_id, device_id: str, *, name: str = "", platform: str = "",
         version: str = "", os_version: str = "", arch: str = "") -> None:
    """A device just connected: upsert what it reported."""
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO device_seen (user_id, device_id, name, platform, version, os_version, arch)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (user_id, device_id) DO UPDATE SET
                        name = EXCLUDED.name,
                        platform = EXCLUDED.platform,
                        version = CASE WHEN EXCLUDED.version <> '' THEN EXCLUDED.version ELSE device_seen.version END,
                        os_version = CASE WHEN EXCLUDED.os_version <> '' THEN EXCLUDED.os_version ELSE device_seen.os_version END,
                        arch = CASE WHEN EXCLUDED.arch <> '' THEN EXCLUDED.arch ELSE device_seen.arch END,
                        last_seen_at = now()
                    """,
                    (str(user_id), str(device_id)[:200], (name or "")[:200], (platform or "")[:40],
                     (version or "")[:40], (os_version or "")[:80], (arch or "")[:20]),
                )
            conn.commit()
    except Exception as exc:  # pragma: no cover - best effort
        _warn("could not record device", exc)


def touch(user_id, device_id: str) -> None:
    """The device's link just closed: that is the last moment it was seen."""
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE device_seen SET last_seen_at = now() WHERE user_id = %s AND device_id = %s",
                    (str(user_id), str(device_id)[:200]),
                )
            conn.commit()
    except Exception as exc:  # pragma: no cover - best effort
        _warn("could not touch device", exc)


def for_users(user_ids) -> dict[str, list[dict]]:
    """Devices ever seen for these users, newest first, keyed by user id."""
    ids = [str(u) for u in user_ids if u]
    out: dict[str, list[dict]] = {}
    if not ids:
        return out
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT user_id, device_id, name, platform, version, os_version, arch,
                           first_seen_at, last_seen_at
                    FROM device_seen
                    WHERE user_id::text = ANY(%s)
                    ORDER BY last_seen_at DESC
                    """,
                    (ids,),
                )
                for row in cur.fetchall():
                    out.setdefault(str(row[0]), []).append(
                        {
                            "device_id": row[1],
                            "name": row[2],
                            "platform": row[3],
                            "version": row[4],
                            "os_version": row[5],
                            "arch": row[6],
                            "first_seen_at": row[7].isoformat() if row[7] else None,
                            "last_seen_at": row[8].isoformat() if row[8] else None,
                        }
                    )
    except Exception as exc:  # pragma: no cover - best effort
        _warn("could not read devices", exc)
    return out


def delete_for_user(user_id) -> int:
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM device_seen WHERE user_id = %s", (str(user_id),))
                n = cur.rowcount
            conn.commit()
            return int(n or 0)
    except Exception as exc:  # pragma: no cover - best effort
        _warn("could not delete devices", exc)
        return 0
