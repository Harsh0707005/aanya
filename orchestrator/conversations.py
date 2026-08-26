"""Conversation/thread store for the TUI (and any other surface that wants
durable chat threads).

Best-effort like every other DB module: a missing/unreachable database
degrades to empty/None rather than crashing. Schema is self-migrating.
"""

from __future__ import annotations

import contextvars
import datetime as _dt
import os
import re
import sys
import threading
import uuid

try:
    import psycopg
except ImportError:
    psycopg = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'tui',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS exchanges (
    id SERIAL PRIMARY KEY,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    query TEXT NOT NULL,
    response TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE exchanges ADD COLUMN IF NOT EXISTS actions TEXT;
ALTER TABLE exchanges ADD COLUMN IF NOT EXISTS source TEXT;
ALTER TABLE exchanges ADD COLUMN IF NOT EXISTS conversation_id TEXT;
-- JSON blob of the PWA thought/activity trail + background-task outcomes
-- for this turn, so a reload can re-render Cursor-style steps instead of
-- a bare assistant reply. Written by /ask/stream; ignored by TUI/history.
ALTER TABLE exchanges ADD COLUMN IF NOT EXISTS trace TEXT;
CREATE INDEX IF NOT EXISTS exchanges_conversation_id_idx
    ON exchanges (conversation_id);
"""

# The conversation the current run belongs to — so start_task (which has no
# conversation_id parameter of its own) can tag the worker it dispatches with
# the same thread the user is chatting in. Set by core.run, read by start_task.
_current_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "conversation_current_id", default=None
)


def set_current_id(conversation_id: str | None):
    """Bind this thread's run to a conversation. Returns a token for reset()."""
    return _current_id.set(conversation_id or None)


def reset_current_id(token) -> None:
    _current_id.reset(token)


def current_id() -> str | None:
    return _current_id.get()

_PLACEHOLDER_TITLE = "New conversation"


# DDL run at most once per process, not on every connection — a real deadlock
# was traced to exactly this pattern re-running its multi-table DDL on every
# call (see memory/store.py's _ensure_schema for the full incident writeup).
# The advisory-lock key is shared across every self-migrating module in this
# project on purpose: schema DDL is rare and fast, so one system-wide mutex
# for it is simpler than a lock per table set.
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
        conn.commit()
        _schema_ready = True


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = psycopg.connect(dsn, connect_timeout=5)
        _ensure_schema(conn)
        return conn
    except Exception as exc:
        print(f"[conversations] warning: store unavailable: {exc}", file=sys.stderr)
        return None


def create_conversation(title: str, source: str = "tui") -> str | None:
    """Create a conversation row. Returns the new id, or None if the DB is down."""
    conn = _connect()
    if conn is None:
        return None
    cid = uuid.uuid4().hex
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO conversations (id, title, source) VALUES (%s, %s, %s)",
                (cid, title or _PLACEHOLDER_TITLE, source or "tui"),
            )
        conn.commit()
        return cid
    except Exception as exc:
        print(f"[conversations] warning: failed to create conversation: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def set_conversation_title(conversation_id: str, title: str) -> bool:
    """Rename a conversation. Returns True on success."""
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE conversations SET title = %s, updated_at = now() "
                "WHERE id = %s",
                (title, conversation_id),
            )
            updated = cur.rowcount > 0
        conn.commit()
        return updated
    except Exception as exc:
        print(f"[conversations] warning: failed to rename conversation: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


def touch_conversation(conversation_id: str) -> None:
    """Bump updated_at — called when a new exchange lands in the thread."""
    if not conversation_id:
        return
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE conversations SET updated_at = now() WHERE id = %s",
                (conversation_id,),
            )
        conn.commit()
    except Exception as exc:
        print(f"[conversations] warning: failed to touch conversation: {exc}", file=sys.stderr)
    finally:
        conn.close()


def _local_tzinfo():
    return _dt.datetime.now().astimezone().tzinfo


def _as_aware(stamp: _dt.datetime) -> _dt.datetime:
    if stamp.tzinfo is None:
        return stamp.replace(tzinfo=_local_tzinfo())
    return stamp


