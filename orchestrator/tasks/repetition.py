"""Notice when a worker is about to repeat an expensive kind of work by hand.

aanya is told to build reusable tools and workflows, but a worker only ever
sees its own brief: it cannot tell that this is the twelfth task of the same
kind, each of which re-derived the same procedure in 80-120 tool calls. Over
two days, a dozen site investigations were each done from scratch that way,
and none of them produced anything the next one could reuse.

Before a worker starts, this compares its brief with the caller's earlier
tasks. Briefs are embedded (the same model memory uses); measured on real
history, "the same kind of work on a different target" scores 0.80-0.90,
different work in the same project 0.60-0.77, and a recurring job repeating
itself on purpose ~1.0. When at least ``_MIN_SIMILAR`` earlier tasks fall in
[_SIMILAR, _SAME) and those runs were expensive, the worker's brief gets a
short note with the real numbers: find the reusable script/tool/workflow an
earlier run made, or build one first and then use it, and record where it is.

Nothing here knows what the work is about. Best-effort throughout: any
failure (no DB, no embeddings key) returns no note and the task runs as before.
"""

from __future__ import annotations

import os
import statistics
import sys

import numpy as np

from .. import db, user_scope

_SIMILAR = float(os.environ.get("AANYA_REPEAT_SIMILARITY", "0.80"))
_SAME = 0.98          # at or above: the same job again (a monitor), not a new target
_MIN_SIMILAR = 3      # earlier tasks of this kind before the note appears
_LOOKBACK_DAYS = 30
_MAX_CANDIDATES = 400
_BACKFILL_PER_CALL = 40
_MIN_MEDIAN_CALLS = 15     # "expensive": median tool calls of the earlier runs...
_MIN_MEDIAN_MINUTES = 10   # ...or median run time
_TEXT_CHARS = 1500

