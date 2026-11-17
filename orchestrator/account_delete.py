"""Delete a person's account and everything stored under their user id.

Used by ``DELETE /admin/users/{id}``. The data model is wide — some thirty
self-migrating tables carry a ``user_id`` column (``user_scope.
add_user_id_column``) and new ones appear as features land — so this does
not keep a hand-written list that would go stale. It asks the database:

1. every table in ``public`` with a ``user_id`` column (``users`` itself is
   last, by its ``id``);
2. for each of those, child tables that reference it through a foreign key
   WITHOUT ``ON DELETE CASCADE`` and have no ``user_id`` of their own (for
   example ``actions`` → ``exchanges``): their rows are deleted first through
   the parent's key, otherwise the parent delete would fail;
3. then the user's rows in every scoped table, each in its own savepoint so a
   foreign-key refusal defers that table to a later pass instead of aborting
   the whole transaction. Passes repeat until nothing is left or nothing
   moves.

Everything happens in ONE transaction: either the account and all its rows
are gone, or nothing changed. The per-user workspace folder (confined
production users) is removed afterwards, outside the transaction, since a
filesystem step cannot be rolled back with it.

Only the admin API calls this, and only after its own guards (never the
owner pseudo-user, never an owner-email account, never the caller).
"""

from __future__ import annotations

import shutil
import sys
import uuid

from . import db

_MAX_PASSES = 8


def _tables_with_user_id(cur) -> list[str]:
    cur.execute(
        """
        SELECT c.table_name
        FROM information_schema.columns c
        JOIN information_schema.tables t
          ON t.table_schema = c.table_schema AND t.table_name = c.table_name
        WHERE c.table_schema = 'public' AND c.column_name = 'user_id'
          AND t.table_type = 'BASE TABLE'
        ORDER BY c.table_name
        """
    )
    return [r[0] for r in cur.fetchall()]


def _has_column(cur, table: str, column: str) -> bool:
    cur.execute(
        "SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name=%s AND column_name=%s",
        (table, column),
    )
    return cur.fetchone() is not None


def _fk_children(cur, parents: list[str]) -> list[tuple[str, str, str, str]]:
    """(child_table, child_column, parent_table, parent_column) for every
    non-cascading single-column foreign key from a table WITHOUT user_id
    into one of ``parents``."""
    if not parents:
        return []
    cur.execute(
        """
        SELECT kcu.table_name, kcu.column_name, ccu.table_name, ccu.column_name
        FROM information_schema.referential_constraints rc
        JOIN information_schema.key_column_usage kcu
          ON kcu.constraint_name = rc.constraint_name AND kcu.constraint_schema = rc.constraint_schema
        JOIN information_schema.constraint_column_usage ccu
          ON ccu.constraint_name = rc.unique_constraint_name AND ccu.constraint_schema = rc.unique_constraint_schema
        WHERE rc.constraint_schema = 'public'
          AND rc.delete_rule <> 'CASCADE'
          AND ccu.table_name = ANY(%s)
        """,
        (parents,),
    )
    rows = [tuple(r) for r in cur.fetchall()]
    out = []
    for child, child_col, parent, parent_col in rows:
        if child in parents or child == parent:
            continue
        out.append((child, child_col, parent, parent_col))
    return out


def purge_user(user_id) -> dict:
    """Delete the account and its rows. Returns ``{"tables": {name: rows},
    "failed": [names], "workspace_removed": bool}``. Raises on a database
    failure that left nothing changed."""
    uid = str(uuid.UUID(str(user_id)))
    counts: dict[str, int] = {}
    failed: list[str] = []
    with db.connect(connect_timeout=10) as conn:
        with conn.cursor() as cur:
            tables = [t for t in _tables_with_user_id(cur) if t != "users"]
            # Children referencing a scoped parent through a non-cascading FK,
            # with no user_id of their own: delete through the parent's key.
            for child, child_col, parent, parent_col in _fk_children(cur, tables):
                if _has_column(cur, child, "user_id"):
                    continue
                cur.execute("SAVEPOINT child_del")
                try:
                    cur.execute(
                        f'DELETE FROM "{child}" WHERE "{child_col}" IN '
                        f'(SELECT "{parent_col}" FROM "{parent}" WHERE user_id::text = %s)',
                        (uid,),
                    )
                    counts[child] = counts.get(child, 0) + int(cur.rowcount or 0)
                    cur.execute("RELEASE SAVEPOINT child_del")
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT child_del")
                    print(f"[account_delete] child {child} via {parent}: {exc}", file=sys.stderr)
            pending = list(tables)
            for _ in range(_MAX_PASSES):
                if not pending:
                    break
                still: list[str] = []
                for table in pending:
                    cur.execute("SAVEPOINT tbl_del")
                    try:
                        cur.execute(f'DELETE FROM "{table}" WHERE user_id::text = %s', (uid,))
                        counts[table] = int(cur.rowcount or 0)
                        cur.execute("RELEASE SAVEPOINT tbl_del")
                    except Exception:
                        cur.execute("ROLLBACK TO SAVEPOINT tbl_del")
                        still.append(table)
                if len(still) == len(pending):
                    break  # nothing moved this pass; give up on these
                pending = still
            failed = pending
            if failed:
                raise RuntimeError(
                    "could not delete rows from: " + ", ".join(failed)
                    + " (a foreign key still points at them); nothing was deleted"
                )
            cur.execute("DELETE FROM users WHERE id::text = %s", (uid,))
            counts["users"] = int(cur.rowcount or 0)
        conn.commit()

    removed = _remove_workspace(uid)
    return {"tables": {k: v for k, v in counts.items() if v}, "failed": failed, "workspace_removed": removed}


def _remove_workspace(uid: str) -> bool:
    """The confined user's ``~/.aanya/users/<id>`` folder, production only.
    In dev every user shares the owner's home, which is never touched."""
    try:
        from . import credentials, deployment, user_scope

        if not deployment.is_production() or user_scope.is_owner(uuid.UUID(uid)):
            return False
        root = credentials._aanya_root() / "users" / uid
        if root.is_dir():
            shutil.rmtree(root, ignore_errors=True)
            return not root.exists()
    except Exception as exc:  # pragma: no cover - best effort
        print(f"[account_delete] workspace removal: {exc}", file=sys.stderr)
    return False
