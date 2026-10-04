"""Durable record of a user turn that was SENT but not yet ANSWERED.

Why: an exchange row is written only when the answer is complete
(``core.run`` → ``log_exchange``). If the process is closed mid-turn — the
desktop app quits, `aanya-desktop` tears the backend down — the question the
user typed is gone: the conversation exists in the list but has no saved
turn, and the client shows a blank "new chat" screen for it. This table
captures the question the moment the run starts and drops it the moment the
run ends, so a crash leaves a row behind that the messages endpoint can
surface as an *interrupted* turn (with the original text, so it can be
resent).

Ownership is by pid: a row whose pid is dead is interrupted; a row from THIS
pid is live only while the in-flight registry still counts that conversation
(so a leaked row from our own earlier life is not mistaken for live work).
Best-effort, self-migrating, same DB contract as the other stores.
"""

from __future__ import annotations

import os
import sys
import threading
from . import db, user_scope

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_turns (
    id SERIAL PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    query TEXT NOT NULL,
    pid INTEGER NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS pending_turns_conversation ON pending_turns (conversation_id);
"""
_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001  # shared with every self-migrating module (see conversations.py)


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    global _schema_ready
    try:
        conn = db.connect(dsn, connect_timeout=5)
        if not _schema_ready:
            with _schema_lock:
                if not _schema_ready:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
                        cur.execute(_SCHEMA)
                        user_scope.add_user_id_column(cur, "pending_turns")
                    conn.commit()
                    _schema_ready = True
        return conn
    except Exception as exc:
        print(f"[pending_turns] warning: store unavailable: {exc}", file=sys.stderr)
        return None


def _alive(pid: int, conversation_id: str) -> bool:
    if pid == os.getpid():
        from . import inflight

        return inflight.is_processing(conversation_id)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return True


def begin(conversation_id, query: str) -> int | None:
    """Record that ``query`` is being answered in ``conversation_id``. Returns the row id."""
    if not conversation_id or not (query or "").strip():
        return None
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO pending_turns (conversation_id, query, pid, user_id) VALUES (%s, %s, %s, %s) RETURNING id",
                (str(conversation_id), query, os.getpid(), user_scope.stamp_user_id()),
            )
            row = cur.fetchone()
        conn.commit()
        return int(row[0]) if row else None
    except Exception as exc:
        print(f"[pending_turns] warning: begin failed: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def end(pending_id: int | None) -> None:
    """The run finished (answered, failed or cancelled) — the exchange row now carries the turn."""
    if not pending_id:
        return
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM pending_turns WHERE id = %s", (pending_id,))
        conn.commit()
    except Exception as exc:
        print(f"[pending_turns] warning: end failed: {exc}", file=sys.stderr)
    finally:
        conn.close()


def interrupted(conversation_id) -> list[dict]:
    """Turns for this conversation whose owning process is gone — sent, never answered."""
    if not conversation_id:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            # A conversation id is not a secret between users; the unanswered
            # QUESTION text in this table must only come back to its asker.
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                f"SELECT id, query, pid, started_at FROM pending_turns WHERE conversation_id = %s AND {scope_sql} ORDER BY id",
                (str(conversation_id), *scope_params),
            )
            rows = cur.fetchall()
        return [
            {"id": r[0], "query": r[1], "pid": r[2], "started_at": r[3]}
            for r in rows
            if not _alive(int(r[2]), str(conversation_id))
        ]
    except Exception as exc:
        print(f"[pending_turns] warning: read failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def clear_stale(conversation_id) -> int:
    """Drop interrupted rows for a conversation (called when a new turn starts there:
    the user has moved on — typically by resending). Returns how many were removed."""
    stale = interrupted(conversation_id)
    if not stale:
        return 0
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM pending_turns WHERE id = ANY(%s)", ([s["id"] for s in stale],))
        conn.commit()
        return len(stale)
    except Exception as exc:
        print(f"[pending_turns] warning: clear failed: {exc}", file=sys.stderr)
        return 0
    finally:
        conn.close()
