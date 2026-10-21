"""Per-conversation in-flight ask registry.

Tracks how many agent runs are currently executing for each conversation so a
client (the desktop app) that lost its SSE stream (iOS suspend, network drop) can re-fetch
``GET /conversations/{id}/messages`` and learn whether work is still going
on server-side. Thread-safe; count-based so overlapping asks on the same
conversation are honest.

The agent work itself already continues after an SSE disconnect (daemon
thread in ``/ask/stream``) — this module only exposes that fact to re-
attaching clients. Never cancels anything.

A leaked ``begin`` without a matching ``end`` (process crash mid-finally,
killed thread, etc.) would otherwise leave ``processing: true`` forever on
``GET /conversations/{id}/messages``. Entries older than ``_STALE_AFTER_S``
are therefore treated as not-processing and dropped on read.
"""

from __future__ import annotations

import threading
import time

_lock = threading.Lock()
_counts: dict[str, int] = {}
# Earliest still-open begin() for each conversation — used only for the
# stale-age-out below. Cleared when the count hits zero.
_started_at: dict[str, float] = {}

# An /ask turn that genuinely runs for hours is rare; past this we assume the
# matching end() was lost and stop advertising processing=true.
_STALE_AFTER_S = 45 * 60


def begin(conversation_id) -> None:
    """Mark a run as in-flight for ``conversation_id`` (no-op if unset)."""
    if conversation_id is None or conversation_id == "":
        return
    key = str(conversation_id)
    with _lock:
        if _counts.get(key, 0) <= 0:
            _started_at[key] = time.monotonic()
        _counts[key] = _counts.get(key, 0) + 1


def end(conversation_id) -> None:
    """Mark a run finished; drop the key when the count hits zero."""
    if conversation_id is None or conversation_id == "":
        return
    key = str(conversation_id)
    with _lock:
        n = _counts.get(key, 0) - 1
        if n <= 0:
            _counts.pop(key, None)
            _started_at.pop(key, None)
        else:
            _counts[key] = n


def is_processing(conversation_id) -> bool:
    if conversation_id is None or conversation_id == "":
        return False
    key = str(conversation_id)
    with _lock:
        n = _counts.get(key, 0)
        if n <= 0:
            return False
        started = _started_at.get(key)
        if started is not None and (time.monotonic() - started) > _STALE_AFTER_S:
            _counts.pop(key, None)
            _started_at.pop(key, None)
            return False
        return True


def reset_for_tests() -> None:
    """Clear all counts — tests only."""
    with _lock:
        _counts.clear()
        _started_at.clear()
