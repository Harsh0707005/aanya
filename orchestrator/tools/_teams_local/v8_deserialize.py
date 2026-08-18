"""Best-effort decoder for Blink's SerializedScriptValue / V8 ValueSerializer
wire format, as stored in Chromium IndexedDB object-store values.

Format: `0xFF + varint(version) + <tagged values...>`. Tag bytes are
ASCII characters that have been stable across Chromium versions for years
(see v8/src/objects/value-serializer.cc's `SerializationTag` enum). This
covers the primitives/collections most likely to hold real message data
(strings, numbers, booleans, dates, objects, arrays, object references) and
deliberately does NOT attempt Blink's Blob/File/CryptoKey/ArrayBuffer host
object encodings — those are unrelated to message text and are simply
skipped by bailing the whole record out to the raw string-scan fallback
(see string_fallback.py), which is what actually carries most real message
recovery per this project's design.
"""

from __future__ import annotations

import struct

from .varint import decode_varint

TAG_VERSION = 0xFF
TAG_PADDING = 0x00
# Blink's SerializedScriptValue wraps the "real" V8 ValueSerializer stream
# in its own envelope: kVersionTag+version, then (when the value has any
# transferred blobs/ArrayBuffers) kTrailerOffsetTag + 8-byte trailer offset
# + 4-byte trailer size (raw native/little-endian bytes, not a varint —
# confirmed empirically against real Teams IndexedDB records), THEN a
# second kVersionTag+version marking the start of the actual V8 stream.
# Discovered empirically (not from a spec doc) by decoding real records —
# see teams_local's own project notes.
TAG_TRAILER_OFFSET = 0xFE
_TRAILER_PAYLOAD_SIZE = 12  # 8-byte offset + 4-byte size, raw bytes

T_UNDEFINED = ord("_")
T_NULL = ord("0")
T_TRUE = ord("T")
T_FALSE = ord("F")
T_INT32 = ord("I")
T_UINT32 = ord("U")
T_DOUBLE = ord("N")
T_UTF8_STRING = ord("S")
T_ONE_BYTE_STRING = ord('"')
T_TWO_BYTE_STRING = ord("c")
T_OBJECT_REFERENCE = ord("^")
T_BEGIN_JS_OBJECT = ord("o")
T_END_JS_OBJECT = ord("{")
T_BEGIN_SPARSE_ARRAY = ord("a")
T_END_SPARSE_ARRAY = ord("@")
T_BEGIN_DENSE_ARRAY = ord("A")
T_END_DENSE_ARRAY = ord("$")
T_DATE = ord("D")
T_TRUE_OBJECT = ord("y")
T_FALSE_OBJECT = ord("x")
T_NUMBER_OBJECT = ord("n")
T_STRING_OBJECT = ord("s")
T_BEGIN_JS_MAP = ord(";")
T_END_JS_MAP = ord(":")
T_BEGIN_JS_SET = ord("'")
T_END_JS_SET = ord(",")

# Host-object-ish tags we deliberately don't decode the payload of — hitting
# one of these aborts the whole top-level record (caller falls back).
_UNSUPPORTED_TAGS = {
    ord("B"),  # ArrayBuffer
    ord("V"),  # ArrayBufferView
    ord("u"),  # SharedArrayBuffer
    ord("\\"),  # HostObject
    ord("Z"),  # BigInt
    ord("z"),  # BigIntObject
    ord("R"),  # RegExp
    ord("r"),  # Error
    ord("p"),  # SharedObject
    ord("~"),  # ResizableArrayBuffer
    ord("t"),  # ArrayBufferTransfer
}


class V8DecodeError(Exception):
    pass


class _ObjectRef:
    """Placeholder for a back-reference to an earlier object in the
    serialization stream — we don't resolve the DAG, just record the id."""

    def __init__(self, ref_id: int):
        self.ref_id = ref_id

    def __repr__(self):
        return f"<ref#{self.ref_id}>"


class _Reader:
    def __init__(self, buf: bytes):
        self.buf = buf
        self.pos = 0

    def eof(self) -> bool:
        return self.pos >= len(self.buf)

    def read_byte(self) -> int:
        if self.pos >= len(self.buf):
            raise V8DecodeError("unexpected end of stream")
        b = self.buf[self.pos]
        self.pos += 1
        return b

    def peek_byte(self) -> int:
        if self.pos >= len(self.buf):
            raise V8DecodeError("unexpected end of stream")
        return self.buf[self.pos]

    def read_varint(self) -> int:
        value, new_pos = decode_varint(self.buf, self.pos)
        self.pos = new_pos
        return value

    def read_bytes(self, n: int) -> bytes:
        if self.pos + n > len(self.buf):
            raise V8DecodeError("unexpected end of stream (need more bytes)")
        out = self.buf[self.pos : self.pos + n]
        self.pos += n
        return out

    def read_double(self) -> float:
        raw = self.read_bytes(8)
        return struct.unpack("<d", raw)[0]


def _read_tag_skipping_padding(r: _Reader) -> int:
    tag = r.read_byte()
    while tag == TAG_PADDING:
        tag = r.read_byte()
    return tag


def _zigzag_decode(n: int) -> int:
    return (n >> 1) ^ -(n & 1)