def _day_bounds(day: _dt.date) -> tuple[_dt.datetime, _dt.datetime]:
    tz = _local_tzinfo()
    start = _dt.datetime.combine(day, _dt.time.min, tzinfo=tz)
    end = start + _dt.timedelta(days=1)
    return start, end


def _voice_day_title(day: _dt.date) -> str:
    return f"Voice · {day.strftime('%a %b')} {day.day}"


def _voice_day_groups(conn) -> list[dict]:
    """Group conversation_id-NULL exchanges by local calendar day."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT created_at FROM exchanges
            WHERE conversation_id IS NULL
            ORDER BY created_at DESC
            """
        )
        stamps = [_as_aware(r[0]) for r in cur.fetchall()]
    if not stamps:
        return []

    tz = _local_tzinfo()
    counts: dict[_dt.date, int] = {}
    for stamp in stamps:
        day = stamp.astimezone(tz).date()
        counts[day] = counts.get(day, 0) + 1

    rows = []
    for day, count in sorted(counts.items(), reverse=True):
        day_start, day_end = _day_bounds(day)
        rows.append(
            {
                "id": f"day:{day.isoformat()}",
                "kind": "day",
                "title": _voice_day_title(day),
                "updated_at": day_end - _dt.timedelta(microseconds=1),
                "message_count": count,
                "day_start": day_start,
                "day_end": day_end,
                "source": "voice",
            }
        )
    return rows


def list_conversations(limit: int | None = None, offset: int = 0) -> list[dict]:
    """Real conversations (newest first), then Voice · day groups (newest first).

    Each row is a dict with at least: id, title, updated_at, message_count, kind
    ('conversation' | 'day'). Day rows also carry day_start / day_end.

    When ``limit`` is given, the real-conversation query is paginated with
    LIMIT/OFFSET (day groups are always appended afterwards, so callers that
    only want real threads should filter by ``kind == 'conversation'`` after
    paginating). Pass ``limit=None`` for the full list (TUI use).
    """
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            sql = """
                SELECT c.id, c.title, c.updated_at, c.source,
                       COUNT(e.id) AS message_count,
                       (SELECT x.query FROM exchanges x
                        WHERE x.conversation_id = c.id
                          AND btrim(x.query, E' \t\n\r') <> ''
                        ORDER BY x.created_at ASC, x.id ASC
                        LIMIT 1) AS first_query
                FROM conversations c
                LEFT JOIN exchanges e ON e.conversation_id = c.id
                GROUP BY c.id, c.title, c.updated_at, c.source
                ORDER BY c.updated_at DESC
            """
            params: list = []
            if limit is not None:
                sql += " LIMIT %s OFFSET %s"
                params.extend([int(limit), int(offset)])
            cur.execute(sql, params)
            real = [
                {
                    "id": r[0],
                    "kind": "conversation",
                    "title": title_from_first_message_text(r[5], fallback=r[1]),
                    "updated_at": r[2],
                    "source": r[3],
                    "message_count": int(r[4]),
                    "day_start": None,
                    "day_end": None,
                }
                for r in cur.fetchall()
            ]
        days = _voice_day_groups(conn)
        return real + days
    except Exception as exc:
        print(f"[conversations] warning: failed to list conversations: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def count_conversations() -> int:
    """Total number of real conversation threads (used for pagination)."""
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM conversations")
            return int(cur.fetchone()[0])
    except Exception as exc:
        print(f"[conversations] warning: failed to count conversations: {exc}", file=sys.stderr)
        return 0
    finally:
        conn.close()


def conversation_exchanges(conversation_id: str) -> list[dict]:
    """All exchanges in a conversation, oldest → newest."""
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, query, response, created_at, source, actions, trace
                FROM exchanges
                WHERE conversation_id = %s
                ORDER BY created_at ASC, id ASC
                """,
                (conversation_id,),
            )
            return [
                {
                    "id": eid,
                    "query": q,
                    "response": r,
                    "created_at": created,
                    "source": source,
                    "actions": actions,
                    "trace": trace,
                }
                for eid, q, r, created, source, actions, trace in cur.fetchall()
            ]
    except Exception as exc:
        print(
            f"[conversations] warning: failed to read conversation exchanges: {exc}",
            file=sys.stderr,
        )
        return []
    finally:
        conn.close()


def day_exchanges(day_start, day_end) -> list[dict]:
    """Unscoped exchanges in [day_start, day_end), oldest → newest."""
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, query, response, created_at, source, actions, trace
                FROM exchanges
                WHERE conversation_id IS NULL
                  AND created_at >= %s
                  AND created_at < %s
                ORDER BY created_at ASC, id ASC
                """,
                (day_start, day_end),
            )
            return [
                {
                    "id": eid,
                    "query": q,
                    "response": r,
                    "created_at": created,
                    "source": source,
                    "actions": actions,
                    "trace": trace,
                }
                for eid, q, r, created, source, actions, trace in cur.fetchall()
            ]
    except Exception as exc:
        print(f"[conversations] warning: failed to read day exchanges: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def upgrade_day_to_conversation(
    day_start,
    day_end,
    title: str,
    source: str = "tui",
) -> str | None:
    """Promote a Voice · day group into a real conversation.

    Creates a conversations row and points every NULL-conversation_id exchange
    in [day_start, day_end) at it. Returns the new conversation id, or None.
    """
    conn = _connect()
    if conn is None:
        return None
    cid = uuid.uuid4().hex
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO conversations (id, title, source) VALUES (%s, %s, %s)",
                (cid, title or _PLACEHOLDER_TITLE, source or "tui"),
            )
            cur.execute(
                """
                UPDATE exchanges
                SET conversation_id = %s
                WHERE conversation_id IS NULL
                  AND created_at >= %s
                  AND created_at < %s
                """,
                (cid, day_start, day_end),
            )
            cur.execute(
                "UPDATE conversations SET updated_at = now() WHERE id = %s",
                (cid,),
            )
        conn.commit()
        return cid
    except Exception as exc:
        print(
            f"[conversations] warning: failed to upgrade day to conversation: {exc}",
            file=sys.stderr,
        )
        return None
    finally:
        conn.close()


