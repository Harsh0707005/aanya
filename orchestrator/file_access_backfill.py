"""One-off: give files saved before production mode their owner markers.

In production, `file_access.may_access` lets only the server OWNER fetch a
file that has no owner marker (fail closed). Files uploaded or sent back
before the switch have no marker, so without this every non-owner would lose
access to the attachments in their own old conversations.

The owner of each file is read from the exchanges that reference it: the
trace's `user_attachments` (what the person uploaded) and `attachments`
(files aanya sent back), stamped with the exchange's `user_id`.

Safe by construction:
  * never overwrites an existing marker;
  * a NULL user_id is the owner's legacy data — left unmarked, which already
    means "owner only";
  * a file referenced by two different users is left unmarked (owner only)
    and reported, rather than guessing who it belongs to;
  * reads the database through a read-only transaction.

    python -m orchestrator.file_access_backfill --dry-run
    python -m orchestrator.file_access_backfill
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import file_access

_TRACE_KEYS = ("user_attachments", "attachments")


def _ids_in_trace(raw) -> set[str]:
    if not raw:
        return set()
    try:
        trace = raw if isinstance(raw, dict) else json.loads(raw)
    except (TypeError, ValueError):
        return set()
    if not isinstance(trace, dict):
        return set()
    out: set[str] = set()
    for key in _TRACE_KEYS:
        for item in trace.get(key) or []:
            if not isinstance(item, dict):
                continue
            fid = str(item.get("id") or "").strip().lower()
            if not file_access._ID_RE.match(fid):
                fid = file_access.file_id_of(item.get("path") or item.get("filename") or "") or ""
            if fid and file_access._ID_RE.match(fid):
                out.add(fid)
    return out


def collect_owners(rows) -> tuple[dict[str, str], set[str]]:
    """From (user_id, trace) rows: {file_id: owner uuid str} for files with
    exactly one non-owner user, plus the set of ids claimed by >1 user."""
    claims: dict[str, set[str]] = {}
    for user_id, trace in rows:
        if user_id is None:
            continue
        for fid in _ids_in_trace(trace):
            claims.setdefault(fid, set()).add(str(user_id))
    owners = {fid: next(iter(users)) for fid, users in claims.items() if len(users) == 1}
    conflicts = {fid for fid, users in claims.items() if len(users) > 1}
    return owners, conflicts


def _read_rows(dsn: str):
    import psycopg

    with psycopg.connect(dsn, connect_timeout=5) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        cur = conn.execute(
            "SELECT user_id, trace FROM exchanges "
            "WHERE trace IS NOT NULL AND user_id IS NOT NULL "
            "AND trace LIKE '%attachments%'"
        )
        return cur.fetchall()


def backfill(*, dsn: str | None = None, dry_run: bool = False, root: Path | None = None, rows=None) -> dict:
    """Write missing markers. Returns counts:
    {"referenced", "written", "existing", "conflicts", "dry_run"}."""
    if rows is None:
        dsn = dsn or os.environ.get("DATABASE_URL")
        if not dsn:
            raise SystemExit("DATABASE_URL is not set")
        rows = _read_rows(dsn)
    owners, conflicts = collect_owners(rows)
    base = root or file_access._ROOT
    written = existing = 0
    if not dry_run:
        base.mkdir(parents=True, exist_ok=True)
    for fid, uid in sorted(owners.items()):
        marker = base / fid
        if marker.exists():
            existing += 1
            continue
        if not dry_run:
            marker.write_text(uid, encoding="utf-8")
        written += 1
    return {
        "referenced": len(owners) + len(conflicts),
        "written": written,
        "existing": existing,
        "conflicts": len(conflicts),
        "dry_run": dry_run,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--dry-run", action="store_true", help="report what would be written, write nothing")
    args = parser.parse_args(argv)
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except Exception:
        pass
    result = backfill(dry_run=args.dry_run)
    verb = "would write" if args.dry_run else "wrote"
    print(
        f"file owner markers: {result['referenced']} referenced file(s); {verb} {result['written']}; "
        f"{result['existing']} already marked; {result['conflicts']} shared between users (left owner-only)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
