"""Decode a single IndexedDB object-store record (key + value) into the
most useful Python representation we can manage: full structured V8/JSON
decoding when possible, degrading gracefully to raw string extraction when
not. Teams' actual on-disk schema (database/object-store names, exact JSON
field names) is undocumented and is discovered empirically from what
actually decodes here — nothing below assumes a fixed schema.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from .indexeddb_keys import KeyPrefix, decode_key_prefix
from .string_fallback import extract_all_text
from .v8_deserialize import V8DecodeError, decode_v8
from .varint import decode_varint


@dataclass
class DecodedRecord:
    key_prefix: KeyPrefix | None
    structured: object | None  # dict/list/str/number if full decode succeeded
    fallback_strings: list[str] = field(default_factory=list)
    decode_ok: bool = False


def _try_decode_v8_value(value: bytes) -> object | None:
    # Variant 1: value IS the V8 envelope directly.
    if value[:1] == b"\xff":
        try:
            return decode_v8(value)
        except Exception:
            pass
    # Variant 2 (per this tool's spec): a leading varint(blink_wrapper_version)
    # precedes the V8 envelope.
    try:
        _wrapper_version, pos = decode_varint(value, 0)
        if value[pos : pos + 1] == b"\xff":
            return decode_v8(value[pos:])
    except Exception:
        pass
    # Variant 3: scan a few plausible offsets for a 0xFF version envelope
    # (defensive — real Chromium's IndexedDBValue wrapper has more fields,
    # e.g. blob-info arrays, than the simplified spec above; scanning a
    # short prefix catches the common "a couple of small header bytes
    # first" shape without pretending to fully model that wrapper).
    for offset in range(0, min(16, len(value))):
        if value[offset] == 0xFF:
            try:
                return decode_v8(value[offset:])
            except Exception:
                continue
    return None


def _maybe_parse_embedded_json(value: object) -> object:
    """Teams/Skype-style payloads often store a field's value as a JSON
    *string* (e.g. a `properties` blob) rather than a nested structured
    object. Recursively try to parse any string that looks like JSON."""
    if isinstance(value, str):
        s = value.strip()
        if s[:1] in "{[" and s[-1:] in "}]":
            try:
                return _maybe_parse_embedded_json(json.loads(s))
            except (ValueError, TypeError):
                return value
        return value
    if isinstance(value, dict):
        return {k: _maybe_parse_embedded_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_maybe_parse_embedded_json(v) for v in value]
    return value


def decode_record(user_key: bytes, value: bytes) -> DecodedRecord:
    key_prefix = decode_key_prefix(user_key)
    structured = None
    decode_ok = False
    try:
        raw = _try_decode_v8_value(value)
        if raw is not None:
            structured = _maybe_parse_embedded_json(raw)
            decode_ok = True
    except V8DecodeError:
        structured = None
    except Exception:
        structured = None

    fallback_strings: list[str] = []
    if not decode_ok:
        fallback_strings = extract_all_text(value, min_len=4)

    return DecodedRecord(
        key_prefix=key_prefix,
        structured=structured,
        fallback_strings=fallback_strings,
        decode_ok=decode_ok,
    )
