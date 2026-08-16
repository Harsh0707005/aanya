"""Limit how many Cursor / Claude Code agents run at once.

Coding agents are heavy (their own LLM + workspace mutations). Without a
cap, several background tasks can each spawn one and thrash the machine.
This module is the shared gate: both `cursor_agent` and `claude_code` acquire
a slot before spawning, and release it when done.

Default limit is 1 (serial). Override at process start with
`AANYA_CODING_CONCURRENCY`, or at runtime via `set_limit` / the
`/settings/coding-concurrency` endpoints.
"""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from typing import Iterator


class CodingSlotCancelled(Exception):
    """Raised when ``cancel_event`` fires while waiting for a coding slot."""


_DEFAULT_LIMIT = 1
_ENV_VAR = "AANYA_CODING_CONCURRENCY"

_cond = threading.Condition()
_limit = _DEFAULT_LIMIT
_active = 0
_queued = 0
_limit_initialized = False


def _read_env_limit() -> int:
    raw = os.environ.get(_ENV_VAR, "").strip()
    if not raw:
        return _DEFAULT_LIMIT
    try:
        return max(1, int(raw))
    except ValueError:
        return _DEFAULT_LIMIT


def _ensure_limit_initialized() -> None:
    global _limit, _limit_initialized
    if _limit_initialized:
        return
    _limit = _read_env_limit()
    _limit_initialized = True


def get_limit() -> int:
    with _cond:
        _ensure_limit_initialized()
        return _limit


def set_limit(new_limit: int) -> int:
    """Set the concurrency limit. Returns the applied value (at least 1).

    Increasing the limit wakes waiters that can now proceed.
    """
    global _limit, _limit_initialized
    applied = max(1, int(new_limit))
    with _cond:
        _limit = applied
        _limit_initialized = True
        _cond.notify_all()
    return applied


def get_status() -> dict:
    with _cond:
        _ensure_limit_initialized()
        return {
            "limit": _limit,
            "active": _active,
            "queued": _queued,
        }


@contextmanager
def acquire_coding_slot(
    tool_name: str,
    prompt: str = "",
    cancel_event: threading.Event | None = None,
) -> Iterator[None]:
    """Block until a coding-agent slot is free, then hold it for the body.

    If ``cancel_event`` is set while queued, raises ``CodingSlotCancelled``
    without ever taking a slot. Cancellation after acquisition is the caller's
    responsibility (the coding tools already watch ``cancel_event`` mid-run);
    the slot is still released in ``finally``.
    """
    global _active, _queued
    # tool_name / prompt are accepted for call-site clarity and future
    # status detail; counts alone are enough for get_status today.
    _ = (tool_name, prompt)

    with _cond:
        _ensure_limit_initialized()
        _queued += 1
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise CodingSlotCancelled()
                if _active < _limit:
                    _active += 1
                    break
                _cond.wait(timeout=0.25)
        finally:
            _queued -= 1

    try:
        yield
    finally:
        with _cond:
            _active = max(0, _active - 1)
            _cond.notify_all()


def _reset_for_tests() -> None:
    """Restore module state between tests. Not for production use."""
    global _limit, _active, _queued, _limit_initialized
    with _cond:
        _limit = _DEFAULT_LIMIT
        _active = 0
        _queued = 0
        _limit_initialized = False
        _cond.notify_all()
