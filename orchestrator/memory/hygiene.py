"""Keep memory from silently going stale or growing without bound.

Runs at the end of each consolidation pass (AANYA_MEMORY_HYGIENE=0 turns it
off). Every step is scoped to the effective user and safe to repeat.

1. Check-by dates for time-sensitive memories that predate freshness.py:
   such a memory gets ``created_at + 30 days``, so ones already older than
   that stop being recalled and show as "may be out of date" on the Memory
   screen until the person confirms or deletes them. Nothing is deleted.
2. Mined procedures seen fewer than 3 times (so never shown to aanya) and not
   seen for 60 days are deleted. They are recounted from the action log, so a
   pattern that comes back is mined again.
3. This user's own tool lessons seen once and not seen for 60 days are
   deleted: the mistake did not recur. A lesson is recorded again the next
   time the mistake happens. Shared lessons (other users' tier) are untouched.

Measured on the owner's store (2026-10-21): 214 time-sensitive memories
(107 past 30 days), 787 stale low-support procedures, 386 stale one-off
lessons.
"""

from __future__ import annotations

import os
import sys

from .. import db, user_scope
from .freshness import CHECK_AFTER, _TIME_SENSITIVE

STALE_AFTER_DAYS = 60
PROCEDURE_SURFACE_SUPPORT = 3   # retrieval.learned_workflows shows support >= 3

# The freshness regex in Postgres syntax (\m / \M are Postgres word boundaries).
_PG_TIME_SENSITIVE = (
    _TIME_SENSITIVE.pattern.replace(r"\b(", r"\m(").replace(r")\b", r")\M")
)


def enabled() -> bool:
    return os.environ.get("AANYA_MEMORY_HYGIENE", "1").strip().lower() not in {"0", "false", "no", "off"}


def run(dry_run: bool = False) -> dict:
    """Apply (or with dry_run, only count) each step. Returns counts."""
    out = {"check_by_set": 0, "procedures_pruned": 0, "lessons_pruned": 0}
    if not enabled():
        return out
    try:
        conn = db.connect()
    except Exception as exc:  # noqa: BLE001
        print(f"[memory] hygiene skipped: {exc}", file=sys.stderr)
        return out
    if conn is None:
        return out
    scope_sql, scope_params = user_scope.scope_clause()
    stale = f"now() - interval '{int(STALE_AFTER_DAYS)} days'"
    steps = {
        "check_by_set": (
            "FROM memories WHERE valid_until IS NULL AND superseded_by IS NULL AND NOT archived "
            f"AND content ~* %s AND {scope_sql}",
            (_PG_TIME_SENSITIVE, *scope_params),
            "UPDATE memories SET valid_until = created_at + %s "
            "WHERE valid_until IS NULL AND superseded_by IS NULL AND NOT archived "
            f"AND content ~* %s AND {scope_sql}",
            (CHECK_AFTER, _PG_TIME_SENSITIVE, *scope_params),
        ),
        "procedures_pruned": (
            f"FROM procedures WHERE support_count < %s AND last_seen_at < {stale} AND {scope_sql}",
            (PROCEDURE_SURFACE_SUPPORT, *scope_params),
            f"DELETE FROM procedures WHERE support_count < %s AND last_seen_at < {stale} AND {scope_sql}",
            (PROCEDURE_SURFACE_SUPPORT, *scope_params),
        ),
        "lessons_pruned": (
            "FROM lessons WHERE support_count <= 1 AND COALESCE(last_seen_at, created_at) < "
            f"{stale} AND scope IS DISTINCT FROM 'global' AND {scope_sql}",
            scope_params,
            "DELETE FROM lessons WHERE support_count <= 1 AND COALESCE(last_seen_at, created_at) < "
            f"{stale} AND scope IS DISTINCT FROM 'global' AND {scope_sql}",
            scope_params,
        ),
    }
    try:
        with conn.cursor() as cur:
            for key, (where, where_params, change, change_params) in steps.items():
                try:
                    if dry_run:
                        cur.execute("SELECT count(*) " + where, where_params)
                        out[key] = int(cur.fetchone()[0])
                    else:
                        cur.execute(change, change_params)
                        out[key] = cur.rowcount
                except Exception as exc:  # noqa: BLE001 — one step failing must not stop the rest
                    conn.rollback()
                    print(f"[memory] hygiene step {key} failed: {exc}", file=sys.stderr)
        if not dry_run:
            conn.commit()
    finally:
        conn.close()
    return out
