"""A tiny publish/subscribe bus for what the voice loop is currently doing.

Every phase the loop moves through was already being signalled — but only ever
by printing to stderr, so the terminal was the one and only possible renderer.
This bus turns those moments into events that any number of renderers can
subscribe to, which is what lets a floating on-screen HUD exist WITHOUT
replacing or disturbing the terminal output.

Design constraints, in priority order:

1. **Never break the voice loop.** A subscriber that raises, blocks briefly, or
   is simply absent must have zero effect on hearing and answering. Every
   publish is wrapped; a failing subscriber is reported once and dropped.
2. **Zero cost when nothing is listening.** With no subscribers, publish() is a
   list check and a return — the CLI-only path stays exactly as it was.
3. **No UI concepts here.** This module knows nothing about AppKit, windows, or
   terminals; it just describes what's happening. That's what keeps the HUD
   removable and the bus reusable (a future web/remote client can subscribe to
   the same events).

Event kinds (payload keys in brackets):
    state       [phase]  — 'idle' | 'listening' | 'capturing' | 'processing'
                           | 'speaking' | 'muted' | 'keyboard'
    level       [rms]    — mic loudness for the live waveform, ~33x/second
    transcript  [text]   — what was actually heard, once transcribed
    tool        [name]   — a tool call is starting
    answer      [text]   — the final reply
    notice      [text]   — a short transient message (discarded, error, …)
    task        [kind, title, detail] — background task lifecycle
"""

import sys
import threading
from typing import Callable

Subscriber = Callable[[str, dict], None]

_subscribers: list[Subscriber] = []
_lock = threading.Lock()


def subscribe(fn: Subscriber) -> None:
    """Register a renderer. Called from the main thread at startup."""
    with _lock:
        if fn not in _subscribers:
            _subscribers.append(fn)


def unsubscribe(fn: Subscriber) -> None:
    with _lock:
        if fn in _subscribers:
            _subscribers.remove(fn)


def has_subscribers() -> bool:
    return bool(_subscribers)


def publish(kind: str, **data) -> None:
    """Fan an event out to every renderer. Safe to call from any thread, and
    from hot paths (the mic loop publishes a level ~33x/second).

    A subscriber that raises is removed rather than retried — a broken renderer
    must not spam the console or slow the loop down on every audio block.
    """
    if not _subscribers:
        return
    with _lock:
        current = list(_subscribers)
    for fn in current:
        try:
            fn(kind, data)
        except Exception as exc:
            print(f"[voice] dropping event subscriber after error: {exc}", file=sys.stderr, flush=True)
            unsubscribe(fn)
