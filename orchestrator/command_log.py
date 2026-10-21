"""Command log — every tool call the server executes, tagged with WHERE it ran.

Two scopes, one table:

  - ``device`` — a call that ran (or was meant to run) on the USER'S OWN
    Mac. A normal user sees only their own device rows.
  - ``server`` — everything that ran on the aanya-server box itself, plus
    server lifecycle lines (start-up, deploy). Admin-only; enforced in
    ``logs.py``, never here (this module only stores and filters).

The single writer is ``tools/registry.py::execute`` — the one choke point every
tool call funnels through — so the scope is decided from the real route, not
guessed later. Everything here is best-effort and must NEVER raise into the
agent loop: logging is an observer, not a participant.

Delivery:
  - DB insert goes through a bounded queue + ONE lazily-started daemon writer
    thread, so a slow/down Postgres can never block a tool call (a full queue
    drops the row).
  - A process-local ring buffer + subscriber queues give live fan-out and a
    no-DB fallback for ``tail``.

Row ids are ``microseconds since epoch``, made strictly monotonic in-process
(not a DB sequence) so a live row and its later-backfilled twin carry the SAME
id — that is what lets a client resume with ``after_id`` across live + DB rows.
"""

from __future__ import annotations

import collections
import contextlib
import os
import queue
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from collections.abc import Iterator

from . import db
from . import user_scope

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

SCOPE_DEVICE = "device"
SCOPE_SERVER = "server"
_SCOPES = (SCOPE_DEVICE, SCOPE_SERVER)

_ARGS_MAX = 300
_RING_MAX = 2000
_WRITE_QUEUE_MAX = 5000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS command_log (
    id BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    user_id UUID,
    scope TEXT NOT NULL,
    tool TEXT,
    args_preview TEXT,
    status TEXT NOT NULL DEFAULT 'ok',
    duration_ms INTEGER,
    device_id TEXT,
    device_name TEXT,
    source TEXT,
    conversation_id TEXT,
    message TEXT
);
CREATE INDEX IF NOT EXISTS command_log_created_idx ON command_log (created_at DESC);
CREATE INDEX IF NOT EXISTS command_log_scope_user_idx ON command_log (scope, user_id, created_at DESC);
ALTER TABLE command_log ADD COLUMN IF NOT EXISTS summary TEXT;
"""

# Same once-per-process DDL + shared advisory lock as logging_store.py (see
# memory/store.py's _ensure_schema for the deadlock this pattern prevents).
_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001

_COLUMNS = (
    "id", "created_at", "user_id", "scope", "tool", "args_preview", "status",
    "duration_ms", "device_id", "device_name", "source", "conversation_id", "message",
    "summary",
)

_ring: collections.deque = collections.deque(maxlen=_RING_MAX)
_state_lock = threading.Lock()  # guards _ring, _subscribers, _last_id
_subscribers: list[dict] = []
_last_id = 0

_write_q: queue.Queue = queue.Queue(maxsize=_WRITE_QUEUE_MAX)
_writer_started = False
_writer_lock = threading.Lock()
_db_ok = True  # last write outcome — so a persistent outage warns once, not per row


def _db_available() -> bool:
    return bool(psycopg is not None and os.environ.get("DATABASE_URL"))


def _connect():
    conn = db.connect(os.environ["DATABASE_URL"], connect_timeout=5)
    _ensure_schema(conn)
    return conn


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
            user_scope.add_user_id_column(cur, "command_log")
        conn.commit()
        _schema_ready = True


def _next_id() -> int:
    global _last_id
    with _state_lock:
        _last_id = max(_last_id + 1, time.time_ns() // 1000)
        return _last_id


def _uid_str(user_id) -> str | None:
    if user_id is None:
        return None
    return str(user_id)


def _owner_str() -> str:
    return str(user_scope.OWNER_USER_ID)


def _matches(row: dict, scope: str, user_id: str | None, all_users: bool) -> bool:
    """Mirror of user_scope.scope_clause() for in-memory rows: the owner's
    scope includes NULL-user rows; anyone else sees exactly their own."""
    if row.get("scope") != scope:
        return False
    if all_users and user_id is None:
        return True
    row_uid = row.get("user_id")
    if user_id is None:
        user_id = _owner_str()
    if user_id == _owner_str():
        return row_uid is None or row_uid == user_id
    return row_uid == user_id


def record(
    *,
    scope: str,
    tool: str | None = None,
    status: str = "ok",
    args_preview: str = "",
    duration_ms: int | None = None,
    device_id: str | None = None,
    device_name: str | None = None,
    user_id=None,
    source: str | None = None,
    conversation_id: str | None = None,
    message: str | None = None,
    summary: str | None = None,
) -> None:
    """Log one command. Never raises. ``summary`` is the plain-words line the
    person's activity view shows (orchestrator/plain_log.py)."""
    try:
        if scope not in _SCOPES:
            return
        if user_id is None:
            user_id = user_scope.effective_user_id()
        preview = ""
        if args_preview:
            from .memory.redact import redact

            preview = redact(args_preview)[:_ARGS_MAX]
        row = {
            "id": _next_id(),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "scope": scope,
            "tool": tool,
            "status": status,
            "duration_ms": int(duration_ms) if duration_ms is not None else None,
            "device_id": device_id,
            "device_name": device_name,
            "user_id": _uid_str(user_id),
            "source": source,
            "conversation_id": conversation_id,
            "args_preview": preview,
            "message": message,
            "summary": (summary or "")[:300] or None,
        }
        _publish(row)
        _enqueue_write(row)
    except Exception:
        pass


