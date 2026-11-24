"""listen_sessions + listen_segments: one row per conversation aanya listened
to, and one row per uploaded piece of audio.

Self-migrating and best-effort like every other store here: a missing database
makes reads empty and writes no-ops, never an exception. Rows are user-scoped
(user_scope): a person only ever sees and deletes their own conversations.

The audio lives on disk in the person's own folder (``session_dir``): the
uploaded pieces while listening, then one ``recording.webm`` once it ends.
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

LISTENING, PROCESSING, READY, FAILED = "listening", "processing", "ready", "failed"
SOURCES = ("mic", "system")
RECORDING = "recording.webm"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS listen_sessions (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'listening',
    stage TEXT NOT NULL DEFAULT '',
    error TEXT,
    device TEXT NOT NULL DEFAULT '',
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ended_at TIMESTAMPTZ,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL DEFAULT '',
    notes TEXT,
    transcript TEXT NOT NULL DEFAULT '',
    saved TEXT,
    worker_pid INTEGER,
    worker_host TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS listen_segments (
    id SERIAL PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES listen_sessions(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    seq INTEGER NOT NULL,
    start_ms INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    silent BOOLEAN NOT NULL DEFAULT false,
    status TEXT NOT NULL DEFAULT 'pending',
    lines TEXT,
    error TEXT,
    file TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (session_id, source, seq)
);
CREATE TABLE IF NOT EXISTS listen_memories (
    memory_id INTEGER PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES listen_sessions(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS listen_sessions_started ON listen_sessions (started_at);
"""

_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001

_COLS = ("id", "title", "status", "stage", "error", "device", "started_at", "ended_at",
         "duration_ms", "summary", "notes", "transcript", "saved", "worker_pid",
         "worker_host", "created_at", "updated_at")
_SEG_COLS = ("id", "session_id", "source", "seq", "start_ms", "duration_ms", "silent",
             "status", "lines", "error", "file")


def _host() -> str:
    import socket

    try:
        return socket.gethostname()[:200]
    except Exception:
        return ""


def session_dir(session_id: int, user_id=None) -> Path:
    """The person's own folder for one conversation's audio."""
    root = os.environ.get("AANYA_LISTEN_DIR")
    if root:
        return Path(root) / str(int(session_id))
    from .. import credentials

    return credentials.user_data_dir("listen", user_id) / str(int(session_id))


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
    except Exception as exc:
        print(f"[listen] warning: store unavailable: {exc}", file=sys.stderr)
        return None
    global _schema_ready
    if not _schema_ready:
        with _schema_lock:
            if not _schema_ready:
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
                        cur.execute(_SCHEMA)
                        user_scope.add_user_id_column(cur, "listen_sessions")
                        user_scope.add_user_id_column(cur, "listen_segments")
                    conn.commit()
                    _schema_ready = True
                except Exception as exc:
                    print(f"[listen] warning: schema init failed: {exc}", file=sys.stderr)
                    try:
                        conn.rollback()
                    except Exception:
                        pass
    return conn


def _loads(text, default):
    try:
        return json.loads(text) if text else default
    except ValueError:
        return default


def _row(r) -> dict:
    d = dict(zip(_COLS, r))
    for k in ("started_at", "ended_at", "created_at", "updated_at"):
        if d.get(k) is not None:
            d[k] = d[k].isoformat()
    d["notes"] = _loads(d.get("notes"), None)
    d["saved"] = _loads(d.get("saved"), None)
    return d


def _seg(r) -> dict:
    d = dict(zip(_SEG_COLS, r))
    d["lines"] = _loads(d.get("lines"), [])
    return d


