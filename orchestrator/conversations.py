"""Conversation/thread store for the desktop app (and any other surface that wants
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

from . import db
import json

from . import user_scope

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'app',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- 'seed' = creation-time placeholder (safe to overwrite with an AI title);
-- 'ai' = AI-generated summary (do not regenerate);
-- 'user' = deliberate manual rename (never overwrite).
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS title_source TEXT NOT NULL DEFAULT 'seed';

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
-- JSON blob of the chat thought/activity trail + background-task outcomes
-- for this turn, so a reload can re-render Cursor-style steps instead of
-- a bare assistant reply. Written by /ask/stream; ignored by history replay.
ALTER TABLE exchanges ADD COLUMN IF NOT EXISTS trace TEXT;
-- Edited messages keep the old version: each chat turn points at the turn it
-- followed (0 = first message; NULL = written before branching existed, then
-- it follows the previous such turn). `active_leaf` is the last turn of the
-- version currently shown (NULL = the newest turn).
ALTER TABLE exchanges ADD COLUMN IF NOT EXISTS parent_id BIGINT;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS active_leaf BIGINT;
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
_MEDIA_TITLE = "📎 Attachment"
_ATTACHED_FILES_PLACEHOLDER = "(attached files)"

# In-flight AI title generation — one daemon thread per conversation at a time.
_title_inflight: set[str] = set()
_title_inflight_lock = threading.Lock()

_TITLE_SYSTEM_PROMPT = """\
You write short conversation-list titles for a personal assistant. Given the \
start of a chat, reply with a concise 2-6 word topic title that captures what \
the conversation is about. Plain text only — no quotes, no preamble, no \
trailing period, no emoji unless the topic itself is about emoji.
"""

# Same shape as attachments._ATTACHED_FILE_BLOCK_RE — kept local so a failed
# import of attachments never breaks conversation listing.
_ATTACHED_FILE_BLOCK_RE = re.compile(
    r"^\[Attached File: [^\]]+\]\n(`{3,})\n.*?\n\1(?:\n+|$)",
    re.DOTALL,
)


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
            # Per-user scoping foundation — see user_scope.py. Purely
            # additive; every pre-existing row stays NULL (never migrated).
            user_scope.add_user_id_column(cur, "conversations")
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
        print(f"[conversations] warning: store unavailable: {exc}", file=sys.stderr)
        return None


def create_conversation(title: str, source: str = "app") -> str | None:
    """Create a conversation row. Returns the new id, or None if the DB is down."""
    conn = _connect()
    if conn is None:
        return None
    cid = uuid.uuid4().hex
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO conversations (id, title, source, title_source, user_id) "
                "VALUES (%s, %s, %s, 'seed', %s)",
                (cid, title or _PLACEHOLDER_TITLE, source or "app", user_scope.stamp_user_id()),
            )
        conn.commit()
        return cid
    except Exception as exc:
        print(f"[conversations] warning: failed to create conversation: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def set_conversation_title(
    conversation_id: str,
    title: str,
    source: str = "user",
) -> bool:
    """Rename a conversation. Returns True on success.

    ``source`` is stored as ``title_source``: ``'user'`` (default, manual
    rename — AI must not clobber), ``'seed'`` (creation-time placeholder —
    AI may overwrite), or ``'ai'`` (generated summary — do not regenerate).
    """
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                "UPDATE conversations SET title = %s, title_source = %s, "
                f"updated_at = now() WHERE id = %s AND {scope_sql}",
                (title, source or "user", conversation_id, *scope_params),
            )
            updated = cur.rowcount > 0
        conn.commit()
        return updated
    except Exception as exc:
        print(f"[conversations] warning: failed to rename conversation: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


def get_conversation(conversation_id: str) -> dict | None:
    """Return one conversation row, or None when not found / DB unavailable."""
    if not conversation_id:
        return None
    conn = _connect()
    if conn is None:
        return None
    try:
        scope_sql, scope_params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, title, title_source, source, created_at, updated_at "
                f"FROM conversations WHERE id = %s AND {scope_sql}",
                (conversation_id, *scope_params),
            )
            row = cur.fetchone()
            if not row:
                return None
            return {
                "id": row[0],
                "title": row[1],
                "title_source": row[2],
                "source": row[3],
                "created_at": row[4],
                "updated_at": row[5],
            }
    except Exception as exc:
        print(f"[conversations] warning: failed to read conversation: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def exists_unscoped(conversation_id: str) -> bool:
    """Whether a conversation with this id exists for ANYONE. Used only to
    tell "someone else's thread" apart from "no such thread" at the HTTP
    edge; never returns or exposes anything about the row."""
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM conversations WHERE id = %s", (conversation_id,))
            return cur.fetchone() is not None
    except Exception:
        return False
    finally:
        conn.close()


def delete_conversation(conversation_id: str) -> tuple[bool, int] | None:
    """Delete the thread row and DETACH its exchanges (conversation_id = NULL).

    Preserves the raw exchange log. One transaction.
    Returns None when the store is unavailable, (False, 0) when no such
    conversation, (True, n_detached) on success.
    """
    if not conversation_id:
        return (False, 0)
    conn = _connect()
    if conn is None:
        return None
    try:
        scope_sql, scope_params = user_scope.scope_clause()
        with conn.cursor() as cur:
            # Ownership check FIRST — otherwise the UPDATE below would
            # already have detached another user's exchanges before finding
            # out this caller doesn't own the conversation at all.
            cur.execute(
                f"SELECT 1 FROM conversations WHERE id = %s AND {scope_sql}",
                (conversation_id, *scope_params),
            )
            if cur.fetchone() is None:
                return (False, 0)
            cur.execute(
                "UPDATE exchanges SET conversation_id = NULL WHERE conversation_id = %s",
                (conversation_id,),
            )
            n_detached = cur.rowcount
            cur.execute(
                "DELETE FROM conversations WHERE id = %s",
                (conversation_id,),
            )
            deleted = cur.rowcount > 0
        conn.commit()
        if not deleted:
            return (False, 0)
        return (True, int(n_detached))
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"[conversations] warning: failed to delete conversation: {exc}", file=sys.stderr)
        return None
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
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                f"UPDATE conversations SET updated_at = now() WHERE id = %s AND {scope_sql}",
                (conversation_id, *scope_params),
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
    scope_sql, scope_params = user_scope.scope_clause()
    with conn.cursor() as cur:
        # Scoped: these are the UNTHREADED (voice/CLI) exchanges, and with no
        # user filter every user's showed up as one shared "Voice · day" group.
        cur.execute(
            f"""
            SELECT created_at FROM exchanges
            WHERE conversation_id IS NULL AND {scope_sql}
            ORDER BY created_at DESC
            """,
            scope_params,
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
    paginating). Pass ``limit=None`` for the full list.
    """
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause("c.user_id")
            sql = f"""
                SELECT c.id, c.title, c.updated_at, c.source,
                       COUNT(e.id) AS message_count
                FROM conversations c
                LEFT JOIN exchanges e ON e.conversation_id = c.id
                WHERE {scope_sql}
                GROUP BY c.id, c.title, c.updated_at, c.source
                ORDER BY c.updated_at DESC
            """
            params: list = list(scope_params)
            if limit is not None:
                sql += " LIMIT %s OFFSET %s"
                params.extend([int(limit), int(offset)])
            cur.execute(sql, params)
            real = [
                {
                    "id": r[0],
                    "kind": "conversation",
                    "title": r[1],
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
        scope_sql, scope_params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) FROM conversations WHERE {scope_sql}", scope_params)
            return int(cur.fetchone()[0])
    except Exception as exc:
        print(f"[conversations] warning: failed to count conversations: {exc}", file=sys.stderr)
        return 0
    finally:
        conn.close()


def _is_worker_row(source) -> bool:
    return (source or "").startswith(("task:", "schedule:", "watcher:", "initiative:", "ephemeral"))


def _version_tree(rows: list[dict], leaf) -> dict:
    """Work out which turns make up the version being shown.

    ``rows`` are the conversation's exchanges oldest→newest. Returns the path
    ids (first→last), each turn's alternatives (turns that follow the same
    parent: the versions of one edited message) and every turn's parent."""
    turns = [r for r in rows if not _is_worker_row(r.get("source"))]
    parent: dict[int, int] = {}
    prev_legacy = 0
    for r in turns:
        pid = r.get("parent_id")
        if pid is None:
            pid = prev_legacy
            prev_legacy = r["id"]
        parent[r["id"]] = int(pid)
    by_id = {r["id"]: r for r in turns}
    if leaf is None or int(leaf) not in by_id and int(leaf) != 0:
        leaf = turns[-1]["id"] if turns else 0
    path: list[int] = []
    cur = int(leaf)
    seen: set[int] = set()
    while cur and cur in by_id and cur not in seen:
        seen.add(cur)
        path.append(cur)
        cur = parent.get(cur, 0)
    path.reverse()
    siblings: dict[int, list[int]] = {}
    for r in turns:
        siblings.setdefault(parent[r["id"]], []).append(r["id"])
    return {"path": path, "parent": parent, "siblings": siblings, "turns": by_id}


def conversation_exchanges(conversation_id: str, all_rows: bool = False) -> list[dict]:
    """The exchanges of the version of the conversation being shown, oldest →
    newest. An edited message's older version (and everything after it) is not
    part of it; ``all_rows`` returns every exchange regardless."""
    rows = _conversation_rows(conversation_id)
    if all_rows or not rows:
        return rows
    leaf = _active_leaf(conversation_id)
    tree = _version_tree(rows, leaf)
    in_path = set(tree["path"])
    # Helpers belong to the turn that started them: drop those whose turn is
    # on a version that isn't shown.
    hidden: set[tuple[str, str]] = set()
    for tid, r in tree["turns"].items():
        if tid in in_path:
            continue
        try:
            for t in (json.loads(r.get("trace") or "{}").get("tasks") or []):
                hidden.add((str(t.get("id") or t.get("task_id")), t.get("title") or ""))
        except Exception:
            pass
    out: list[dict] = []
    for r in rows:
        if _is_worker_row(r.get("source")):
            src = r.get("source") or ""
            parts = src.split(":", 2)
            if src.startswith("task:") and len(parts) >= 2 and (parts[1], parts[2] if len(parts) > 2 else "") in hidden:
                continue
            out.append(r)
        elif r["id"] in in_path:
            sibs = tree["siblings"].get(tree["parent"][r["id"]], [r["id"]])
            r = {**r, "version_ids": sibs, "version_index": sibs.index(r["id"]) + 1 if r["id"] in sibs else 1}
            out.append(r)
    return out


def _active_leaf(conversation_id: str):
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT active_leaf FROM conversations WHERE id = %s", (conversation_id,))
            row = cur.fetchone()
            return row[0] if row else None
    except Exception:
        return None
    finally:
        conn.close()


def _set_active_leaf(conversation_id: str, leaf) -> bool:
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE conversations SET active_leaf = %s WHERE id = %s", (leaf, conversation_id))
        conn.commit()
        return True
    except Exception:
        return False
    finally:
        conn.close()


def rewind_for_edit(conversation_id: str, exchange_id: int) -> bool:
    """Editing a message starts a new version from the turn before it: the next
    turn written follows that turn, so nothing after the old message is seen
    (by the model or the chat). Returns False for an id that isn't a turn of
    this conversation."""
    rows = _conversation_rows(conversation_id)
    tree = _version_tree(rows, _active_leaf(conversation_id))
    if exchange_id not in tree["turns"]:
        return False
    return _set_active_leaf(conversation_id, tree["parent"][exchange_id])


def switch_version(conversation_id: str, exchange_id: int) -> bool:
    """Show another version of an edited message: the turn itself and, below
    it, the most recently written chain."""
    rows = _conversation_rows(conversation_id)
    tree = _version_tree(rows, _active_leaf(conversation_id))
    if exchange_id not in tree["turns"]:
        return False
    children: dict[int, list[int]] = {}
    for tid, pid in tree["parent"].items():
        children.setdefault(pid, []).append(tid)
    leaf = exchange_id
    while children.get(leaf):
        leaf = max(children[leaf])
    return _set_active_leaf(conversation_id, leaf)


def _conversation_rows(conversation_id: str) -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT id, query, response, created_at, source, actions, trace, parent_id
                FROM exchanges
                WHERE conversation_id = %s AND {scope_sql}
                ORDER BY created_at ASC, id ASC
                """,
                (conversation_id, *scope_params),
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
                    "parent_id": parent_id,
                }
                for eid, q, r, created, source, actions, trace, parent_id in cur.fetchall()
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
        scope_sql, scope_params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT id, query, response, created_at, source, actions, trace
                FROM exchanges
                WHERE conversation_id IS NULL
                  AND created_at >= %s
                  AND created_at < %s
                  AND {scope_sql}
                ORDER BY created_at ASC, id ASC
                """,
                (day_start, day_end, *scope_params),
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
    source: str = "app",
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
                "INSERT INTO conversations (id, title, source, title_source, user_id) "
                "VALUES (%s, %s, %s, 'seed', %s)",
                (cid, title or _PLACEHOLDER_TITLE, source or "app", user_scope.stamp_user_id()),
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


def title_from_query(query: str, limit: int = 40) -> str:
    """Compact creation-time seed title derived from the user's first message."""
    # A message may open with quoted parts of an earlier reply ("> ..."); the
    # title comes from what the person wrote, not from what they quoted.
    own = [ln for ln in (query or "").splitlines() if not ln.lstrip().startswith(">")]
    text = " ".join(" ".join(own).split()) or " ".join((query or "").replace(">", " ").split())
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


def _media_only_query(query: str) -> bool:
    """True when the query is empty/whitespace after stripping attachment blocks,
    or is exactly the ``(attached files)`` placeholder."""
    remaining = _strip_attached_file_blocks(query or "")
    collapsed = " ".join(remaining.strip().split())
    return not collapsed or collapsed == _ATTACHED_FILES_PLACEHOLDER


def _normalize_title(raw: str | None, limit: int = 60) -> str:
    """Clean an LLM (or other) title into a short list label.

    Collapses whitespace, strips wrapping quotes, drops a single trailing
    period, and truncates at a word boundary with ``…`` when over ``limit``.
    Returns ``""`` if nothing usable remains.
    """
    text = " ".join((raw or "").strip().split())
    if not text:
        return ""
    if (text[0] == text[-1]) and text[0] in "'\"":
        text = text[1:-1].strip()
    if text.endswith(".") and not text.endswith("..."):
        text = text[:-1].rstrip()
    if not text:
        return ""
    if len(text) <= limit:
        return text
    window = text[:limit]
    space = window.rfind(" ")
    if space > 0:
        cut = window[:space]
    else:
        cut = text[: limit - 1]
    return cut.rstrip() + "…"


def _read_title_source(conversation_id: str) -> str | None:
    """Return the row's ``title_source``, or None if missing/unreachable."""
    if not conversation_id:
        return None
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                f"SELECT title_source FROM conversations WHERE id = %s AND {scope_sql}",
                (conversation_id, *scope_params),
            )
            row = cur.fetchone()
            return row[0] if row else None
    except Exception:
        return None
    finally:
        conn.close()


