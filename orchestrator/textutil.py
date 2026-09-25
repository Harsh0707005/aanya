"""Small text helpers shared across the orchestrator.

Kept dependency-free and hot-path-cheap: every helper here has a no-op
fast path for the common case (plain text with no special sequences).
"""

from __future__ import annotations

import re

# CSI: ESC [ ... final byte in @-~  (covers \x1b[34m, \x1b[0m, \x1b[2m, …)
# OSC: ESC ] … BEL  or  ESC ] … ESC \\
# Other single-char C0 escapes: ESC followed by @-Z \ - _
# 8-bit C1 CSI: \x9b … final byte in @-~
_ANSI_RE = re.compile(
    r"(?:"
    r"\x1b\[[0-9;?]*[ -/]*[@-~]"  # CSI
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    r"|\x1b[@-_]"  # other single-char C0/Fe escapes (ESC @ … ESC _)
    r"|\x9b[0-9;?]*[ -/]*[@-~]"  # 8-bit C1 CSI
    r")"
)

_TEXT_FIELDS = ("text", "message", "current_step")


def strip_ansi(text: str | None) -> str:
    """Remove ANSI / OSC / C1 escape sequences from ``text``.

    Fast path: if there is no ESC (``\\x1b``) and no C1 CSI (``\\x9b``),
    return the string unchanged. Never alters plain text.
    """
    if text is None:
        return ""
    s = text if isinstance(text, str) else str(text)
    if not s:
        return s
    if "\x1b" not in s and "\x9b" not in s:
        return s
    return _ANSI_RE.sub("", s)


def strip_ansi_fields(event: dict, fields: tuple[str, ...] = _TEXT_FIELDS) -> dict:
    """Return a shallow copy of ``event`` with ANSI stripped from text fields.

    Only copies when at least one named field needs cleaning, so the
    common (already-clean) case is a no-op return of the same dict.
    """
    if not event:
        return event
    dirty = False
    cleaned: dict = event
    for key in fields:
        value = event.get(key)
        if not isinstance(value, str):
            continue
        if "\x1b" not in value and "\x9b" not in value:
            continue
        if not dirty:
            cleaned = dict(event)
            dirty = True
        cleaned[key] = strip_ansi(value)
    return cleaned