def create(title: str = "", device: str = "") -> int | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO listen_sessions (title, device, user_id) VALUES (%s, %s, %s) RETURNING id",
                ((title or "")[:200], (device or "")[:120], user_scope.stamp_user_id()),
            )
            new_id = cur.fetchone()[0]
        conn.commit()
        return new_id
    except Exception as exc:
        print(f"[listen] warning: create failed: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def update(session_id: int, **fields) -> bool:
    allowed = {"title", "status", "stage", "error", "summary", "notes", "transcript",
               "saved", "duration_ms", "ended_at"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return False
    if sets.get("status") == PROCESSING:
        sets["worker_pid"] = os.getpid()
        sets["worker_host"] = _host()
    for k in ("notes", "saved"):
        if k in sets and not isinstance(sets[k], (str, type(None))):
            sets[k] = json.dumps(sets[k])
    ended_now = sets.pop("ended_at", None) == "now"
    conn = _connect()
    if conn is None:
        return False
    try:
        clause, params = user_scope.scope_clause()
        cols = ", ".join(f"{k} = %s" for k in sets)
        if ended_now:
            cols = (cols + ", " if cols else "") + "ended_at = COALESCE(ended_at, now())"
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE listen_sessions SET {cols}, updated_at = now() WHERE id = %s AND {clause}",
                (*sets.values(), int(session_id), *params),
            )
            ok = cur.rowcount > 0
        conn.commit()
        return ok
    except Exception as exc:
        print(f"[listen] warning: update failed: {exc}", file=sys.stderr)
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
            cur.execute(f"SELECT {', '.join(_COLS)} FROM listen_sessions WHERE id = %s AND {clause}",
                        (int(session_id), *params))
            r = cur.fetchone()
        return _row(r) if r else None
    except Exception as exc:
        print(f"[listen] warning: get failed: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def list_sessions(limit: int = 50, status: str | None = None, *, since=None, until=None,
                  query: str | None = None) -> list[dict]:
    """Newest first. ``since`` / ``until`` (datetimes or ISO strings) keep the
    conversations that started in [since, until); ``query`` the ones whose
    title, summary, notes or transcript contain the words."""
    conn = _connect()
    if conn is None:
        return []
    try:
        clause, params = user_scope.scope_clause()
        extra, extra_params = ("AND status = %s", (status,)) if status else ("", ())
        if since:
            extra, extra_params = extra + " AND started_at >= %s", (*extra_params, since)
        if until:
            extra, extra_params = extra + " AND started_at < %s", (*extra_params, until)
        q = (query or "").strip()
        if q:
            like = "%" + q.replace("%", r"\%").replace("_", r"\_") + "%"
            extra += " AND (title ILIKE %s OR summary ILIKE %s OR transcript ILIKE %s OR notes ILIKE %s)"
            extra_params = (*extra_params, like, like, like, like)
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(_COLS)} FROM listen_sessions WHERE {clause} {extra} "
                "ORDER BY id DESC LIMIT %s",
                (*params, *extra_params, max(1, min(200, int(limit)))),
            )
            rows = cur.fetchall()
        return [_row(r) for r in rows]
    except Exception as exc:
        print(f"[listen] warning: list failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def search(query: str, limit: int = 10) -> list[dict]:
    """Conversations whose title, summary or transcript contain the words."""
    q = (query or "").strip()
    if not q:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        clause, params = user_scope.scope_clause()
        like = "%" + q.replace("%", r"\%").replace("_", r"\_") + "%"
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(_COLS)} FROM listen_sessions WHERE {clause} AND "
                "(title ILIKE %s OR summary ILIKE %s OR transcript ILIKE %s OR notes ILIKE %s) "
                "ORDER BY id DESC LIMIT %s",
                (*params, like, like, like, like, max(1, min(50, int(limit)))),
            )
            rows = cur.fetchall()
        return [_row(r) for r in rows]
    except Exception as exc:
        print(f"[listen] warning: search failed: {exc}", file=sys.stderr)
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
            cur.execute(f"DELETE FROM listen_sessions WHERE id = %s AND {clause}", (int(session_id), *params))
            ok = cur.rowcount > 0
        conn.commit()
    except Exception as exc:
        print(f"[listen] warning: delete failed: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()
    if ok:
        shutil.rmtree(session_dir(session_id), ignore_errors=True)
    return ok


def link_memory(memory_id: int, session_id: int) -> None:
    """Remember that a memory came from this conversation."""
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO listen_memories (memory_id, session_id) VALUES (%s, %s) "
                        "ON CONFLICT (memory_id) DO UPDATE SET session_id = EXCLUDED.session_id",
                        (int(memory_id), int(session_id)))
        conn.commit()
    except Exception as exc:
        print(f"[listen] warning: link_memory failed: {exc}", file=sys.stderr)
    finally:
        conn.close()


def sources_for_memories(memory_ids: list[int]) -> dict[int, dict]:
    """{memory_id: {id, title, started_at}} for the caller's memories that
    came from a conversation aanya listened to."""
    ids = [int(i) for i in memory_ids or []]
    if not ids:
        return {}
    conn = _connect()
    if conn is None:
        return {}
    try:
        clause, params = user_scope.scope_clause("s.user_id")
        with conn.cursor() as cur:
            cur.execute(
                "SELECT m.memory_id, s.id, s.title, s.started_at FROM listen_memories m "
                f"JOIN listen_sessions s ON s.id = m.session_id WHERE m.memory_id = ANY(%s) AND {clause}",
                (ids, *params),
            )
            return {int(r[0]): {"id": r[1], "title": r[2], "started_at": r[3].isoformat() if r[3] else None}
                    for r in cur.fetchall()}
    except Exception as exc:
        print(f"[listen] warning: sources_for_memories failed: {exc}", file=sys.stderr)
        return {}
    finally:
        conn.close()


# ── pieces ────────────────────────────────────────────────────────────────

