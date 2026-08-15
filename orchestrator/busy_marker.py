"""Cross-process "is aanya currently doing something real" signal.

The auto-reloader (`reloader.py`) runs as a SEPARATE process supervising the
real agent as a child, so it has no direct visibility into the child's
in-memory state — a background task still running, a foreground turn still
mid-`core.run()`. This module is the bridge: the agent process increments a
counter for the duration of every `core.run()` call (the foreground manager
turn AND every background worker, since both go through the same function),
and writes it to a small per-process file the reloader can cheaply check
before it restarts anything.

Real incident this exists for: `cursor_agent` was actively mid-edit on a file
as part of a background task when an unrelated code change elsewhere
triggered a restart. The whole process was killed instantly — losing that
task AND a second, unrelated task (an SSH tunnel setup) that happened to be
running at the same moment. Restarting is still necessary — that is the whole
point of the auto-reloader — it should just wait for genuinely busy work to
finish first instead of killing it out from under itself.

**Why the marker is per-PID, not one shared file** — found from a second
live failure of the first version, which used one fixed path
(`~/.aanya/reload_busy.json`) for every process. This machine can easily have
more than one `core.run()`-calling process alive at once: a one-shot `aanya
"..."` CLI call, `aanya-chat`, a standalone `aanya-scheduler`, or (as
happened here) manual test/debug invocations run alongside a live
`aanya-voice` session. Every one of them wrote to the SAME file, so whichever
process happened to write LAST — even briefly, even for an unrelated call —
silently overwrote what the supervised child had reported. The pid field was
meant to catch this, but treating "the file's pid doesn't match the child I'm
watching" as "not busy" was backwards: a mismatch means the signal for THIS
child is simply unreadable right now, not that it's idle. The reloader then
restarted mid-task despite the real child still being genuinely busy.

Scoping the file by pid (`~/.aanya/reload_busy.<pid>.json`) removes the
ambiguity by removing the shared resource entirely — there is nothing left
for a different process to clobber.

Best-effort throughout: a marker write/read failure must never affect the
real run it's reporting on, or block a restart forever.
"""

from __future__ import annotations

import atexit
import json
import os
import threading
import time
from pathlib import Path

MARKER_DIR = Path.home() / ".aanya"

# Swept opportunistically (once per process, on first use) rather than on a
# schedule — cheap, and avoids needing a separate cleanup process. Only
# matters for a process that was SIGKILLed and never got to run its own
# atexit cleanup; a normal exit removes its own file immediately.
_STALE_SWEEP_AGE_S = 86400.0  # 24h

_lock = threading.Lock()
_count = 0
_swept = False


def _marker_path(pid: int | None = None) -> Path:
    return MARKER_DIR / f"reload_busy.{pid if pid is not None else os.getpid()}.json"


def _write() -> None:
    try:
        MARKER_DIR.mkdir(parents=True, exist_ok=True)
        path = _marker_path()
        data = {"pid": os.getpid(), "count": _count, "updated_at": time.time()}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(path)  # atomic on POSIX — a reader never sees a half-written file
    except OSError:
        pass


def _cleanup_own_marker() -> None:
    """Best-effort removal of THIS process's own marker file on normal exit,
    so a healthy shutdown doesn't leave anything for the sweep to find later."""
    try:
        _marker_path().unlink(missing_ok=True)
    except OSError:
        pass


def _sweep_stale() -> None:
    """Opportunistic cleanup of marker files from processes that never got to
    clean up after themselves (e.g. SIGKILLed). Runs at most once per process
    lifetime — cheap, and this is a low-stakes background tidy-up, not
    something that needs to run continuously."""
    global _swept
    if _swept:
        return
    _swept = True
    try:
        cutoff = time.time() - _STALE_SWEEP_AGE_S
        for path in MARKER_DIR.glob("reload_busy.*.json"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue
    except OSError:
        pass


def enter() -> None:
    """Call at the start of a unit of real work (a `core.run()` call)."""
    global _count
    with _lock:
        if _count == 0:
            _sweep_stale()
            atexit.register(_cleanup_own_marker)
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


def read(pid: int) -> int:
    """Reader side, used by the reloader (a DIFFERENT process) for a KNOWN
    child pid — there is no "read whichever one is around" mode, on purpose;
    that ambiguity was the earlier bug. Returns 0 (not busy) if that pid's
    marker is missing, unreadable, or malformed — a process that has never
    called `enter()` yet genuinely isn't busy, so this is unambiguous, not a
    fallback guess."""
    try:
        data = json.loads(_marker_path(pid).read_text())
        return max(0, int(data.get("count", 0)))
    except (OSError, ValueError, TypeError):
        return 0
