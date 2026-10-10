"""aanya's persistent memory of how to control the native apps she uses.

The desktop-app analog of site_memory. The motivating pain: driving Finder or
Slack via desktop_control, aanya re-discovers the same friction every time —
Finder's search field isn't in the accessibility tree (so find_element fails
and she must fall back to vision), Slack's workspace switch is done via the
far-left rail icons rather than the workspace-name button, and so on. None of
that is captured today, so every run pays the same trial-and-error tax.

This store fixes that: keyed by APP NAME, it holds the quirks and working
approaches aanya has learned for each app, so a repeat visit goes straight to
what works instead of probing the AX tree, missing, and re-deriving the vision
fallback. It's populated two ways — deliberately (the `app_note` tool, or the
post-task reflection step writing its findings here) — and surfaced back into
the prompt whenever a request names an app she already knows.

Design matches the rest of the project (site_memory / schedules / projects):
durable Postgres, self-migrating, best-effort (a missing/unreachable DB
degrades to empty/no-op, never crashes the main flow). Nothing here is tied to
a specific app — Finder/Slack are only the motivating examples.
"""

from __future__ import annotations

import os
import sys
import threading

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

from . import db
from . import deployment, shared_knowledge, user_scope

# Landmark kinds — descriptive only; nothing branches on the value.
#   quirk    — a gotcha ("search field not in the AX tree; use vision")
#   approach — how to accomplish something ("switch workspace via the far-left rail icons")
#   element  — where a control is ("the compose button is bottom-right")
#   path     — a menu/shortcut route ("Cmd+F opens search")
#   note     — anything else
KINDS = ("quirk", "approach", "element", "path", "note")

_RECALL_CAP = 20

_SCHEMA = """
CREATE TABLE IF NOT EXISTS app_landmarks (
    id SERIAL PRIMARY KEY,
    app TEXT NOT NULL,
    note TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'note',
    source TEXT NOT NULL DEFAULT 'agent',
    support_count INTEGER NOT NULL DEFAULT 1,
    last_used_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS app_landmarks_app_idx ON app_landmarks (app);
"""

# A UNIQUE table-constraint can't use an expression, so the case-insensitive
# uniqueness lives in a dedicated index; the ON CONFLICT targets it. Dev only:
# production replaces it with a per-user index (shared_knowledge.
# production_schema), and re-creating this one there fails on rows two users
# legitimately share.
_DEV_UNIQUE = (
    "CREATE UNIQUE INDEX IF NOT EXISTS app_landmarks_uniq_idx "
    "ON app_landmarks (app, kind, lower(note))"
)


# Shared with every other self-migrating module in this project (see
# memory/store.py for the deadlock incident this one-mutex pattern fixes).
_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
    except Exception as exc:
        print(f"[app_memory] warning: store unavailable: {exc}", file=sys.stderr)
        return None
    global _schema_ready
    if not _schema_ready:
        with _schema_lock:
            if not _schema_ready:
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
                        cur.execute(_SCHEMA)
                        if not deployment.is_production():
                            cur.execute(_DEV_UNIQUE)
                        # Per-user scoping foundation — see
                        # orchestrator/user_scope.py. Schema-only for now,
                        # same reasoning as site_memory.py (its sibling
                        # store): written from worker threads without
                        # request-scoped identity yet, and arguably shared
                        # know-how rather than private data.
                        user_scope.add_user_id_column(cur, "app_landmarks")
                        if deployment.is_production():
                            shared_knowledge.production_schema(cur, "app_landmarks")
                    conn.commit()
                    _schema_ready = True
                except Exception as exc:
                    print(f"[app_memory] warning: schema init failed: {exc}", file=sys.stderr)
                    try:
                        conn.rollback()
                    except Exception:
                        pass
    return conn


def app_key(name: str) -> str:
    """Canonical key for an app name: trimmed, lowercased. 'Finder' and
    'finder' collapse to one; the display form is not preserved (the note text
    carries any capitalization that matters)."""
    return (name or "").strip().lower()


# ---------------------------------------------------------------------------
# Write
# ---------------------------------------------------------------------------


