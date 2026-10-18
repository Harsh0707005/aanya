"""learn_sessions: one row per uploaded teach-by-demonstration recording.

Self-migrating and best-effort like every other store here: a missing database
makes reads empty and writes no-ops, never an exception. Rows are user-scoped
(user_scope): a user only ever sees and deletes their own sessions.

The bundle itself (event log, keyframes, and until processing succeeds the
video) lives on disk under ``session_dir(id)``; the row holds status, the
human-readable summary and the extracted knowledge as JSON.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import threading
from pathlib import Path

try:
    import psycopg
except Exception:  # pragma: no cover
    psycopg = None

from .. import db, user_scope

STATUSES = ("uploaded", "processing", "learned", "failed")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS learn_sessions (
    id SERIAL PRIMARY KEY,
    topic TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'uploaded',
    stage TEXT NOT NULL DEFAULT '',
    error TEXT,
    summary TEXT NOT NULL DEFAULT '',
    knowledge TEXT,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    event_count INTEGER NOT NULL DEFAULT 0,
    device TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001

_COLS = ("id", "topic", "title", "status", "stage", "error", "summary", "knowledge",
         "duration_ms", "event_count", "device", "created_at", "updated_at",
         "worker_pid", "worker_host", "extends_session_id")

INTERRUPTED = "Interrupted — try again"


def _host() -> str:
    import socket

    try:
        return socket.gethostname()[:200]
    except Exception:
        return ""


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False
    return True


def is_orphaned(row: dict) -> bool:
    """A session marked processing whose worker process is gone (aanya was
    restarted mid-processing). A session processed on another host is never
    judged from here."""
    if (row or {}).get("status") != "processing":
        return False
    pid = row.get("worker_pid")
    host = row.get("worker_host")
    if pid is None:
        return True  # stamped before pids were recorded: no live owner can exist
    if host and host != _host():
        return False
    if int(pid) == os.getpid():
        return False
    return not _pid_alive(int(pid))


def mark_interrupted() -> int:
    """Fail every orphaned 'processing' session, across ALL users (a startup
    sweep — there is no caller). Returns how many were marked."""
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, worker_pid, worker_host FROM learn_sessions WHERE status = 'processing'"
            )
            stale = [
                r[0] for r in cur.fetchall()
                if is_orphaned({"status": "processing", "worker_pid": r[1], "worker_host": r[2]})
            ]
            if stale:
                cur.execute(
                    "UPDATE learn_sessions SET status = 'failed', stage = '', error = %s, "
                    "updated_at = now() WHERE id = ANY(%s) AND status = 'processing'",
                    (INTERRUPTED, stale),
                )
        conn.commit()
        return len(stale)
    except Exception as exc:
        print(f"[learn] warning: interrupted-session sweep failed: {exc}", file=sys.stderr)
        try:
            conn.rollback()
        except Exception:
            pass
        return 0
    finally:
        conn.close()


def data_root() -> Path:
    return Path(os.environ.get("AANYA_LEARN_DIR") or (Path.home() / ".aanya" / "learn_sessions"))


def session_dir(session_id: int) -> Path:
    return data_root() / str(int(session_id))


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
    except Exception as exc:
        print(f"[learn] warning: store unavailable: {exc}", file=sys.stderr)
        return None
    global _schema_ready
    if not _schema_ready:
        with _schema_lock:
            if not _schema_ready:
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
                        cur.execute(_SCHEMA)
                        user_scope.add_user_id_column(cur, "learn_sessions")
                        # Which process is processing the session, so a
                        # restart can tell a live job from an orphan.
                        cur.execute("ALTER TABLE learn_sessions ADD COLUMN IF NOT EXISTS worker_pid INTEGER")
                        cur.execute("ALTER TABLE learn_sessions ADD COLUMN IF NOT EXISTS worker_host TEXT")
                        # A re-teach ("extend") uploads a NEW recording as a child row
                        # that is folded into its parent, then deleted; children are
                        # never listed on their own.
                        cur.execute("ALTER TABLE learn_sessions ADD COLUMN IF NOT EXISTS extends_session_id INTEGER")
                    conn.commit()
                    _schema_ready = True
                except Exception as exc:
                    print(f"[learn] warning: schema init failed: {exc}", file=sys.stderr)
                    try:
                        conn.rollback()
                    except Exception:
                        pass
    return conn


def _row(r) -> dict:
    d = dict(zip(_COLS, r))
    for k in ("created_at", "updated_at"):
        if d.get(k) is not None:
            d[k] = d[k].isoformat()
    try:
        d["knowledge"] = json.loads(d["knowledge"]) if d.get("knowledge") else None
    except ValueError:
        d["knowledge"] = None
    return d


def create(topic: str, *, duration_ms: int = 0, event_count: int = 0, device: str = "",
           extends_session_id: int | None = None) -> int | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO learn_sessions (topic, title, duration_ms, event_count, device, "
                "user_id, extends_session_id) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                ((topic or "")[:200], (topic or "")[:200], int(duration_ms or 0), int(event_count or 0),
                 (device or "")[:120], user_scope.stamp_user_id(),
                 int(extends_session_id) if extends_session_id else None),
            )
            new_id = cur.fetchone()[0]
        conn.commit()
        return new_id
    except Exception as exc:
        print(f"[learn] warning: create failed: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def update(session_id: int, **fields) -> bool:
    allowed = {"title", "status", "stage", "error", "summary", "knowledge", "topic"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return False
    if sets.get("status") == "processing":
        # Stamp the worker so a restart can recognise an orphaned job.
        sets["worker_pid"] = os.getpid()
        sets["worker_host"] = _host()
    if "knowledge" in sets and not isinstance(sets["knowledge"], (str, type(None))):
        sets["knowledge"] = json.dumps(sets["knowledge"])
    conn = _connect()
    if conn is None:
        return False
    try:
        clause, params = user_scope.scope_clause()
        cols = ", ".join(f"{k} = %s" for k in sets)
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE learn_sessions SET {cols}, updated_at = now() WHERE id = %s AND {clause}",
                (*sets.values(), int(session_id), *params),
            )
            ok = cur.rowcount > 0
        conn.commit()
        return ok
    except Exception as exc:
        print(f"[learn] warning: update failed: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


def get(session_id: int) -> dict | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        clause, params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(f"SELECT {', '.join(_COLS)} FROM learn_sessions WHERE id = %s AND {clause}",
                        (int(session_id), *params))
            r = cur.fetchone()
        return _row(r) if r else None
    except Exception as exc:
        print(f"[learn] warning: get failed: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def list_sessions(limit: int = 50) -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        clause, params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(f"SELECT {', '.join(_COLS)} FROM learn_sessions WHERE {clause} "
                        "AND extends_session_id IS NULL "
                        "ORDER BY id DESC LIMIT %s", (*params, max(1, min(200, int(limit)))))
            rows = cur.fetchall()
        return [_row(r) for r in rows]
    except Exception as exc:
        print(f"[learn] warning: list failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def delete(session_id: int) -> bool:
    conn = _connect()
    if conn is None:
        return False
    try:
        clause, params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM learn_sessions WHERE id = %s AND {clause}", (int(session_id), *params))
            ok = cur.rowcount > 0
        conn.commit()
    except Exception as exc:
        print(f"[learn] warning: delete failed: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()
    if ok:
        shutil.rmtree(session_dir(session_id), ignore_errors=True)
    return ok
