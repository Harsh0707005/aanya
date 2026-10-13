"""Decide when another Cursor / Claude Code agent may start.

There is no fixed number. A new coding agent starts when the machine has room
for it right now (see orchestrator/capacity.py: load per core and free memory,
counting agents started in the last few seconds); otherwise it waits, and is
re-checked every half second as load changes. The first agent always starts.

This replaced a default hard limit of 1, under which every code task queued
behind whichever agent was running (runs of 2-2.5 hours were mostly waiting)
while holding its background-worker slot, so unrelated tasks queued too.

An explicit ceiling is still possible: `AANYA_CODING_CONCURRENCY` at process
start, or `set_limit(n)` / `POST /settings/coding-concurrency` at runtime.
`set_limit(0)` (or None) goes back to capacity-only.
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator

from . import capacity


class CodingSlotCancelled(Exception):
    """Raised when ``cancel_event`` fires while waiting for a coding slot."""


_ENV_VAR = "AANYA_CODING_CONCURRENCY"
_POLL_SECONDS = 0.5
_WAIT_NOTE_EVERY = 60.0

_cond = threading.Condition()
_limit: int | None = None  # None = no ceiling; capacity decides
_active = 0
_queued = 0
_limit_initialized = False
_last_reason = ""


def _read_env_limit() -> int | None:
    raw = os.environ.get(_ENV_VAR, "").strip()
    if not raw:
        return None
    try:
        n = int(raw)
    except ValueError:
        return None
    return n if n > 0 else None


def _ensure_limit_initialized() -> None:
    global _limit, _limit_initialized
    if _limit_initialized:
        return
    _limit = _read_env_limit()
    _limit_initialized = True


def get_limit() -> int | None:
    """The explicit ceiling, or None when only capacity decides."""
    with _cond:
        _ensure_limit_initialized()
        return _limit


def set_limit(new_limit: int | None) -> int | None:
    """Set an explicit ceiling (>=1), or 0/None to remove it. Wakes waiters."""
    global _limit, _limit_initialized
    applied = int(new_limit) if new_limit else 0
    with _cond:
        _limit = applied if applied > 0 else None
        _limit_initialized = True
        _cond.notify_all()
        return _limit


def get_status() -> dict:
    with _cond:
        _ensure_limit_initialized()
        out = {
            "mode": "capacity" if _limit is None else "capacity+ceiling",
            "limit": _limit,
            "active": _active,
            "queued": _queued,
            "waiting_because": _last_reason if _queued else "",
        }
    try:
        out["capacity"] = capacity.status()
    except Exception:
        pass
    return out


def _admit_locked() -> tuple[bool, str]:
    if _limit is not None and _active >= _limit:
        return False, f"{_active} coding agents running (ceiling {_limit})"
    return capacity.check("coding", _active)


@contextmanager
def acquire_coding_slot(
    tool_name: str,
    prompt: str = "",
    cancel_event: threading.Event | None = None,
    on_wait: Callable[[str, float], None] | None = None,
) -> Iterator[None]:
    """Block until the machine can take another coding agent, then hold it.

    ``on_wait(reason, waited_seconds)`` is called when the agent first has to
    wait and then about once a minute, so the wait is visible instead of
    looking like a hung agent. If ``cancel_event`` is set while waiting,
    raises ``CodingSlotCancelled`` without starting.
    """
    global _active, _queued, _last_reason
    _ = (tool_name, prompt)
    started = time.monotonic()
    next_note = 0.0

    with _cond:
        _ensure_limit_initialized()
        _queued += 1
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise CodingSlotCancelled()
                ok, reason = _admit_locked()
                if ok:
                    _active += 1
                    capacity.reserve("coding")
                    break
                _last_reason = reason
                waited = time.monotonic() - started
                if on_wait is not None and waited >= next_note:
                    next_note = waited + _WAIT_NOTE_EVERY
                    _cond.release()
                    try:
                        on_wait(reason, waited)
                    except Exception:
                        pass
                    finally:
                        _cond.acquire()
                    continue
                _cond.wait(timeout=_POLL_SECONDS)
        finally:
            _queued -= 1

    try:
        yield
    finally:
        with _cond:
            _active = max(0, _active - 1)
            capacity.release("coding")
            _cond.notify_all()


def _reset_for_tests() -> None:
    """Restore module state between tests. Not for production use."""
    global _limit, _active, _queued, _limit_initialized, _last_reason
    with _cond:
        _limit = None
        _active = 0
        _queued = 0
        _limit_initialized = False
        _last_reason = ""
        _cond.notify_all()


def wait_reporter(label: str) -> Callable[[str, float], None]:
    """An ``on_wait`` that shows the wait on the terminal and on the task.

    Without it a queued agent looked exactly like a running one ("using
    cursor agent..."), so a two-hour wait read as a hung agent.
    """

    def _report(reason: str, waited: float) -> None:
        mins = int(waited // 60)
        when = "" if waited < 60 else f" ({mins} min so far)"
        msg = f"waiting for room to start {label}: {reason}{when}"
        try:
            from . import ui

            ui.write_line(ui.sub_status_line(ui.current_label(), msg))
        except Exception:
            pass
        try:
            from .tasks import progress, runner

            task_id = progress.current_task_id()
            if task_id:
                runner.registry().add_activity(task_id, msg)
        except Exception:
            pass

    return _report