def info(message: str, *, scope: str = SCOPE_SERVER, user_id=None, source: str | None = None) -> None:
    """A free-text line (server lifecycle etc.) — tool is NULL, status 'info'."""
    record(scope=scope, tool=None, status="info", message=message, user_id=user_id, source=source)


def _publish(row: dict) -> None:
    with _state_lock:
        _ring.append(row)
        targets = list(_subscribers)
    for sub in targets:
        try:
            if _matches(row, sub["scope"], sub["user_id"], sub["all_users"]):
                sub["q"].put_nowait(row)
        except Exception:
            pass


# ---------------------------------------------------------------- DB writer


def _enqueue_write(row: dict) -> None:
    if not _db_available():
        return
    _start_writer()
    try:
        _write_q.put_nowait(row)
    except queue.Full:
        pass  # never block the agent loop


def _start_writer() -> None:
    global _writer_started
    if _writer_started:
        return
    with _writer_lock:
        if _writer_started:
            return
        threading.Thread(target=_writer_loop, name="command-log-writer", daemon=True).start()
        _writer_started = True


def _writer_loop() -> None:
    while True:
        row = _write_q.get()
        batch = [row]
        try:
            while len(batch) < 200:
                batch.append(_write_q.get_nowait())
        except queue.Empty:
            pass
        _write_batch(batch)


def _write_batch(batch: list[dict]) -> None:
    global _db_ok
    if not _db_available():
        return
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                for r in batch:
                    cur.execute(
                        "INSERT INTO command_log (id, created_at, user_id, scope, tool, "
                        "args_preview, status, duration_ms, device_id, device_name, source, "
                        "conversation_id, message, summary) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                        "ON CONFLICT (id) DO NOTHING",
                        (
                            r["id"], r["created_at"], r["user_id"], r["scope"], r["tool"],
                            r["args_preview"], r["status"], r["duration_ms"], r["device_id"],
                            r["device_name"], r["source"], r["conversation_id"], r["message"],
                            r.get("summary"),
                        ),
                    )
            conn.commit()
        if not _db_ok:
            print("[command_log] store is reachable again.", file=sys.stderr)
        _db_ok = True
    except Exception as exc:
        if _db_ok:
            first = (str(exc).splitlines() or [""])[0]
            print(f"[command_log] warning: could not persist rows: {first}", file=sys.stderr)
        _db_ok = False


# ------------------------------------------------------------------- reading


def _row_from_db(rec: tuple) -> dict:
    d = dict(zip(_COLUMNS, rec))
    created = d["created_at"]
    d["created_at"] = created.isoformat() if hasattr(created, "isoformat") else str(created)
    d["user_id"] = _uid_str(d["user_id"])
    return d


def _db_rows(scope: str, user_id: str | None, all_users: bool, limit: int, after_id: int | None) -> list[dict]:
    where = ["scope = %s"]
    params: list = [scope]
    ctx = contextlib.nullcontext()
    if not (all_users and user_id is None):
        # scope_clause() reads the effective user, so bind the requested one.
        ctx = user_scope.acting_as(uuid.UUID(user_id) if user_id else None)
    with ctx:
        if not (all_users and user_id is None):
            clause, cparams = user_scope.scope_clause()
            where.append(clause)
            params.extend(cparams)
    if after_id is not None:
        where.append("id > %s")
        params.append(after_id)
        order = "ASC"
    else:
        order = "DESC"
    params.append(limit)
    sql = (
        f"SELECT {', '.join(_COLUMNS)} FROM command_log WHERE {' AND '.join(where)} "
        f"ORDER BY id {order} LIMIT %s"
    )
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = [_row_from_db(r) for r in cur.fetchall()]
    if order == "DESC":
        rows.reverse()
    return rows


def tail(
    scope: str,
    *,
    user_id=None,
    all_users: bool = False,
    limit: int = 200,
    after_id: int | None = None,
) -> list[dict]:
    """Rows for ``scope``, NEWEST-LAST (id ASC) so a UI can append.

    ``all_users=True`` with no ``user_id`` means every user's rows (admin only —
    the CALLER enforces that). Otherwise the query is scoped to ``user_id`` (or
    the effective user) with owner/other-user semantics. Reads Postgres when
    available and merges in this process's ring buffer (rows the async writer
    hasn't flushed yet, or all rows when the DB is down)."""
    limit = max(1, min(int(limit or 200), 1000))
    uid = _uid_str(user_id)
    if uid is None and not all_users:
        uid = str(user_scope.effective_user_id())
    merged: dict[int, dict] = {}
    if _db_available():
        try:
            for r in _db_rows(scope, uid, all_users, limit, after_id):
                merged[r["id"]] = r
        except Exception:
            pass
    with _state_lock:
        snapshot = list(_ring)
    for r in snapshot:
        if after_id is not None and r["id"] <= after_id:
            continue
        if _matches(r, scope, uid, all_users):
            merged.setdefault(r["id"], r)
    rows = sorted(merged.values(), key=lambda r: r["id"])
    if after_id is None:
        return rows[-limit:]
    return rows[:limit]


@contextlib.contextmanager
def subscribe(scope: str, *, user_id=None, all_users: bool = False) -> Iterator[queue.Queue]:
    """Live feed of new rows for ``scope``. A non-admin subscriber (user_id
    given, all_users False) only ever receives ITS OWN rows — the filter runs
    at publish time, so another user's row is never even queued for it."""
    q: queue.Queue = queue.Queue()
    uid = _uid_str(user_id)
    if uid is None and not all_users:
        uid = str(user_scope.effective_user_id())
    sub = {"q": q, "scope": scope, "user_id": uid, "all_users": bool(all_users)}
    with _state_lock:
        _subscribers.append(sub)
    try:
        yield q
    finally:
        with _state_lock:
            try:
                _subscribers.remove(sub)
            except ValueError:
                pass