def add_segment(session_id: int, source: str, seq: int, *, start_ms: int, duration_ms: int,
                silent: bool, file: str) -> int | None:
    """Record one uploaded piece. Uploading the same piece again (a retry
    after a dropped connection) returns the existing row."""
    conn = _connect()
    if conn is None:
        return None
    try:
        clause, params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(f"SELECT 1 FROM listen_sessions WHERE id = %s AND {clause}", (int(session_id), *params))
            if cur.fetchone() is None:
                return None
            cur.execute(
                "INSERT INTO listen_segments (session_id, source, seq, start_ms, duration_ms, silent, "
                "status, file, user_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (session_id, source, seq) DO NOTHING RETURNING id",
                (int(session_id), source, int(seq), int(start_ms), int(duration_ms), bool(silent),
                 "skipped" if silent else "pending", file, user_scope.stamp_user_id()),
            )
            r = cur.fetchone()
            if r is None:
                cur.execute("SELECT id FROM listen_segments WHERE session_id = %s AND source = %s AND seq = %s",
                            (int(session_id), source, int(seq)))
                r = cur.fetchone()
                seg_id, fresh = (r[0] if r else None), False
            else:
                seg_id, fresh = r[0], True
            cur.execute("UPDATE listen_sessions SET updated_at = now(), "
                        "duration_ms = GREATEST(duration_ms, %s) WHERE id = %s",
                        (int(start_ms) + int(duration_ms), int(session_id)))
        conn.commit()
        return seg_id if fresh else -int(seg_id or 0)
    except Exception as exc:
        print(f"[listen] warning: add_segment failed: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def finish_segment(segment_id: int, *, status: str, lines: list | None = None, error: str | None = None) -> None:
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE listen_segments SET status = %s, lines = %s, error = %s WHERE id = %s",
                        (status, json.dumps(lines or []), (error or None) and str(error)[:400], int(segment_id)))
        conn.commit()
    except Exception as exc:
        print(f"[listen] warning: finish_segment failed: {exc}", file=sys.stderr)
    finally:
        conn.close()


def clear_segments(session_id: int) -> None:
    """Forget a conversation's pieces (their rows, not any audio)."""
    conn = _connect()
    if conn is None:
        return
    try:
        clause, params = user_scope.scope_clause("s.user_id")
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM listen_segments g USING listen_sessions s "
                f"WHERE s.id = g.session_id AND g.session_id = %s AND {clause}",
                (int(session_id), *params),
            )
        conn.commit()
    except Exception as exc:
        print(f"[listen] warning: clear_segments failed: {exc}", file=sys.stderr)
    finally:
        conn.close()


def retry_failed(session_id: int) -> list[int]:
    """Put a conversation's failed pieces back in line; returns their ids."""
    conn = _connect()
    if conn is None:
        return []
    try:
        clause, params = user_scope.scope_clause("s.user_id")
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE listen_segments g SET status = 'pending', error = NULL FROM listen_sessions s "
                f"WHERE s.id = g.session_id AND g.session_id = %s AND g.status = 'failed' AND {clause} "
                "RETURNING g.id",
                (int(session_id), *params),
            )
            ids = [r[0] for r in cur.fetchall()]
        conn.commit()
        return ids
    except Exception as exc:
        print(f"[listen] warning: retry_failed failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def segments(session_id: int) -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        clause, params = user_scope.scope_clause("s.user_id")
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join('g.' + c for c in _SEG_COLS)} FROM listen_segments g "
                f"JOIN listen_sessions s ON s.id = g.session_id WHERE g.session_id = %s AND {clause} "
                "ORDER BY g.start_ms, g.source",
                (int(session_id), *params),
            )
            rows = cur.fetchall()
        return [_seg(r) for r in rows]
    except Exception as exc:
        print(f"[listen] warning: segments failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def segment(segment_id: int) -> dict | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {', '.join(_SEG_COLS)} FROM listen_segments WHERE id = %s", (int(segment_id),))
            r = cur.fetchone()
        return _seg(r) if r else None
    except Exception:
        return None
    finally:
        conn.close()


def active() -> dict | None:
    """The caller's conversation that is being listened to right now, if any."""
    rows = list_sessions(1, status=LISTENING)
    return rows[0] if rows else None


# ── a restart in the middle ───────────────────────────────────────────────

def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False
    return True


def unfinished(stale_minutes: int = 20) -> list[tuple[int, object]]:
    """(session id, user id) for every conversation, across ALL users, that
    nobody is working on any more: one still marked listening with no audio
    for ``stale_minutes`` (the app quit or lost its connection), or one whose
    notes were being written by a process that is gone. A startup sweep."""
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, user_id, status, worker_pid, worker_host FROM listen_sessions WHERE "
                "(status = 'listening' AND updated_at < now() - make_interval(mins => %s)) "
                "OR status = 'processing'",
                (int(stale_minutes),),
            )
            rows = cur.fetchall()
    except Exception as exc:
        print(f"[listen] warning: unfinished sweep failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()
    out = []
    for sid, uid, status, pid, host in rows:
        if status == PROCESSING:
            if host and host != _host():
                continue
            if pid is not None and (int(pid) == os.getpid() or _pid_alive(pid)):
                continue
        out.append((sid, uid))
    return out
