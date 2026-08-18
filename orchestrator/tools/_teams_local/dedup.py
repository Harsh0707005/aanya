"""LevelDB internal-key handling: stripping the 8-byte sequence/type suffix
and picking the newest version when the same user key recurs across
multiple files/records (a .ldb's key may have been superseded by a later
write sitting in another .ldb or in the .log).

Every LevelDB internal key = `user_key + 8-byte-LE(sequence_number << 8 | type)`,
where type 0 = deletion, 1 = value (per `db/dbformat.h`'s `PackSequenceAndType`).
"""

from __future__ import annotations

from dataclasses import dataclass

_TYPE_DELETION = 0
_TYPE_VALUE = 1


@dataclass
class Record:
    user_key: bytes
    value: bytes | None  # None for a deletion
    sequence: int
    is_deletion: bool


def split_internal_key(internal_key: bytes) -> tuple[bytes, int, int] | None:
    """Returns (user_key, sequence, value_type) or None if too short to be
    a valid internal key (some SSTable entries are metadata, not real
    internal keys — callers should tolerate a None)."""
    if len(internal_key) < 8:
        return None
    user_key = internal_key[:-8]
    tag = int.from_bytes(internal_key[-8:], "little")
    sequence = tag >> 8
    value_type = tag & 0xFF
    return user_key, sequence, value_type


def records_from_ldb(pairs: list[tuple[bytes, bytes]]) -> list[Record]:
    out: list[Record] = []
    for internal_key, value in pairs:
        split = split_internal_key(internal_key)
        if split is None:
            continue
        user_key, sequence, value_type = split
        out.append(
            Record(
                user_key=user_key,
                value=None if value_type == _TYPE_DELETION else value,
                sequence=sequence,
                is_deletion=value_type == _TYPE_DELETION,
            )
        )
    return out


def records_from_log(entries) -> list[Record]:
    """`entries` is a list of leveldb_log.LogEntry — already has a plain
    user key (the log's WriteBatch keys are NOT internal keys, they're
    plain user keys; the sequence number comes from the WriteBatch header
    instead)."""
    return [
        Record(
            user_key=e.key,
            value=e.value,
            sequence=e.sequence,
            is_deletion=e.is_deletion,
        )
        for e in entries
    ]


def dedup_newest(records: list[Record]) -> dict[bytes, Record]:
    """Collapse to one Record per user_key, keeping the highest sequence
    number. A deletion can win too (correctly hiding an older value)."""
    best: dict[bytes, Record] = {}
    for rec in records:
        current = best.get(rec.user_key)
        if current is None or rec.sequence > current.sequence:
            best[rec.user_key] = rec
    return best


def dedup_live_values(records: list[Record]) -> dict[bytes, bytes]:
    """Like dedup_newest, but drops deletions and returns just the live
    key -> value mapping (what most callers actually want)."""
    winners = dedup_newest(records)
    return {k: r.value for k, r in winners.items() if not r.is_deletion and r.value is not None}
