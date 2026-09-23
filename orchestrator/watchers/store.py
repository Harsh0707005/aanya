"""Durable watcher store (Postgres) — watcher configs must survive daemon
restarts, exactly like schedules must survive restarts (see
orchestrator/schedules/store.py, whose shape this deliberately mirrors).

Best-effort like the rest of the DB layer: a missing/unreachable DB degrades
to empty/no-op rather than crashing the daemon.
"""

import json
import os
import sys
import threading

try:
    import psycopg
except ImportError:
    psycopg = None

from .. import user_scope

_SCHEMA = """
CREATE TABLE IF NOT EXISTS watchers (
    id SERIAL PRIMARY KEY,
    type TEXT NOT NULL,
    name TEXT NOT NULL,
    config TEXT NOT NULL DEFAULT '{}',
    instructions TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'stopped',
    last_event_at TIMESTAMPTZ,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS watcher_events (
    id SERIAL PRIMARY KEY,
    watcher_id INTEGER NOT NULL REFERENCES watchers(id) ON DELETE CASCADE,
    payload TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

# Same failure-dedup pattern as schedules/store.py: report a state CHANGE
# (broke / recovered) rather than every single failed poll.
_last_failure: str | None = None


def _note_failure(exc: Exception) -> None:
    global _last_failure
    summary = (str(exc).strip().splitlines() or [str(exc)])[0]
    if summary == _last_failure:
        return
    _last_failure = summary
    print(f"[watchers] warning: store unavailable: {summary}", file=sys.stderr)


def _note_success() -> None:
    global _last_failure
    if _last_failure is not None:
        _last_failure = None
        print("[watchers] store is reachable again.", file=sys.stderr)


# DDL runs at most once per process, guarded by the SAME advisory-lock key
# every self-migrating module in this project reuses on purpose (see
# memory/store.py's incident writeup on why re-running multi-table DDL on
# every connection is a real deadlock hazard, not just wasted work).
_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001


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
            # Per-user scoping foundation — see orchestrator/user_scope.py.
            # Schema-only for now: list_running() must stay system-wide (the
            # daemon resumes every user's watchers, not just one), and this
            # store is exercised from the standalone daemon process, which
            # doesn't carry request-scoped user identity — see that
            # module's docstring on the propagation gap.
            user_scope.add_user_id_column(cur, "watchers")
        conn.commit()
        _schema_ready = True


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = psycopg.connect(dsn, connect_timeout=5)
        _ensure_schema(conn)
        _note_success()
        return conn
    except Exception as exc:
        _note_failure(exc)
        return None


def _row_to_dict(row) -> dict:
    (wid, type_, name, config_json, instructions, status, last_event_at, last_error, created_at) = row
    return {
        "id": wid,
        "type": type_,
        "name": name,
        "config": json.loads(config_json or "{}"),
        "instructions": instructions or "",
        "status": status,
        "last_event_at": last_event_at,
        "last_error": last_error,
        "created_at": created_at,
    }


_COLUMNS = "id, type, name, config, instructions, status, last_event_at, last_error, created_at"


def create_watcher(type_name: str, name: str, config: dict, instructions: str = "") -> dict | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO watchers (type, name, config, instructions, status) "
                f"VALUES (%s, %s, %s, %s, 'stopped') RETURNING {_COLUMNS}",
                (type_name, name, json.dumps(config or {}), instructions or ""),
            )
            row = cur.fetchone()
        conn.commit()
        return _row_to_dict(row)
    except Exception as exc:
        print(f"[watchers] warning: failed to create watcher: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def get_watcher(watcher_id: int) -> dict | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_COLUMNS} FROM watchers WHERE id = %s", (watcher_id,))
            row = cur.fetchone()
        return _row_to_dict(row) if row else None
    except Exception as exc:
        print(f"[watchers] warning: failed to fetch watcher #{watcher_id}: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def list_watchers() -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_COLUMNS} FROM watchers ORDER BY id ASC")
            rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows]
    except Exception as exc:
        print(f"[watchers] warning: failed to list watchers: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def list_running() -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_COLUMNS} FROM watchers WHERE status = 'running' ORDER BY id ASC")
            rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows]
    except Exception as exc:
        print(f"[watchers] warning: failed to list running watchers: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def update_status(watcher_id: int, status: str, last_error: str | None = None) -> bool:
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            if last_error is not None:
                cur.execute(
                    "UPDATE watchers SET status = %s, last_error = %s WHERE id = %s",
                    (status, last_error, watcher_id),
                )
            else:
                cur.execute("UPDATE watchers SET status = %s WHERE id = %s", (status, watcher_id))
            updated = cur.rowcount > 0
        conn.commit()
        return updated
    except Exception as exc:
        print(f"[watchers] warning: failed to update watcher #{watcher_id}: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


def touch_last_event(watcher_id: int) -> None:
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE watchers SET last_event_at = now() WHERE id = %s", (watcher_id,))
        conn.commit()
    except Exception as exc:
        print(f"[watchers] warning: failed to touch watcher #{watcher_id}: {exc}", file=sys.stderr)
    finally:
        conn.close()


def delete_watcher(watcher_id: int) -> bool:
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM watchers WHERE id = %s", (watcher_id,))
            deleted = cur.rowcount > 0
        conn.commit()
        return deleted
    except Exception as exc:
        print(f"[watchers] warning: failed to delete watcher #{watcher_id}: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


def log_event(watcher_id: int, payload: dict) -> None:
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO watcher_events (watcher_id, payload) VALUES (%s, %s)",
                (watcher_id, json.dumps(payload, default=str)),
            )
        conn.commit()
    except Exception as exc:
        print(f"[watchers] warning: failed to log event for watcher #{watcher_id}: {exc}", file=sys.stderr)
    finally:
        conn.close()


def recent_events(watcher_id: int, limit: int = 20) -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT payload, created_at FROM watcher_events WHERE watcher_id = %s "
                "ORDER BY created_at DESC LIMIT %s",
                (watcher_id, limit),
            )
            rows = cur.fetchall()
        return [{"payload": json.loads(p or "{}"), "created_at": ts} for p, ts in rows]
    except Exception as exc:
        print(f"[watchers] warning: failed to fetch events for watcher #{watcher_id}: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()
