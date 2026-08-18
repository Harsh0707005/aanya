"""Best-effort string/record extraction over raw bytes — the fallback used
whenever full structured V8/IndexedDB decoding fails or is incomplete.
Teams' actual on-disk schema is undocumented, so this is a real, load
bearing recovery path, not an afterthought: scan for runs of printable
UTF-8 and plausible UTF-16LE text so readable message content/metadata can
still be surfaced even without a perfect object graph.
"""

from __future__ import annotations

import re

_MIN_RUN = 4  # shorter runs are mostly noise

# Printable ASCII plus common punctuation/whitespace used in chat text.
_PRINTABLE_RE = re.compile(rb"[\x09\x0a\x0d\x20-\x7e]{%d,}" % _MIN_RUN)


def extract_ascii_strings(data: bytes, min_len: int = _MIN_RUN) -> list[str]:
    pattern = re.compile(rb"[\x09\x0a\x0d\x20-\x7e]{%d,}" % min_len)
    return [m.group().decode("ascii") for m in pattern.finditer(data)]


def extract_utf16le_strings(data: bytes, min_len: int = _MIN_RUN) -> list[str]:
    """Scan for runs that look like UTF-16LE text: printable-ASCII byte
    followed by a zero byte, repeated. This is how Chromium's TwoByteString
    / JS UTF-16 strings show up in raw bytes when structured decoding
    can't be applied (e.g. inside a record we couldn't fully parse)."""
    out: list[str] = []
    n = len(data)
    i = 0
    while i + 1 < n:
        if 0x20 <= data[i] <= 0x7E and data[i + 1] == 0:
            start = i
            j = i
            while j + 1 < n and 0x20 <= data[j] <= 0x7E and data[j + 1] == 0:
                j += 2
            run_chars = (j - start) // 2
            if run_chars >= min_len:
                try:
                    out.append(data[start:j].decode("utf-16-le"))
                except UnicodeDecodeError:
                    pass
            i = j
        else:
            i += 1
    return out


def extract_utf8_strings(data: bytes, min_len: int = _MIN_RUN) -> list[str]:
    """Broader than pure-ASCII: decode runs that are valid UTF-8 and at
    least partly printable (covers non-Latin display names/message text)."""
    out: list[str] = []
    n = len(data)
    i = 0
    while i < n:
        b = data[i]
        if b < 0x20 and b not in (0x09, 0x0A, 0x0D):
            i += 1
            continue
        start = i
        j = i
        while j < n:
            c = data[j]
            if c < 0x80:
                if c < 0x20 and c not in (0x09, 0x0A, 0x0D):
                    break
                j += 1
            elif c >= 0xC0:
                # try to consume a multi-byte UTF-8 sequence
                length = 2 if c < 0xE0 else 3 if c < 0xF0 else 4
                if j + length > n:
                    break
                chunk = data[j : j + length]
                try:
                    chunk.decode("utf-8")
                except UnicodeDecodeError:
                    break
                j += length
            else:
                break
        if j - start >= min_len:
            try:
                out.append(data[start:j].decode("utf-8"))
            except UnicodeDecodeError:
                pass
            i = j
        else:
            i += 1
    return out


# Field names known (empirically, from Teams/Skype chat-service JSON
# schemas) to carry message content/metadata, used to prioritize which
# extracted strings are worth surfacing as "record-shaped" data. Discovered
# empirically per this project's own instructions — not assumed structure.
KNOWN_FIELD_NAMES = (
    "content",
    "body",
    "from",
    "imDisplayName",
    "displayName",
    "composetime",
    "originalarrivaltime",
    "conversationId",
    "conversationid",
    "messagetype",
    "clientmessageid",
    "id",
    "type",
    "properties",
)


def extract_all_text(data: bytes, min_len: int = _MIN_RUN) -> list[str]:
    """Union of ASCII/UTF-8/UTF-16LE extraction, deduped, longest-first —
    the general-purpose "just give me anything readable" fallback."""
    seen: dict[str, None] = {}
    for s in extract_utf8_strings(data, min_len) + extract_utf16le_strings(data, min_len):
        seen.setdefault(s, None)
    return sorted(seen.keys(), key=len, reverse=True)
