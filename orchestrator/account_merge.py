"""Merge one aanya account's data into another (Postgres).

Used when the same person ends up with two accounts — e.g. they chatted as an
app-less WhatsApp guest and ALSO have a real signed-up account, and we link
them (by email from WhatsApp, or by linking the number from the desktop app).

``merge_data(from_uid, to_uid)`` re-points every user-scoped row from the
source account to the target, then removes the source's ``users`` row. It is
deliberately GENERIC: it discovers every table with a ``user_id`` column
(the project's one scoping convention — see user_scope.add_user_id_column) and
re-points it, so a new scoped store is covered automatically. A curated
exclude set keeps identity/link tables out of the blanket re-point (they're
handled by the caller, which knows the intended end state).

Best-effort and defensive: each table is re-pointed under its own savepoint so
one odd table can't abort the whole merge; a missing DB degrades to a no-op.
This NEVER decides WHETHER a merge is allowed — the caller enforces that
(e.g. never merging into an owner/admin account from a chat-typed email).
"""

from __future__ import annotations

import os
import sys
import uuid

from . import db

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

# Tables whose user_id must NOT be blanket-re-pointed: identity itself, the
# phone↔account map (the caller re-points it to the intended end state), and
# login sessions (identity-bound; a guest has none).
_EXCLUDE = frozenset({"users", "whatsapp_links", "sessions"})


def _available() -> bool:
    return bool(psycopg is not None and os.environ.get("DATABASE_URL"))


def _as_uuid(v) -> uuid.UUID:
    return v if isinstance(v, uuid.UUID) else uuid.UUID(str(v))


def scoped_tables(conn) -> list[str]:
    """Every public table with a ``user_id`` column, minus the excludes."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT table_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND column_name = 'user_id' "
            "ORDER BY table_name"
        )
        return [r[0] for r in cur.fetchall() if r[0] not in _EXCLUDE]


def merge_data(from_uid, to_uid) -> dict:
    """Re-point every user-scoped row from ``from_uid`` to ``to_uid`` and
    delete the source users row. Returns {table: rows_moved, ...} (plus
    "_users_deleted"). Best-effort; never raises."""
    src, dst = str(_as_uuid(from_uid)), str(_as_uuid(to_uid))
    if src == dst or not _available():
        return {}
    moved: dict[str, int] = {}
    try:
        with db.connect(os.environ["DATABASE_URL"], connect_timeout=5) as conn:
            for table in scoped_tables(conn):
                try:
                    with conn.cursor() as cur:
                        cur.execute("SAVEPOINT m")
                        # table comes from information_schema (code/DB-controlled),
                        # never user input — safe to interpolate.
                        cur.execute(
                            f"UPDATE {table} SET user_id = %s WHERE user_id = %s",
                            (dst, src),
                        )
                        if cur.rowcount:
                            moved[table] = cur.rowcount
                        cur.execute("RELEASE SAVEPOINT m")
                except Exception as exc:  # noqa: BLE001 — skip the odd table, keep going
                    try:
                        with conn.cursor() as cur:
                            cur.execute("ROLLBACK TO SAVEPOINT m")
                    except Exception:
                        pass
                    print(f"[account_merge] skip {table}: {type(exc).__name__}: {exc}",
                          file=sys.stderr, flush=True)
            with conn.cursor() as cur:
                cur.execute("DELETE FROM users WHERE id = %s", (src,))
                moved["_users_deleted"] = cur.rowcount
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        print(f"[account_merge] merge_data failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
    try:
        from . import user_scope

        user_scope.clear_owner_cache()
    except Exception:
        pass
    return moved
