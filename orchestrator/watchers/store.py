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

from .. import db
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
        conn = db.connect(dsn, connect_timeout=5)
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
                f"INSERT INTO watchers (type, name, config, instructions, status, user_id) "
                f"VALUES (%s, %s, %s, %s, 'stopped', %s) RETURNING {_COLUMNS}",
                (type_name, name, json.dumps(config or {}), instructions or "", user_scope.stamp_user_id()),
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
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(f"SELECT {_COLUMNS} FROM watchers WHERE id = %s AND {scope_sql}", (watcher_id, *scope_params))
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
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(f"SELECT {_COLUMNS} FROM watchers WHERE {scope_sql} ORDER BY id ASC", scope_params)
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
            scope_sql, scope_params = user_scope.scope_clause()
            if last_error is not None:
                cur.execute(
                    f"UPDATE watchers SET status = %s, last_error = %s WHERE id = %s AND {scope_sql}",
                    (status, last_error, watcher_id, *scope_params),
                )
            else:
                cur.execute(f"UPDATE watchers SET status = %s WHERE id = %s AND {scope_sql}",
                            (status, watcher_id, *scope_params))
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
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(f"DELETE FROM watchers WHERE id = %s AND {scope_sql}", (watcher_id, *scope_params))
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
            scope_sql, scope_params = user_scope.scope_clause("w.user_id")
            cur.execute(
                "SELECT e.payload, e.created_at FROM watcher_events e JOIN watchers w ON w.id = e.watcher_id "
                f"WHERE e.watcher_id = %s AND {scope_sql} ORDER BY e.created_at DESC LIMIT %s",
                (watcher_id, *scope_params, limit),
            )
            rows = cur.fetchall()
        return [{"payload": json.loads(p or "{}"), "created_at": ts} for p, ts in rows]
    except Exception as exc:
        print(f"[watchers] warning: failed to fetch events for watcher #{watcher_id}: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


# --------------------------------------------------------------- monitors
#
# Read-only views behind the /monitors API in orchestrator/server.py (Harsh
# calls the watchers system "monitors"). Shaped like every other reader in
# this module — best-effort, degrade to empty, never raise — with ONE
# deliberate difference: here an empty list and a broken store are not the
# same answer, so these return an explicit ok/error pair alongside the rows.
# A caller that only wants the data can ignore it; the API surfaces it so a
# device showing zero monitors can say WHY (nothing configured vs. the store
# is unreachable).


def _one_line(exc: Exception) -> str:
    """First line of an exception's message — the same summary
    `_note_failure` prints, reused so the API's `error` and the stderr
    warning can never disagree."""
    return (str(exc).strip().splitlines() or [str(exc)])[0]


def _store_unavailable_error() -> str:
    """Why the store is unavailable, as one line, for the API's `note`. Read
    at CALL time — `_last_failure` is only populated once a connect attempt
    has actually failed."""
    return _last_failure or "the watcher store is unavailable"


def store_error() -> str | None:
    """The most recent distinct store-failure message, or None when the last
    connect attempt succeeded (or none has been made in this process)."""
    return _last_failure


def _empty_overview() -> dict:
    """The empty shape GET /monitors degrades to. Deliberately does NOT read
    `_last_failure`: callers build this BEFORE `_connect()` runs, so any
    failure the upcoming attempt records would not be visible yet — they fill
    `error` in afterwards instead."""
    return {
        "ok": False,
        "error": None,
        "watchers": [],
        "event_counts": {},
        "latest_events": {},
    }


def _empty_detail() -> dict:
    """The empty shape GET /monitors/{id} degrades to — same reasoning as
    `_empty_overview`."""
    return {
        "ok": False,
        "error": None,
        "found": False,
        "watcher": None,
        "events": [],
        "event_count": 0,
    }


def monitors_snapshot() -> dict:
    """Every watcher plus, per watcher, its event count and its most recent
    event payload — the whole of GET /monitors in one connection.

    Returns {"ok", "error", "watchers", "event_counts", "latest_events"}. On
    an unreachable store everything is empty and `ok` is False, so the caller
    can distinguish "no monitors" from "couldn't read them"."""
    conn = _connect()
    if conn is None:
        return {**_empty_overview(), "error": _store_unavailable_error()}
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(f"SELECT {_COLUMNS} FROM watchers WHERE {scope_sql} ORDER BY id ASC", scope_params)
            watchers = [_row_to_dict(r) for r in cur.fetchall()]
            mine = [w["id"] for w in watchers]

            cur.execute("SELECT watcher_id, count(*) FROM watcher_events WHERE watcher_id = ANY(%s) GROUP BY watcher_id",
                        (mine,))
            event_counts = {int(wid): int(n) for wid, n in cur.fetchall()}

            # DISTINCT ON: the newest event per watcher, in the same single
            # pass — what the list view shows as "last found", without N
            # round trips (or N queries) per watcher.
            cur.execute(
                "SELECT DISTINCT ON (watcher_id) watcher_id, payload FROM watcher_events "
                "WHERE watcher_id = ANY(%s) ORDER BY watcher_id ASC, created_at DESC, id DESC",
                (mine,),
            )
            latest_events: dict[int, dict] = {}
            for wid, payload in cur.fetchall():
                try:
                    latest_events[int(wid)] = json.loads(payload or "{}")
                except (ValueError, TypeError):
                    latest_events[int(wid)] = {}
        return {
            "ok": True,
            "error": None,
            "watchers": watchers,
            "event_counts": event_counts,
            "latest_events": latest_events,
        }
    except Exception as exc:  # noqa: BLE001 — degrade, never raise into a request
        print(f"[watchers] warning: failed to read monitors: {exc}", file=sys.stderr)
        return {**_empty_overview(), "error": _one_line(exc)}
    finally:
        conn.close()


def monitor_detail(watcher_id: int, limit: int = 50) -> dict:
    """One watcher plus its newest `limit` events (newest first) — the whole
    of GET /monitors/{id} in one connection.

    Returns {"ok", "error", "found", "watcher", "events", "event_count"}.
    `found` False with `ok` True means the id isn't in the table (the API
    turns that into a 404); `ok` False means the store itself is unreachable
    and the id could not even be checked. Event rows carry their `id` because
    the API has to hand one to the client — `recent_events` above is the
    older, id-less view the daemon and the aanya tool already use."""
    conn = _connect()
    if conn is None:
        return {**_empty_detail(), "error": _store_unavailable_error()}
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(f"SELECT {_COLUMNS} FROM watchers WHERE id = %s AND {scope_sql}", (watcher_id, *scope_params))
            row = cur.fetchone()
            if row is None:
                return {
                    "ok": True,
                    "error": None,
                    "found": False,
                    "watcher": None,
                    "events": [],
                    "event_count": 0,
                }
            watcher = _row_to_dict(row)

            cur.execute("SELECT count(*) FROM watcher_events WHERE watcher_id = %s", (watcher_id,))
            event_count = int(cur.fetchone()[0])

            # created_at DESC, id DESC: newest first, with the id breaking
            # ties so two events in the same tick never come back in a
            # different order on two consecutive reads.
            cur.execute(
                "SELECT id, payload, created_at FROM watcher_events WHERE watcher_id = %s "
                "ORDER BY created_at DESC, id DESC LIMIT %s",
                (watcher_id, int(limit)),
            )
            events = []
            for eid, payload, created_at in cur.fetchall():
                try:
                    parsed = json.loads(payload or "{}")
                except (ValueError, TypeError):
                    parsed = {}
                events.append({"id": int(eid), "payload": parsed, "created_at": created_at})
        return {
            "ok": True,
            "error": None,
            "found": True,
            "watcher": watcher,
            "events": events,
            "event_count": event_count,
        }
    except Exception as exc:  # noqa: BLE001 — degrade, never raise into a request
        print(f"[watchers] warning: failed to read monitor #{watcher_id}: {exc}", file=sys.stderr)
        return {**_empty_detail(), "error": _one_line(exc)}
    finally:
        conn.close()
