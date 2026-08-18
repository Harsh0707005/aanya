"""LEB128 varint decoding, shared by LevelDB's own on-disk format and by
Chromium's V8/IndexedDB encodings (both use the same base-128 scheme)."""

from __future__ import annotations


class VarintError(Exception):
    pass


def decode_varint(buf: bytes, offset: int) -> tuple[int, int]:
    """Decode one LEB128 varint from `buf` starting at `offset`.

    Returns (value, new_offset). Raises VarintError if the buffer runs out
    before a terminating byte (top bit clear) is found, or the varint would
    exceed a sane bound (guards against runaway reads on corrupt data).
    """
    result = 0
    shift = 0
    pos = offset
    for _ in range(10):  # 10 bytes covers a full 64-bit varint with margin
        if pos >= len(buf):
            raise VarintError("truncated varint")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
    raise VarintError("varint too long")


def decode_varint64(buf: bytes, offset: int) -> tuple[int, int]:
    """Alias — LevelDB has separate 32/64-bit varint encode paths but the
    decode logic is identical either way."""
    return decode_varint(buf, offset)