def maybe_generate_title(conversation_id: str) -> None:
    """Cheap synchronous trigger: spawn a daemon worker to AI-title a seed thread.

    No-ops when the id is missing, the title is already ``ai``/``user``, or a
    generation is already in flight for this conversation. All DB failures are
    silent (best-effort).
    """
    if not conversation_id:
        return
    try:
        source = _read_title_source(conversation_id)
        if source in ("ai", "user"):
            return
        with _title_inflight_lock:
            if conversation_id in _title_inflight:
                return
            _title_inflight.add(conversation_id)
        try:
            # copy_context: a new thread starts with no bound user, so its
            # scoped reads/writes would run as the owner — another user's
            # conversation would be invisible and never get a title.
            threading.Thread(
                target=contextvars.copy_context().run,
                args=(_generate_title_worker, conversation_id),
                daemon=True,
            ).start()
        except Exception:
            with _title_inflight_lock:
                _title_inflight.discard(conversation_id)
    except Exception:
        return


def _generate_title_worker(conversation_id: str) -> None:
    """Background: build an AI (or media) title for a seed-titled conversation."""
    try:
        try:
            source = _read_title_source(conversation_id)
            if source in ("ai", "user"):
                return

            exchanges = conversation_exchanges(conversation_id)
            first_text: str | None = None
            first_idx: int | None = None
            for i, ex in enumerate(exchanges):
                q = ex.get("query") or ""
                if q.strip():
                    first_text = q
                    first_idx = i
                    break
            if first_text is None:
                return  # nothing to title — leave the seed/"New conversation"

            if _media_only_query(first_text):
                set_conversation_title(conversation_id, _MEDIA_TITLE, source="ai")
                return

            # Context from the first up-to-2 exchanges that have content.
            parts: list[str] = []
            total = 0
            for ex in exchanges[first_idx : first_idx + 2]:
                user_text = _strip_attached_file_blocks(ex.get("query") or "")
                if not user_text.strip():
                    continue
                block = f"User: {user_text}"
                resp = (ex.get("response") or "").strip()
                if resp:
                    if len(resp) > 600:
                        resp = resp[:600].rstrip() + "…"
                    block += f"\nAanya: {resp}"
                if total + len(block) > 1500 and parts:
                    break
                parts.append(block)
                total += len(block) + 2
            context = "\n\n".join(parts)
            if not context.strip():
                return

            from .config import load_provider
            from .providers.base import Message

            provider = load_provider()
            resp = provider.complete(
                messages=[Message(role="user", content=context)],
                system=_TITLE_SYSTEM_PROMPT,
            )
            title = _normalize_title(resp.content if resp else None)
            if not title:
                return
            set_conversation_title(conversation_id, title, source="ai")
        except Exception as exc:
            print(f"[conversations] warning: title generation failed: {exc}", file=sys.stderr)
    finally:
        with _title_inflight_lock:
            _title_inflight.discard(conversation_id)
