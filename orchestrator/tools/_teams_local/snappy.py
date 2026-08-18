"""Raw-block Snappy decompressor (NOT the streaming/framing format).

LevelDB compresses each block as a single raw Snappy "block": a varint
holding the uncompressed length, followed by a sequence of tagged elements
(literals and back-reference copies). This is a small, stable, well
documented format (see Google's snappy format_description.txt) — implemented
from scratch here since this project avoids adding a third-party dependency
for something this self-contained.
"""

from __future__ import annotations

from .varint import decode_varint


class SnappyError(Exception):
    pass


def snappy_decompress(data: bytes) -> bytes:
    if not data:
        return b""
    uncompressed_len, pos = decode_varint(data, 0)
    out = bytearray()
    n = len(data)
    while pos < n:
        tag = data[pos]
        pos += 1
        kind = tag & 0x03
        if kind == 0:
            # Literal.
            upper6 = tag >> 2
            if upper6 < 60:
                length = upper6 + 1
            else:
                extra_bytes = upper6 - 59  # 1..4
                if pos + extra_bytes > n:
                    raise SnappyError("truncated literal length")
                length_minus_1 = int.from_bytes(
                    data[pos : pos + extra_bytes], "little"
                )
                pos += extra_bytes
                length = length_minus_1 + 1
            if pos + length > n:
                raise SnappyError("truncated literal data")
            out += data[pos : pos + length]
            pos += length
        elif kind == 1:
            # Copy with 1-byte offset.
            length = ((tag >> 2) & 0x07) + 4
            if pos >= n:
                raise SnappyError("truncated copy-1 offset")
            offset = ((tag & 0xE0) << 3) | data[pos]
            pos += 1
            _apply_copy(out, offset, length)
        elif kind == 2:
            # Copy with 2-byte offset.
            length = (tag >> 2) + 1
            if pos + 2 > n:
                raise SnappyError("truncated copy-2 offset")
            offset = int.from_bytes(data[pos : pos + 2], "little")
            pos += 2
            _apply_copy(out, offset, length)
        else:
            # Copy with 4-byte offset.
            length = (tag >> 2) + 1
            if pos + 4 > n:
                raise SnappyError("truncated copy-4 offset")
            offset = int.from_bytes(data[pos : pos + 4], "little")
            pos += 4
            _apply_copy(out, offset, length)
    return bytes(out)


def _apply_copy(out: bytearray, offset: int, length: int) -> None:
    if offset <= 0 or offset > len(out):
        raise SnappyError(f"invalid copy offset {offset} (output len {len(out)})")
    start = len(out) - offset
    # Copy byte-by-byte: offset < length means the copy overlaps its own
    # just-written output (a repeating pattern), so a bulk slice copy would
    # be wrong — this loop is deliberately per-byte to handle that case
    # correctly.
    for i in range(length):
        out.append(out[start + i])
