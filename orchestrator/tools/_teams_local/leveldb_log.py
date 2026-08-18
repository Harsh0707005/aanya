"""LevelDB write-ahead log (`.log`) reader.

Physical record format (per LevelDB's `db/log_format.h`): the file is split
into fixed 32KB blocks. Each physical record within a block is:

    crc32c (4 bytes LE) + length (2 bytes LE) + type (1 byte) + data

`type` is one of kFullType=1 / kFirstType=2 / kMiddleType=3 / kLastType=4.
A logical record may be split across several physical records (First,
then zero or more Middle, then Last) when it doesn't fit in the remaining
space of a block; a Full record is a standalone logical record.

Each reassembled logical record's payload is a LevelDB WriteBatch:

    sequence (8 bytes LE) + count (4 bytes LE), then `count` entries:
      tag=1 (kTypeValue):    varint(key_len) + key + varint(value_len) + value
      tag=0 (kTypeDeletion): varint(key_len) + key
"""

from __future__ import annotations

from dataclasses import dataclass

from .varint import decode_varint

_BLOCK_SIZE = 32768
_HEADER_SIZE = 7  # crc(4) + length(2) + type(1)

_K_FULL = 1
_K_FIRST = 2
_K_MIDDLE = 3
_K_LAST = 4


@dataclass
class LogEntry:
    sequence: int  # base sequence number of the WriteBatch this came from
    key: bytes
    value: bytes | None  # None for a deletion
    is_deletion: bool


def _read_physical_records(data: bytes) -> list[tuple[int, bytes]]:
    """Yield (type, payload) for every physical record in the file,
    walking block-by-block. Corrupt/truncated records are skipped rather
    than raising, so one bad record can't kill the whole read."""
    records: list[tuple[int, bytes]] = []
    n = len(data)
    block_start = 0
    while block_start < n:
        pos = block_start
        block_end = min(block_start + _BLOCK_SIZE, n)
        while pos + _HEADER_SIZE <= block_end:
            length = int.from_bytes(data[pos + 4 : pos + 6], "little")
            rtype = data[pos + 6]
            if rtype == 0 and length == 0:
                # Trailing zero-padding at the end of a block — LevelDB
                # pads a block with zeros if a header wouldn't fit; not a
                # real record.
                break
            payload_start = pos + _HEADER_SIZE
            payload_end = payload_start + length
            if payload_end > block_end:
                # Corrupt/truncated record — bail out of this block.
                break
            records.append((rtype, data[payload_start:payload_end]))
            pos = payload_end
        block_start += _BLOCK_SIZE
    return records


def _reassemble_logical_records(physical: list[tuple[int, bytes]]) -> list[bytes]:
    logical: list[bytes] = []
    current = bytearray()
    in_fragment = False
    for rtype, payload in physical:
        if rtype == _K_FULL:
            if in_fragment:
                # Abandoned partial fragment — drop it, a Full record
                # starting mid-fragment means the fragment was corrupt.
                current = bytearray()
                in_fragment = False
            logical.append(bytes(payload))
        elif rtype == _K_FIRST:
            current = bytearray(payload)
            in_fragment = True
        elif rtype == _K_MIDDLE:
            if in_fragment:
                current += payload
            # else: stray Middle with no First — ignore.
        elif rtype == _K_LAST:
            if in_fragment:
                current += payload
                logical.append(bytes(current))
                current = bytearray()
                in_fragment = False
            # else: stray Last — ignore.
        # Unknown type: ignore, matches LevelDB's own tolerant behavior.
    return logical


def _parse_write_batch(batch: bytes) -> list[LogEntry]:
    entries: list[LogEntry] = []
    if len(batch) < 12:
        return entries
    sequence = int.from_bytes(batch[0:8], "little")
    count = int.from_bytes(batch[8:12], "little")
    pos = 12
    n = len(batch)
    seen = 0
    while pos < n and seen < count:
        tag = batch[pos]
        pos += 1
        try:
            if tag == 1:  # kTypeValue
                key_len, pos = decode_varint(batch, pos)
                key = batch[pos : pos + key_len]
                pos += key_len
                val_len, pos = decode_varint(batch, pos)
                value = batch[pos : pos + val_len]
                pos += val_len
                entries.append(LogEntry(sequence + seen, bytes(key), bytes(value), False))
            elif tag == 0:  # kTypeDeletion
                key_len, pos = decode_varint(batch, pos)
                key = batch[pos : pos + key_len]
                pos += key_len
                entries.append(LogEntry(sequence + seen, bytes(key), None, True))
            else:
                # Unknown tag (e.g. a record type this reader doesn't
                # model) — can't safely continue parsing this batch since
                # we don't know its length; stop here rather than guess.
                break
        except Exception:
            break
        seen += 1
    return entries


def read_log_file(path: str) -> list[LogEntry]:
    """Read every reassembled WriteBatch entry out of a LevelDB .log file.
    Best-effort: a corrupt record/batch is skipped, never raises."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return []
    physical = _read_physical_records(data)
    logical = _reassemble_logical_records(physical)
    entries: list[LogEntry] = []
    for batch in logical:
        try:
            entries.extend(_parse_write_batch(batch))
        except Exception:
            continue
    return entries
