"""Give every memory saved during a turn that turn's exchange as its source.

A memory saved mid-turn (the `remember` tool, a contacts import, WhatsApp tone
analysis) can't know its exchange id: the exchange is only logged when the
turn ends. Without a source, the Memory screen can't say where a memory came
from, and 519 memories made after 2026-10-04 had none.

core.run opens a turn with ``begin()``; store.insert_memory calls ``note()``
for each memory it saves without a source; core.run calls ``attach()`` with
the exchange id once the turn is logged. Thread-safe within a turn: tool calls
run in copied contexts, which share this turn's list.
"""

from __future__ import annotations

import contextvars
import threading

_pending: contextvars.ContextVar[list | None] = contextvars.ContextVar("memory_provenance", default=None)
_lock = threading.Lock()


def begin() -> contextvars.Token:
    return _pending.set([])


def end(token: contextvars.Token) -> None:
    try:
        _pending.reset(token)
    except ValueError:
        # Reset from another context (shouldn't happen); just stop tracking.
        _pending.set(None)


def note(memory_id: int | None) -> None:
    ids = _pending.get()
    if ids is None or memory_id is None:
        return
    with _lock:
        ids.append(int(memory_id))


def take() -> list[int]:
    """The memory ids saved so far this turn, clearing them."""
    ids = _pending.get()
    if not ids:
        return []
    with _lock:
        out = list(ids)
        ids.clear()
    return out


def attach(exchange_id: int | None) -> None:
    """Record ``exchange_id`` as the source of the memories saved this turn."""
    if exchange_id is None:
        return
    ids = take()
    if ids:
        from . import store

        store.set_memory_sources(ids, exchange_id)