_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_embeddings (
    task_id INTEGER PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    embedding FLOAT4[] NOT NULL
)
"""
_schema_ready = False


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
    except Exception:
        return None
    global _schema_ready
    if not _schema_ready:
        try:
            from . import store as tasks_store

            other = tasks_store._connect()  # makes sure `tasks` exists first
            if other is not None:
                other.close()
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(%s)", (727001,))
                cur.execute(_SCHEMA)
            conn.commit()
            _schema_ready = True
        except Exception:
            conn.close()
            return None
    return conn


def _text(title: str | None, request: str | None) -> str:
    return f"{title or ''}\n{(request or '')[:_TEXT_CHARS]}"


def _embed_many(texts: list[str]) -> list[list[float]] | None:
    from ..memory import embeddings

    try:
        return embeddings.embed_many(texts)
    except Exception:
        return None


def _durable_id(cur, local_id: str) -> int | None:
    cur.execute(
        "SELECT id FROM tasks WHERE pid = %s AND local_id = %s", (os.getpid(), local_id)
    )
    row = cur.fetchone()
    return row[0] if row else None


def _summarise(rows: list[tuple]) -> tuple[list[float], list[int]]:
    minutes, calls = [], []
    for _id, _title, _src, status, started, finished, n_calls in rows:
        if status == "done" and started and finished:
            minutes.append((finished - started).total_seconds() / 60)
        if n_calls:
            calls.append(int(n_calls))
    return minutes, calls


def brief_note(local_id: str, title: str, request: str) -> str | None:
    """A note to put in front of this worker's brief, or None."""
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            me = _durable_id(cur, local_id)
            if me is None:
                return None
            vecs = _embed_many([_text(title, request)])
            if not vecs:
                return None
            mine = np.asarray(vecs[0], dtype=np.float32)
            cur.execute(
                "INSERT INTO task_embeddings (task_id, embedding) VALUES (%s, %s) "
                "ON CONFLICT (task_id) DO UPDATE SET embedding = EXCLUDED.embedding",
                (me, mine.tolist()),
            )
            clause, params = user_scope.scope_clause()
            cur.execute(
                "SELECT t.id, t.title, t.request, e.embedding FROM tasks t "
                "LEFT JOIN task_embeddings e ON e.task_id = t.id "
                f"WHERE t.id <> %s AND t.created_at > now() - make_interval(days => %s) AND {clause} "
                "ORDER BY t.id DESC LIMIT %s",
                (me, _LOOKBACK_DAYS, *params, _MAX_CANDIDATES),
            )
            rows = cur.fetchall()
            missing = [r for r in rows if r[3] is None][:_BACKFILL_PER_CALL]
            if missing:
                filled = _embed_many([_text(r[1], r[2]) for r in missing])
                if filled:
                    for r, v in zip(missing, filled):
                        cur.execute(
                            "INSERT INTO task_embeddings (task_id, embedding) VALUES (%s, %s) "
                            "ON CONFLICT (task_id) DO NOTHING",
                            (r[0], v),
                        )
                    got = {r[0]: v for r, v in zip(missing, filled)}
                    rows = [(r[0], r[1], r[2], r[3] if r[3] is not None else got.get(r[0])) for r in rows]
            conn.commit()

            # Only vectors from the same embedding model are comparable: a
            # different length means an older/other model, so skip those.
            ids, mat = [], []
            for tid, _t, _r, emb in rows:
                if emb and len(emb) == len(mine):
                    ids.append(tid)
                    mat.append(emb)
            if not mat:
                return None
            m = np.asarray(mat, dtype=np.float32)
            sims = (m @ mine) / (np.linalg.norm(m, axis=1) * float(np.linalg.norm(mine)) + 1e-9)
            similar = [ids[i] for i in np.argsort(-sims) if _SIMILAR <= sims[i] < _SAME]
            if len(similar) < _MIN_SIMILAR:
                return None

            cur.execute(
                "SELECT t.id, t.title, t.source, t.status, t.started_at, t.finished_at, t.created_at "
                "FROM tasks t WHERE t.id = ANY(%s) ORDER BY t.id DESC",
                (similar[:25],),
            )
            base = cur.fetchall()
            sources = [r[2] for r in base]
            oldest = min(r[6] for r in base)
            cur.execute(
                "SELECT source, count(*) FROM actions WHERE source = ANY(%s) AND created_at >= %s "
                "GROUP BY source",
                (sources, oldest),
            )
            per_source = dict(cur.fetchall())
            conn.commit()
            info = [(*r[:6], per_source.get(r[2], 0)) for r in base]
    except Exception as exc:
        print(f"[tasks.repetition] skipped: {exc}", file=sys.stderr)
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass

    minutes, calls = _summarise(info)
    med_min = statistics.median(minutes) if minutes else 0.0
    med_calls = statistics.median(calls) if calls else 0
    if med_calls < _MIN_MEDIAN_CALLS and med_min < _MIN_MEDIAN_MINUTES:
        return None  # repeated, but cheap: nothing worth building

    active = [r[1] for r in info if r[3] in ("queued", "running")]
    examples = [r[1] for r in info if r[3] not in ("queued", "running")][:5]
    lines = [
        "[Repeated work] Before you start: this is the same kind of work as "
        f"{len(similar)} earlier tasks of yours in the last {_LOOKBACK_DAYS} days "
        f"(e.g. {'; '.join(examples) or '; '.join(active[:3])}).",
    ]
    cost = []
    if med_calls:
        cost.append(f"a median of {int(med_calls)} tool calls")
    if med_min:
        cost.append(f"{med_min:.0f} minutes")
    if cost:
        lines.append(
            "Each of those was worked out by hand, step by step: "
            + " and ".join(cost) + " per run."
        )
    lines.append(
        "Do not redo the whole procedure by hand again. First look for something an "
        "earlier run left to reuse: a saved workflow in your context or list_workflows, "
        "a script or command in the project, a tool in your tool list. If there is "
        "nothing, make the repeatable part reusable before doing this one: put the "
        "mechanical steps (fetching, capturing, probing, transforming, checking) into a "
        "script or tool that takes the target as an argument (create_tool for a new "
        "tool, or delegate a script in the project to the coding agent), run it for "
        "this target, and keep your own reasoning for what genuinely differs per "
        "target. Then record where it is and how to run it (save_workflow and "
        "remember), so the next task of this kind finds it."
    )
    if active:
        lines.append(
            "Other tasks of this kind are running right now ("
            + "; ".join(active[:4])
            + "). Check whether one of them has already started such a script before "
            "you build a second one."
        )
    return "\n".join(lines)
