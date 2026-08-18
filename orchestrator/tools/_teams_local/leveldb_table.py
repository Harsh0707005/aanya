"""LevelDB SSTable (`.ldb`) reader.

Layout (per LevelDB's `table/format.h` / `table/table_builder.cc`):

- The file ends with a fixed 48-byte footer: metaindex BlockHandle (up to
  two varints) + index BlockHandle (up to two varints), zero-padded out to
  40 bytes, followed by an 8-byte little-endian magic number
  0xdb4775248b80fb57.
- A BlockHandle is `varint(offset) + varint(size)`.
- A "block" on disk is `block_contents (size bytes) + compression_type
  (1 byte: 0=none, 1=snappy) + crc32c (4 bytes LE)`.
- Both the index block and every data block share the same entry encoding:
  restart-point/shared-prefix key compression. Each entry is
  `varint(shared_bytes) + varint(unshared_bytes) + varint(value_length) +
  unshared_key_bytes + value_bytes`, where the full key is
  `previous_key[:shared_bytes] + unshared_key_bytes`. The entries region is
  followed by a trailer: `restart_count` 4-byte-LE restart offsets, then a
  final 4-byte-LE `restart_count`.
- The index block's values are themselves encoded BlockHandles pointing at
  each data block. We walk every index entry (not seeking for a specific
  key) since the goal is to recover everything, not do a point lookup.

We don't need the MANIFEST or metaindex block at all for a full scan.
"""

from __future__ import annotations

from dataclasses import dataclass

from .snappy import SnappyError, snappy_decompress
from .varint import decode_varint

_MAGIC = 0xDB4775248B80FB57
_FOOTER_SIZE = 48
_TRAILER_SIZE = 5  # compression_type(1) + crc32c(4)


class TableError(Exception):
    pass


@dataclass
class BlockHandle:
    offset: int
    size: int


def _decode_block_handle(buf: bytes, pos: int) -> tuple[BlockHandle, int]:
    offset, pos = decode_varint(buf, pos)
    size, pos = decode_varint(buf, pos)
    return BlockHandle(offset, size), pos


def _read_block_raw(data: bytes, handle: BlockHandle) -> bytes:
    start = handle.offset
    end = start + handle.size
    if end + _TRAILER_SIZE > len(data) or start < 0:
        raise TableError("block handle out of range")
    contents = data[start:end]
    compression_type = data[end]
    # crc32c at data[end+1:end+5] — not verified (best-effort reader, per spec).
    if compression_type == 0:
        return contents
    if compression_type == 1:
        return snappy_decompress(contents)
    raise TableError(f"unsupported compression type {compression_type}")


def _decode_block_entries(block: bytes) -> list[tuple[bytes, bytes]]:
    if len(block) < 4:
        return []
    num_restarts = int.from_bytes(block[-4:], "little")
    restart_array_start = len(block) - 4 - 4 * num_restarts
    if restart_array_start < 0:
        restart_array_start = len(block)  # corrupt trailer — scan whole thing
    entries: list[tuple[bytes, bytes]] = []
    pos = 0
    prev_key = b""
    limit = restart_array_start
    while pos < limit:
        try:
            shared, pos = decode_varint(block, pos)
            unshared, pos = decode_varint(block, pos)
            value_len, pos = decode_varint(block, pos)
            key_delta = block[pos : pos + unshared]
            pos += unshared
            value = block[pos : pos + value_len]
            pos += value_len
        except Exception:
            break
        if shared > len(prev_key):
            break  # corrupt — shared prefix longer than we have
        key = prev_key[:shared] + key_delta
        entries.append((key, value))
        prev_key = key
    return entries


def read_ldb_file(path: str) -> list[tuple[bytes, bytes]]:
    """Read every (internal_key, value) pair out of every data block in a
    .ldb SSTable. Best-effort: individual bad blocks/entries are skipped."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return []
    if len(data) < _FOOTER_SIZE:
        return []
    footer = data[-_FOOTER_SIZE:]
    magic = int.from_bytes(footer[-8:], "little")
    if magic != _MAGIC:
        return []  # not a valid table file (or a format this reader doesn't know)
    try:
        _metaindex_handle, pos = _decode_block_handle(footer, 0)
        index_handle, _pos = _decode_block_handle(footer, pos)
    except Exception:
        return []

    try:
        index_block = _read_block_raw(data, index_handle)
    except (TableError, SnappyError, Exception):
        return []

    results: list[tuple[bytes, bytes]] = []
    for _index_key, index_value in _decode_block_entries(index_block):
        try:
            data_handle, _ = _decode_block_handle(index_value, 0)
            data_block = _read_block_raw(data, data_handle)
        except Exception:
            continue
        try:
            results.extend(_decode_block_entries(data_block))
        except Exception:
            continue
    return results
