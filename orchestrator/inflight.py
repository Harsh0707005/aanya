"""Per-conversation in-flight ask registry.

Tracks how many agent runs are currently executing for each conversation so a
PWA client that lost its SSE stream (iOS suspend, network drop) can re-fetch
``GET /conversations/{id}/messages`` and learn whether work is still going
on server-side. Thread-safe; count-based so overlapping asks on the same
conversation are honest.

The agent work itself already continues after an SSE disconnect (daemon
thread in ``/ask/stream``) — this module only exposes that fact to re-
attaching clients. Never cancels anything.
"""

from __future__ import annotations

import threading

_lock = threading.Lock()
_counts: dict[str, int] = {}


def begin(conversation_id) -> None:
    """Mark a run as in-flight for ``conversation_id`` (no-op if unset)."""
    if conversation_id is None or conversation_id == "":
        return
    key = str(conversation_id)
    with _lock:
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
        else:
            _counts[key] = n


def is_processing(conversation_id) -> bool:
    if conversation_id is None or conversation_id == "":
        return False
    with _lock:
        return _counts.get(str(conversation_id), 0) > 0


def reset_for_tests() -> None:
    """Clear all counts — tests only."""
    with _lock:
        _counts.clear()