def add(app: str, note: str, *, kind: str = "note", source: str = "agent") -> bool:
    """Save (or reinforce) one thing aanya learned about controlling an app.
    Re-adding the same note bumps its support/recency instead of duplicating.
    Returns True on a successful write, False if the store was unavailable."""
    a = app_key(app)
    n = (note or "").strip()
    k = (kind or "note").strip().lower() or "note"
    if not a or not n:
        return False
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            if deployment.is_production():
                cur.execute(
                    "INSERT INTO app_landmarks (app, note, kind, source, user_id) VALUES (%s, %s, %s, %s, %s) "
                    f"ON CONFLICT {shared_knowledge.conflict_target('app_landmarks')} DO UPDATE SET "
                    "support_count = app_landmarks.support_count + 1, last_used_at = now()",
                    (a, n, k, (source or "agent"), user_scope.stamp_user_id()),
                )
            else:
                cur.execute(
                    "INSERT INTO app_landmarks (app, note, kind, source) VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (app, kind, lower(note)) DO UPDATE SET "
                    "support_count = app_landmarks.support_count + 1, last_used_at = now()",
                    (a, n, k, (source or "agent")),
                )
        conn.commit()
        if deployment.is_production():
            shared_knowledge.submit("app_landmarks", a, n, k)
        return True
    except Exception as exc:
        print(f"[app_memory] warning: add failed: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------


def recall(app: str, *, cap: int = _RECALL_CAP) -> list[dict]:
    """Everything aanya knows about controlling an app, most-reinforced first."""
    a = app_key(app)
    if not a:
        return []
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT kind, note, support_count FROM app_landmarks "
                f"WHERE app = %s AND {scope_sql} "
                "ORDER BY support_count DESC, last_used_at DESC LIMIT %s",
                (a, *scope_params, int(cap)),
            )
            private = [{"kind": r[0], "note": r[1], "support_count": r[2]} for r in cur.fetchall()]
    except Exception:
        return []
    finally:
        conn.close()
    if deployment.is_production():
        return shared_knowledge.merge_rows(private, shared_knowledge.read_global("app_landmarks", a, cap), cap)
    return private


def render_map(app: str, *, cap: int = _RECALL_CAP) -> str:
    """A compact, prompt-ready block of what aanya knows about driving an app,
    or '' if nothing."""
    rows = recall(app, cap=cap)
    if not rows:
        return ""
    shared_rows = [r for r in rows if r.get("shared")]
    rows = [r for r in rows if not r.get("shared")]
    lines: list[str] = []
    if rows:
        lines = [f"What you've learned about controlling {app} (use it — don't re-probe):"]
        for r in rows:
            lines.append(f"- [{r['kind']}] {r['note']}")
    out = "\n".join(lines)
    if shared_rows:
        block = shared_knowledge.render_shared_block("app_landmarks", shared_rows)
        out = f"{out}\n\n{block}" if out else block
    return out


def known_apps() -> list[str]:
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause("user_id")
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT DISTINCT app FROM app_landmarks WHERE {scope_sql}",
                scope_params,
            )
            apps = [r[0] for r in cur.fetchall()]
    except Exception:
        return []
    finally:
        conn.close()
    if deployment.is_production():
        apps = sorted(set(apps) | set(shared_knowledge.read_global_keys("app_landmarks")))
    return apps


def maps_for_query(query: str, *, cap: int = _RECALL_CAP) -> str:
    """Control notes for any known app named in a request, so aanya walks in
    already knowing the app's quirks BEFORE she starts probing it. Matches an
    app when its name appears as a whole word in the request (case-insensitive).
    Empty when nothing matches or the store is down."""
    q = (query or "").lower()
    if not q:
        return ""
    import re

    blocks = []
    for a in known_apps():
        if not a:
            continue
        # whole-word match so "safari" doesn't fire on "safariland"
        if re.search(r"\b" + re.escape(a) + r"\b", q):
            m = render_map(a, cap=cap)
            if m:
                blocks.append(m)
    return "\n\n".join(blocks)


# ---------------------------------------------------------------------------
# Delete
# ---------------------------------------------------------------------------


def forget(app: str, note: str | None = None) -> int:
    a = app_key(app)
    if not a:
        return 0
    conn = _connect()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            if deployment.is_production():
                scope_sql, scope_params = user_scope.scope_clause("user_id")
                if note is None:
                    cur.execute(
                        f"DELETE FROM app_landmarks WHERE app = %s AND scope = 'user' AND {scope_sql}",
                        (a, *scope_params),
                    )
                else:
                    cur.execute(
                        "DELETE FROM app_landmarks WHERE app = %s AND lower(note) = lower(%s) "
                        f"AND scope = 'user' AND {scope_sql}",
                        (a, note.strip(), *scope_params),
                    )
            elif note is None:
                cur.execute("DELETE FROM app_landmarks WHERE app = %s", (a,))
            else:
                cur.execute(
                    "DELETE FROM app_landmarks WHERE app = %s AND lower(note) = lower(%s)",
                    (a, note.strip()),
                )
            removed = cur.rowcount
        conn.commit()
        return int(removed or 0)
    except Exception:
        return 0
    finally:
        conn.close()
