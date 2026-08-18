"""Ties the LevelDB readers together: copy a live LevelDB directory to a
temp dir (so we never touch/lock the real Teams files while Teams itself
has them open), read every .log and .ldb file in it, and dedup down to the
live key -> value map using LevelDB's own sequence-number rule.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass, field

from . import dedup
from .leveldb_log import read_log_file
from .leveldb_table import read_ldb_file


@dataclass
class LevelDBSnapshot:
    source_path: str
    temp_dir: str | None
    live: dict[bytes, bytes] = field(default_factory=dict)
    record_count: int = 0  # total records seen before dedup (diagnostic)
    ldb_files: int = 0
    log_files: int = 0
    error: str | None = None


def snapshot_and_read(source_dir: str) -> LevelDBSnapshot:
    """Copy `source_dir` (a LevelDB directory) to a fresh temp dir, then
    read every .log/.ldb file from the COPY only — the original is never
    opened for reading or writing. Returns the deduped live key->value map
    plus some diagnostics. Degrades cleanly (returns an empty snapshot with
    `.error` set) if the directory doesn't exist or copying fails."""
    if not source_dir or not os.path.isdir(source_dir):
        return LevelDBSnapshot(source_path=source_dir, temp_dir=None, error="directory not found")

    temp_dir = tempfile.mkdtemp(prefix="teams_local_")
    try:
        # Copy file-by-file rather than shutil.copytree so one unreadable
        # file (e.g. a permissions hiccup mid-write) doesn't abort the
        # whole snapshot.
        copied_any = False
        for name in os.listdir(source_dir):
            if not (name.endswith(".log") or name.endswith(".ldb") or name in ("CURRENT",)):
                continue
            src = os.path.join(source_dir, name)
            dst = os.path.join(temp_dir, name)
            try:
                shutil.copyfile(src, dst)
                copied_any = True
            except OSError:
                continue
        if not copied_any:
            return LevelDBSnapshot(
                source_path=source_dir, temp_dir=temp_dir, error="no readable .log/.ldb files found"
            )

        all_records: list[dedup.Record] = []
        ldb_count = 0
        log_count = 0
        for name in sorted(os.listdir(temp_dir)):
            path = os.path.join(temp_dir, name)
            if name.endswith(".ldb"):
                pairs = read_ldb_file(path)
                all_records.extend(dedup.records_from_ldb(pairs))
                ldb_count += 1
            elif name.endswith(".log"):
                entries = read_log_file(path)
                all_records.extend(dedup.records_from_log(entries))
                log_count += 1

        live = dedup.dedup_live_values(all_records)
        return LevelDBSnapshot(
            source_path=source_dir,
            temp_dir=temp_dir,
            live=live,
            record_count=len(all_records),
            ldb_files=ldb_count,
            log_files=log_count,
        )
    except Exception as exc:  # noqa: BLE001 — best-effort, always return something usable
        return LevelDBSnapshot(source_path=source_dir, temp_dir=temp_dir, error=str(exc))
    finally:
        # We keep the temp copy around for the lifetime of the snapshot object
        # (caller may want to re-scan), but never re-touch the original.
        pass


def cleanup(snapshot: LevelDBSnapshot) -> None:
    if snapshot.temp_dir and os.path.isdir(snapshot.temp_dir):
        shutil.rmtree(snapshot.temp_dir, ignore_errors=True)
