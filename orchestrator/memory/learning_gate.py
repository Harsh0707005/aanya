"""Decide whether a finished run is worth LEARNING from.

Every post-run learner — consolidation (facts/entities/episodes), workflow
capture, reflection — used to fire on raw activity: "did this run make three
or more successful tool calls?" A recurring monitor clears that bar on every
single run, so one scheduled job that polled an inbox every ten minutes
produced hundreds of near-identical "feedback" memories and a hundred copies
of the same workflow in a week, while teaching nothing new after its first
run. The user-facing loop never saw any of it except as retrieval noise.

The rule here is about NOVELTY, not activity:

- A run owned by a person (the user-facing loop, a task the manager
  dispatched for them) is always worth learning from — that is the real
  conversation.
- A run fired by a schedule or a watcher repeats the SAME request text every
  time. The first run of a given request is worth learning from (it taught
  the pathway); later runs are worth learning from only if something went
  WRONG (a tool error) — that is the only new information a repeat carries.
  Quiet repeats teach nothing and are skipped.

Kept in its own small table (`learning_seen`) rather than in memory_state so
the fact "this request has been learned from N times" survives restarts and
is shared by every learner. Best-effort like the rest of the DB layer: with
no database, every run is treated as new (today's behaviour).
"""

from __future__ import annotations

import hashlib
import re
import sys
import threading

from .. import db
from . import store

# Source kinds whose request text repeats verbatim run after run.
_REPEATING_SOURCE_KINDS = ("schedule", "watcher")

# The scheduler appends the precheck's live output to a monitor's request
# before dispatching; strip it so the hash is the job's own text.
_VOLATILE_SUFFIX_RE = re.compile(r"\n\n(Precheck result|Watcher event)[^\n]*:\n.*\Z", re.S)

_DDL = """
CREATE TABLE IF NOT EXISTS learning_seen (
    request_hash TEXT NOT NULL,
    kind TEXT NOT NULL,
    seen_count INTEGER NOT NULL DEFAULT 1,
    learned_count INTEGER NOT NULL DEFAULT 0,
    first_exchange_id INTEGER,
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (request_hash, kind)
);
"""
_schema_ready = False
_schema_lock = threading.Lock()


def source_kind(source) -> str:
    return (str(source or "").split(":", 1)[0]) or "user"


# Her own self-started look-ups and the notes she sends about them
# (orchestrator/initiative.py): never a source of memories, lessons or saved
# workflows about the person. What she found on the web is not something they said.
_NEVER_LEARN_KINDS = ("initiative", "aanya")


def never_learn(source) -> bool:
    return source_kind(source) in _NEVER_LEARN_KINDS


def is_repeating_source(source) -> bool:
    return source_kind(source) in _REPEATING_SOURCE_KINDS


def request_hash(query: str) -> str:
    text = _VOLATILE_SUFFIX_RE.sub("", query or "")
    text = re.sub(r"\s+", " ", text).strip().lower()
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def _conn():
    global _schema_ready
    conn = store._connect()
    if conn is None:
        return None
    if not _schema_ready:
        with _schema_lock:
            if not _schema_ready:
                try:
                    fp = db.schema_fingerprint(__file__)  # once per code version, not per process
                    if db.schema_current(conn, __name__, fp):
                        _schema_ready = True
                        return conn
                    with conn.cursor() as cur:
                        cur.execute(_DDL)
                        db.mark_schema_current(cur, __name__, fp)
                    conn.commit()
                    _schema_ready = True
                except Exception as exc:
                    print(f"[memory] warning: learning_seen schema failed: {exc}", file=sys.stderr)
                    conn.rollback()
    return conn


def should_learn(
    source,
    query: str,
    *,
    had_errors: bool,
    kind: str,
    exchange_id: int | None = None,
) -> bool:
    """True when learner `kind` ('reflect' | 'capture' | 'consolidate') should
    run on this exchange. Records the sighting either way, so a later call for
    the same request text knows it has been seen."""
    if never_learn(source):
        return False
    if not is_repeating_source(source):
        return True
    h = request_hash(query)
    # Per user: otherwise one user's monitor marking "this request has been
    # learned from" silences learning for every other user who happens to
    # schedule the same text. The owner's key is unchanged.
    from .. import user_scope

    uid = user_scope.current_user_id()
    if uid is not None and uid != user_scope.OWNER_USER_ID:
        h = hashlib.sha256(f"{uid}|{h}".encode("utf-8")).hexdigest()[:32]
    conn = _conn()
    if conn is None:
        return True
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT seen_count, learned_count FROM learning_seen WHERE request_hash = %s AND kind = %s",
                (h, kind),
            )
            row = cur.fetchone()
            first_time = row is None or int(row[1]) == 0
            learn = first_time or had_errors
            if row is None:
                cur.execute(
                    "INSERT INTO learning_seen (request_hash, kind, seen_count, learned_count, first_exchange_id) "
                    "VALUES (%s, %s, 1, %s, %s)",
                    (h, kind, 1 if learn else 0, exchange_id),
                )
            else:
                cur.execute(
                    "UPDATE learning_seen SET seen_count = seen_count + 1, "
                    "learned_count = learned_count + %s, last_seen_at = now() "
                    "WHERE request_hash = %s AND kind = %s",
                    (1 if learn else 0, h, kind),
                )
        conn.commit()
        return learn
    except Exception as exc:
        print(f"[memory] warning: learning gate failed ({kind}): {exc}", file=sys.stderr)
        return True
    finally:
        conn.close()


def reset(request_hash_value: str | None = None) -> None:
    """Test helper / manual reset: forget sightings (all, or one hash)."""
    conn = _conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            if request_hash_value is None:
                cur.execute("DELETE FROM learning_seen")
            else:
                cur.execute("DELETE FROM learning_seen WHERE request_hash = %s", (request_hash_value,))
        conn.commit()
    finally:
        conn.close()
