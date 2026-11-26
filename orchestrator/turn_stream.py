"""A chat turn delivered over the WebSocket instead of its own HTTP stream.

``POST /ask/start`` starts a turn and returns at once; every event the turn
produces (the same events ``/ask/stream`` sends, built by the same generator,
so the two can never drift) is sent to that person's ``/ws`` connections as

    {"type": "turn", "turn_id": "...", "seq": 7, "event": {...}}

Each turn keeps its events for a while, numbered from 1, so a client whose
socket dropped can ask for what it missed (``turn_resume`` with the last
``seq`` it saw) instead of losing the reply.

In-process, like the task registry and the socket hub (one server process).
"""

from __future__ import annotations

import contextvars
import json
import re
import threading
import time
from typing import Any, Iterator

from . import ws_hub

_TURN_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_KEEP_AFTER_DONE_S = 15 * 60      # a finished turn can still be replayed this long
_MAX_EVENTS = 6000                # one turn's log (a long task tail stays far below this)
_MAX_TURNS = 400

_lock = threading.Lock()
_turns: dict[str, "_Turn"] = {}


class _Turn:
    __slots__ = ("id", "user_id", "conversation_id", "events", "seq", "done", "ended_at", "lock")

    def __init__(self, turn_id: str, user_id: Any, conversation_id: str | None) -> None:
        self.id = turn_id
        self.user_id = user_id
        self.conversation_id = conversation_id
        self.events: list[tuple[int, dict]] = []
        self.seq = 0
        self.done = False
        self.ended_at = 0.0
        self.lock = threading.Lock()


def valid_id(turn_id: str | None) -> bool:
    return bool(turn_id) and bool(_TURN_ID.match(str(turn_id)))


def _prune(now: float) -> None:
    dead = [k for k, t in _turns.items() if t.done and now - t.ended_at > _KEEP_AFTER_DONE_S]
    for k in dead:
        _turns.pop(k, None)
    if len(_turns) > _MAX_TURNS:
        finished = sorted((t for t in _turns.values() if t.done), key=lambda t: t.ended_at)
        for t in finished[: len(_turns) - _MAX_TURNS]:
            _turns.pop(t.id, None)


def _frames(chunks: Iterator[str]) -> Iterator[dict]:
    """The JSON events inside an SSE text stream (comments and blanks skipped)."""
    for chunk in chunks:
        for line in str(chunk).splitlines():
            if not line.startswith("data:"):
                continue
            try:
                event = json.loads(line[5:].strip())
            except Exception:
                continue
            if isinstance(event, dict):
                yield event


def _envelope(turn: _Turn, seq: int, event: dict) -> dict:
    return {"type": "turn", "turn_id": turn.id, "seq": seq,
            "conversation_id": turn.conversation_id, "event": event}


def _emit(turn: _Turn, event: dict) -> None:
    with turn.lock:
        turn.seq += 1
        seq = turn.seq
        if len(turn.events) < _MAX_EVENTS:
            turn.events.append((seq, event))
    ws_hub.send_to_user(turn.user_id, _envelope(turn, seq, event))


class _DeltaBatcher:
    """Reply text arrives a few characters at a time. Sent one socket event
    per fragment it could outrun a slow connection's queue, so fragments that
    arrive within a few hundredths of a second go out as one event. Order is
    kept: anything else flushes the text first."""

    def __init__(self, turn: _Turn, window_s: float = 0.04) -> None:
        self.turn = turn
        self.window_s = window_s
        self.lock = threading.Lock()
        self.buf: list[str] = []
        self.timer: threading.Timer | None = None

    def add(self, text: str) -> None:
        with self.lock:
            self.buf.append(text)
            if self.timer is None:
                self.timer = threading.Timer(self.window_s, self.flush)
                self.timer.daemon = True
                self.timer.start()

    def flush(self) -> None:
        with self.lock:
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
            if not self.buf:
                return
            text = "".join(self.buf)
            self.buf = []
            # Sent while holding the lock so text can never overtake, or be
            # overtaken by, the event that follows it.
            _emit(self.turn, {"type": "reply_delta", "text": text})

    def event(self, event: dict) -> None:
        if event.get("type") == "reply_delta" and isinstance(event.get("text"), str):
            self.add(event["text"])
            return
        self.flush()
        with self.lock:
            _emit(self.turn, event)


def reserve(turn_id: str, user_id: Any, conversation_id: str | None) -> bool:
    """Claim an id before anything is started for it. False when it is taken.
    Follow with ``run`` (or ``release`` if the turn could not be started)."""
    now = time.time()
    with _lock:
        _prune(now)
        if turn_id in _turns:
            return False
        _turns[turn_id] = _Turn(turn_id, user_id, conversation_id)
    return True


def release(turn_id: str) -> None:
    with _lock:
        _turns.pop(turn_id, None)


def start(turn_id: str, user_id: Any, conversation_id: str | None, chunks: Iterator[str]) -> bool:
    """Claim the id and run the turn. False when that id is already in use."""
    if not reserve(turn_id, user_id, conversation_id):
        return False
    run(turn_id, chunks)
    return True


def run(turn_id: str, chunks: Iterator[str]) -> None:
    """Run ``chunks`` (the /ask/stream generator) for a reserved id in its own
    thread and send its events over the socket."""
    with _lock:
        turn = _turns[turn_id]

    ctx = contextvars.copy_context()   # the caller's identity and device, as the HTTP stream has
    out = _DeltaBatcher(turn)

    def _pump() -> None:
        saw_done = False
        try:
            for event in _frames(chunks):
                if event.get("type") == "done":
                    saw_done = True
                out.event(event)
        except Exception as exc:  # the generator reports its own errors; this is a last resort
            out.event({"type": "error", "error": str(exc)[:300] or "The reply was cut off."})
        finally:
            if not saw_done:
                out.event({"type": "done"})
            out.flush()
            turn.done = True
            turn.ended_at = time.time()

    threading.Thread(target=lambda: ctx.run(_pump), name=f"turn-{turn_id[:8]}", daemon=True).start()


_REPLAY_BATCH = 150   # under a connection's queue size, so a replay is never dropped


def replay(turn_id: str, user_id: Any, after: int) -> dict:
    """What a reconnecting client missed, at most ``_REPLAY_BATCH`` events at
    a time. ``latest`` is the newest event number so far: a client that got
    fewer asks again from where this batch ended. ``{"known": False}`` when
    this server has no such turn for that person (it restarted, or a wrong id)."""
    with _lock:
        turn = _turns.get(str(turn_id))
    if turn is None or not ws_hub._same_user(turn.user_id, user_id):
        return {"known": False, "events": [], "done": True, "latest": 0}
    with turn.lock:
        missed = [(s, e) for s, e in turn.events if s > int(after or 0)][:_REPLAY_BATCH]
        return {"known": True, "events": [_envelope(turn, s, e) for s, e in missed],
                "done": turn.done, "latest": turn.seq}


def reset() -> None:
    with _lock:
        _turns.clear()