def _read_value(r: _Reader, depth: int = 0) -> object:
    if depth > 64:
        raise V8DecodeError("nesting too deep — probably a misparse")
    tag = _read_tag_skipping_padding(r)

    if tag == T_UNDEFINED:
        return None
    if tag == T_NULL:
        return None
    if tag == T_TRUE or tag == T_TRUE_OBJECT:
        return True
    if tag == T_FALSE or tag == T_FALSE_OBJECT:
        return False
    if tag == T_INT32:
        return _zigzag_decode(r.read_varint())
    if tag == T_UINT32:
        return r.read_varint()
    if tag == T_DOUBLE or tag == T_NUMBER_OBJECT:
        return r.read_double()
    if tag == T_UTF8_STRING:
        n = r.read_varint()
        return r.read_bytes(n).decode("utf-8", errors="replace")
    if tag == T_ONE_BYTE_STRING or tag == T_STRING_OBJECT:
        n = r.read_varint()
        return r.read_bytes(n).decode("latin-1", errors="replace")
    if tag == T_TWO_BYTE_STRING:
        n = r.read_varint()
        raw = r.read_bytes(n)
        if len(raw) % 2:
            raw = raw[:-1]
        return raw.decode("utf-16-le", errors="replace")
    if tag == T_DATE:
        return r.read_double()
    if tag == T_OBJECT_REFERENCE:
        return _ObjectRef(r.read_varint())
    if tag == T_BEGIN_JS_OBJECT:
        return _read_object(r, depth)
    if tag == T_BEGIN_DENSE_ARRAY:
        return _read_dense_array(r, depth)
    if tag == T_BEGIN_SPARSE_ARRAY:
        return _read_sparse_array(r, depth)
    if tag == T_BEGIN_JS_MAP:
        return _read_map(r, depth)
    if tag == T_BEGIN_JS_SET:
        return _read_set(r, depth)
    if tag in _UNSUPPORTED_TAGS:
        raise V8DecodeError(f"unsupported tag {chr(tag)!r} — not decoding host objects")
    raise V8DecodeError(f"unknown V8 serialization tag {tag!r} ({chr(tag) if 32 <= tag < 127 else '?'})")


def _read_object(r: _Reader, depth: int) -> dict:
    obj: dict = {}
    while True:
        if r.peek_byte() == T_END_JS_OBJECT:
            r.read_byte()
            r.read_varint()  # trailing property count
            return obj
        key = _read_value(r, depth + 1)
        val = _read_value(r, depth + 1)
        obj[_key_to_str(key)] = val


def _read_dense_array(r: _Reader, depth: int) -> list:
    length = r.read_varint()
    if length > 1_000_000:
        raise V8DecodeError("implausible array length — probably a misparse")
    elements = [_read_value(r, depth + 1) for _ in range(length)]
    extra: dict = {}
    while True:
        if r.peek_byte() == T_END_DENSE_ARRAY:
            r.read_byte()
            r.read_varint()  # properties_written
            r.read_varint()  # length (duplicate, for verification)
            break
        key = _read_value(r, depth + 1)
        val = _read_value(r, depth + 1)
        extra[_key_to_str(key)] = val
    if extra:
        return {"__array__": elements, "__extra_props__": extra}
    return elements


def _read_sparse_array(r: _Reader, depth: int) -> dict:
    _declared_length = r.read_varint()  # pre-declared logical array length
    props: dict = {}
    while True:
        if r.peek_byte() == T_END_SPARSE_ARRAY:
            r.read_byte()
            r.read_varint()  # properties_written
            r.read_varint()  # length
            break
        key = _read_value(r, depth + 1)
        val = _read_value(r, depth + 1)
        props[_key_to_str(key)] = val
    return props


def _read_map(r: _Reader, depth: int) -> dict:
    out: dict = {}
    while True:
        if r.peek_byte() == T_END_JS_MAP:
            r.read_byte()
            r.read_varint()
            break
        key = _read_value(r, depth + 1)
        val = _read_value(r, depth + 1)
        out[_key_to_str(key)] = val
    return out


def _read_set(r: _Reader, depth: int) -> list:
    out = []
    while True:
        if r.peek_byte() == T_END_JS_SET:
            r.read_byte()
            r.read_varint()
            break
        out.append(_read_value(r, depth + 1))
    return out


def _key_to_str(key: object) -> object:
    # Object keys decode as strings/numbers already; leave as-is except
    # wrap anything unhashable-as-a-dict-key.
    if isinstance(key, (str, int, float, bool)) or key is None:
        return key
    return repr(key)


def _consume_envelope(r: _Reader) -> None:
    """Consume Blink's outer SerializedScriptValue envelope: a version tag,
    optionally followed by a trailer-offset tag (present when the value has
    transferred blobs/buffers) and then a SECOND version tag marking the
    start of the real V8 stream. Leaves `r` positioned at the first real
    value tag."""
    tag = r.read_byte()
    if tag != TAG_VERSION:
        raise V8DecodeError(f"expected version tag 0xFF, got {tag:#x}")
    r.read_varint()  # envelope version
    if not r.eof() and r.peek_byte() == TAG_TRAILER_OFFSET:
        r.read_byte()
        r.read_bytes(_TRAILER_PAYLOAD_SIZE)
        tag2 = r.read_byte()
        if tag2 != TAG_VERSION:
            raise V8DecodeError(f"expected inner version tag 0xFF after trailer, got {tag2:#x}")
        r.read_varint()  # inner (real) V8 stream version


def decode_v8(buf: bytes) -> object:
    """Decode a full Blink-wrapped V8 ValueSerializer buffer (starting at
    the 0xFF version tag) into a plain Python value. Raises V8DecodeError
    (or lets a lower-level error surface) on anything not understood —
    callers should catch broadly and fall back to string extraction."""
    r = _Reader(buf)
    _consume_envelope(r)
    return _read_value(r)