_MEDIA_TITLE = "📎 Attachment"
_ATTACHED_FILES_PLACEHOLDER = "(attached files)"

# Same shape as attachments._ATTACHED_FILE_BLOCK_RE — kept local so a failed
# import of attachments never breaks conversation listing.
_ATTACHED_FILE_BLOCK_RE = re.compile(
    r"^\[Attached File: [^\]]+\]\n(`{3,})\n.*?\n\1(?:\n+|$)",
    re.DOTALL,
)


def title_from_query(query: str, limit: int = 40) -> str:
    """Compact title derived from the user's first message."""
    text = " ".join((query or "").strip().split())
    if not text:
        return _PLACEHOLDER_TITLE
    if len(text) <= limit:
        return text
    # Prefer a word boundary at/before the limit; hard-cut only when there
    # is no space in the window (keeps len(result) <= limit).
    window = text[:limit]
    space = window.rfind(" ")
    if space > 0:
        cut = window[:space]
    else:
        cut = text[: limit - 1]
    return cut.rstrip() + "…"


def _strip_attached_file_blocks(query: str) -> str:
    """Strip leading ``[Attached File: …]`` fenced blocks from a stored query."""
    try:
        from orchestrator.attachments import display_query

        return display_query(query)
    except Exception:
        text = query or ""
        while True:
            match = _ATTACHED_FILE_BLOCK_RE.match(text)
            if not match:
                break
            text = text[match.end() :]
        return text.strip()


def title_from_first_message_text(
    text: str | None,
    fallback: str = _PLACEHOLDER_TITLE,
) -> str:
    """Title for a conversation list row, derived from the first message text.

    Empty/whitespace → ``fallback``. Media-only (attachment blocks and/or the
    PWA's ``(attached files)`` placeholder) → ``_MEDIA_TITLE``. Otherwise the
    first ~40 characters of the user-visible text, word-bounded.
    """
    raw = text or ""
    collapsed = " ".join(raw.strip().split())
    if not collapsed:
        return fallback or _PLACEHOLDER_TITLE
    if collapsed == _ATTACHED_FILES_PLACEHOLDER:
        return _MEDIA_TITLE
    remaining = _strip_attached_file_blocks(raw)
    remaining_collapsed = " ".join(remaining.strip().split())
    if not remaining_collapsed or remaining_collapsed == _ATTACHED_FILES_PLACEHOLDER:
        return _MEDIA_TITLE
    return title_from_query(remaining)
