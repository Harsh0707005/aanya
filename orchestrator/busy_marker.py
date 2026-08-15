"""Cross-process "is aanya currently doing something real" signal.

The auto-reloader (`reloader.py`) runs as a SEPARATE process supervising the
real agent as a child, so it has no direct visibility into the child's
in-memory state — a background task still running, a foreground turn still
mid-`core.run()`. This module is the bridge: the agent process increments a
counter for the duration of every `core.run()` call (the foreground manager
turn AND every background worker, since both go through the same function),
and writes it to a small file the reloader can cheaply check before it
restarts anything.

Real incident this exists for: `cursor_agent` was actively mid-edit on a file
as part of a background task when an unrelated code change elsewhere
triggered a restart. The whole process was killed instantly — losing that
task AND a second, unrelated task (an SSH tunnel setup) that happened to be
running at the same moment. Restarting is still necessary — that is the whole
point of the auto-reloader — it should just wait for genuinely busy work to
finish first instead of killing it out from under itself.

Best-effort throughout: a marker write/read failure must never affect the
real run it's reporting on, or block a restart forever.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

MARKER_PATH = Path.home() / ".aanya" / "reload_busy.json"

_lock = threading.Lock()
_count = 0
_claimed_pid: int | None = None


def _write() -> None:
    try:
        MARKER_PATH.parent.mkdir(parents=True, exist_ok=True)
        data = {"pid": os.getpid(), "count": _count, "updated_at": time.time()}
        tmp = MARKER_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(MARKER_PATH)  # atomic on POSIX — the reader never sees a half-written file
    except OSError:
        pass


def enter() -> None:
    """Call at the start of a unit of real work (a `core.run()` call).

    Self-claims the marker for the CURRENT pid on first use in this process,
    so a marker left behind by a previous process that crashed or was
    force-killed without cleanup can never be mistaken for this process being
    busy — a fresh process always starts its own count at zero.
    """
    global _count, _claimed_pid
    with _lock:
        pid = os.getpid()
        if _claimed_pid != pid:
            _count = 0
            _claimed_pid = pid
        _count += 1
        _write()


def leave() -> None:
    """Call when that unit of work ends — ALWAYS via try/finally, so a
    raised exception can't leave the count stuck above zero forever."""
    global _count
    with _lock:
        _count = max(0, _count - 1)
        _write()


class busy:
    """Context manager form of enter()/leave()."""

    def __enter__(self) -> "busy":
        enter()
        return self

    def __exit__(self, *exc_info) -> bool:
        leave()
        return False


def read(expected_pid: int | None = None) -> tuple[int | None, int]:
    """Reader side, used by the reloader (a DIFFERENT process). Returns
    (pid, count). Returns (None, 0) — treated as "not busy" — if the marker
    is missing, unreadable, or (when `expected_pid` is given) belongs to a
    different pid than the child currently being supervised, so a stale or
    foreign marker can never block a restart indefinitely."""
    try:
        data = json.loads(MARKER_PATH.read_text())
        pid = data.get("pid")
        count = int(data.get("count", 0))
    except (OSError, ValueError, TypeError):
        return None, 0
    if expected_pid is not None and pid != expected_pid:
        return None, 0
    return pid, max(0, count)
