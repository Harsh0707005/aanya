"""Mirror live agent activity to remote client streams (the desktop app).

Local surfaces already print status via ``core._status``, ``ui.print_task_event``,
and nested ``↳`` sub-status lines. When aanya-server has listeners — an
``/ask/stream`` session and/or authenticated WebSocket clients — those same
emissions are ALSO forwarded in real time.

Design:
  - Zero cost when nothing is listening — ``publish`` is a list check + return.
  - A broken/slow subscriber must never break the agent loop.
  - Local-mode printing is unchanged: this module only ADDS a fan-out.

SSE sessions are scoped so concurrent ``/ask/stream`` callers don't see each
other's foreground lines. WebSocket clients (the desktop app) receive every event —
they're a single-user persistent connection, not a per-request stream.
Background-task lines are attributed via the per-thread run label
(``ui.current_label``) once the session has noted the task id (on
``dispatch`` / task events).
"""

from __future__ import annotations

import contextvars
import queue
import threading
from contextlib import contextmanager
from typing import Iterator

from .textutil import strip_ansi_fields

_lock = threading.Lock()
_sessions: list["ActivitySession"] = []

# Bound to the /ask/stream that spawned the current work. A ContextVar (not
# thread_id) is what makes start_task attribute the worker to the right
# stream when it runs on a tool-pool thread: core._run_parallel copies this
# context into the pool, so note_task() still finds the session. Matching
# only on thread_id was the live bug — the manager's start_task call landed
# on a different thread, the stream never noted t1, and it closed right
# after the "I've started it" ack, dropping every worker thought/tool line.
_current_session: contextvars.ContextVar["ActivitySession | None"] = contextvars.ContextVar(
    "activity_session", default=None
)


# task id -> the stream whose turn dispatched it (set only by note_task's
# exact paths). Streams that merely discover tasks in their conversation must
# not adopt one a different stream dispatched: a stream stays open for up to
# 45 minutes, and a later message's helpers used to land in an earlier
# message's trace, so one result showed under several messages.
_owner: dict[str, "ActivitySession"] = {}


def claimed_by_other(task_id: str, session: "ActivitySession") -> bool:
    owner = _owner.get(task_id)
    return owner is not None and owner is not session


class ActivitySession:
    """One streaming ``/ask`` — receives activity events until closed."""

    def __init__(self) -> None:
        self.q: queue.Queue = queue.Queue()
        self.task_ids: set[str] = set()
        self._thread: threading.Thread = threading.current_thread()
        self._closed = False
        # Accumulated for persisting a reloadable thought trail on the
        # conversation exchange once the stream ends (see server.ask_stream).
        self.activity_log: list[dict] = []
        self.tasks: dict[str, dict] = {}
        # Task ids that already existed when this stream opened — used to
        # discover tasks THIS request spawned even if note_task missed them.
        self.preexisting_task_ids: set[str] = set()
        # The user this stream belongs to (set by server.ask_stream); only
        # that user's tasks may be adopted into it.
        self.user_id = None
        # The conversation this stream answers (set by server.ask_stream);
        # only tasks of this conversation report into it.
        self.conversation_id = None

    def note_task(self, task_id: str) -> None:
        if task_id:
            self.task_ids.add(task_id)

    def put(self, event: dict) -> None:
        if self._closed:
            return
        try:
            self.q.put(event)
        except Exception:
            pass

    def close(self) -> None:
        """Unblock any waiter and stop accepting further events."""
        self._closed = True
        try:
            self.q.put(None)
        except Exception:
            pass

    def owns_current_thread(self) -> bool:
        """Is this very thread the one answering this stream? The number alone
        is not proof: a stream stays open for up to 45 minutes after its thread
        ended, and the system hands the number to the next one, which may be
        answering somebody else. The thread must still be the same object."""
        return threading.current_thread() is self._thread

    @property
    def thread_id(self) -> int | None:
        return self._thread.ident

    @thread_id.setter
    def thread_id(self, ident: int) -> None:
        """Set by the thread that answers (``session.thread_id = get_ident()``)."""
        current = threading.current_thread()
        self._thread = current if current.ident == ident else next(
            (t for t in threading.enumerate() if t.ident == ident), current)

    def wants(self, label: tuple[str, str] | None) -> bool:
        if label and label[0] in self.task_ids:
            return True
        bound = _current_session.get()
        if bound is not None and not label:
            return bound is self
        return self.owns_current_thread()

    def record_activity(self, event: dict) -> None:
        text = (event.get("text") or "").strip()
        if not text:
            return
        entry: dict = {"text": text}
        if event.get("task_id"):
            entry["task_id"] = event["task_id"]
        if event.get("attachments"):
            entry["attachments"] = event["attachments"]
        self.activity_log.append(entry)
        if len(self.activity_log) > 400:
            self.activity_log = self.activity_log[-400:]

    def record_task(self, event: dict) -> None:
        tid = event.get("task_id")
        if not tid:
            return
        prev = self.tasks.get(tid, {})
        for key in ("task_id", "status", "title", "result", "error"):
            value = event.get(key)
            if value is not None:
                prev[key] = value
        if "id" not in prev:
            prev["id"] = tid
        self.tasks[tid] = prev

    def trace_payload(self) -> dict:
        payload: dict = {
            "activity": list(self.activity_log),
            "tasks": list(self.tasks.values()),
        }
        done = [
            t for t in self.tasks.values()
            if t.get("status") == "done" and t.get("result")
        ]
        if done:
            payload["outcome"] = "\n\n".join(str(t["result"]) for t in done)
        failed = [
            t for t in self.tasks.values()
            if t.get("status") == "failed" and t.get("error")
        ]
        if failed and "outcome" not in payload:
            payload["outcome"] = "\n\n".join(
                f"Task failed: {t.get('error')}" for t in failed
            )
        return payload


def has_subscribers() -> bool:
    """True when an ``/ask/stream`` session is listening.

    WebSocket clients are tracked separately in ``ws_hub`` — this stays
    SSE-only so existing callers (and tests) keep their original meaning.
    """
    with _lock:
        return bool(_sessions)


def _ws_listening() -> bool:
    try:
        from . import ws_hub

        return ws_hub.has_subscribers()
    except Exception:
        return False


def publish(event: dict, *, task_id: str | None = None) -> None:
    """Fan an activity event out to every interested session AND any
    WebSocket clients.

    Safe from any thread. No-op when nothing is streaming.

    ``task_id`` routes to SSE sessions that already noted that background
    task (needed for task-lifecycle banners, which fire on the worker
    thread before ``ui.set_run_label`` runs). Otherwise routing uses the
    current thread id / run label. WebSocket clients receive every event
    (they're a single-user persistent connection, not a per-request stream).

    When the event names a task and doesn't already carry a
    ``conversation_id``, one is looked up and attached here — so a thin
    client routing a live line to a chat thread has an explicit, durable
    signal to key off instead of guessing from whichever conversation
    happens to be on screen (or from DOM presence, which a reused local
    task id across a restart could satisfy for the WRONG conversation).
    """
    sse = bool(_sessions)
    ws = _ws_listening()
    if not sse and not ws:
        return
    # Strip ANSI once here so every remote consumer (SSE, WS, and the
    # persisted trail — server.ask_stream's record_activity reads the same
    # event off the session queue) gets clean text, while the terminal's
    # own coloured print path (ui.write_line → stderr) stays untouched.
    event = strip_ansi_fields(event)
    resolved_task_id = task_id or event.get("task_id")
    if resolved_task_id and not event.get("conversation_id"):
        try:
            from . import ws_hub

            cid = ws_hub.task_conversation_id(resolved_task_id)
            if cid:
                event["conversation_id"] = cid
        except Exception:
            pass
    label = None
    try:
        from . import ui

        label = ui.current_label()
    except Exception:
        label = None
    if sse:
        with _lock:
            sessions = list(_sessions)
        for session in sessions:
            try:
                if task_id and task_id in session.task_ids:
                    session.put(event)
                elif session.wants(label):
                    session.put(event)
            except Exception:
                pass
    if ws:
        try:
            from . import ws_hub

            ws_hub.broadcast(event)
        except Exception:
            pass


def put_to_task_sessions(event: dict, task_id: str) -> None:
    """Hand an event straight to every /ask/stream session that noted this
    background task (no WebSocket fan-out — the caller does that)."""
    with _lock:
        sessions = list(_sessions)
    for session in sessions:
        try:
            if task_id in session.task_ids:
                session.put(event)
        except Exception:
            pass


def _remember_now(text: str, task_id: str | None) -> None:
    """Keep a running helper's latest step in plain words on its record, for
    someone who opens the chat after it started."""
    try:
        from . import now_line, ui

        tid = task_id or (ui.current_label() or (None,))[0]
        said = now_line.plain(text) if tid else ""
        if said:
            from .tasks import runner

            task = runner.registry().get(tid)
            if task is not None:
                task.now = said
    except Exception:
        pass


def publish_line(text: str, *, task_id: str | None = None) -> None:
    """Convenience: mirror one already-formatted status line.

    Includes ``task_id`` on the event when known (explicit arg, or the
    current thread's run label) so the app can route a line to
    the right background-worker pane without re-parsing ANSI status text.
    """
    if not text:
        return
    _remember_now(text, task_id)
    if not _sessions and not _ws_listening():
        return
    resolved = task_id
    if not resolved:
        try:
            from . import ui

            label = ui.current_label()
            if label:
                resolved = label[0]
        except Exception:
            resolved = None
    event: dict = {"type": "activity", "text": text}
    if resolved:
        event["task_id"] = resolved
    publish(event, task_id=resolved)


def current_session() -> ActivitySession | None:
    return _current_session.get()


def bind_current(session: ActivitySession | None):
    """Bind this thread's (and any copy_context() child thread's) note_task
    lookups to ``session``. Called from the /ask/stream agent thread — NOT
    from the SSE generator — because that generator is resumed on a
    rotating anyio threadpool and a ContextVar token cannot be reset from
    a different context than the one that created it.
    """
    return _current_session.set(session)


def reset_current(token) -> None:
    try:
        _current_session.reset(token)
    except (ValueError, LookupError):
        # Token came from a different context (shouldn't happen if bind
        # stays on the agent thread). Leave the var as-is rather than
        # crashing the stream teardown.
        pass


def note_task(task_id: str) -> None:
    """Attribute a background task to the stream that dispatched it.

    Prefers the session bound via ContextVar (survives tool-pool threads
    because ``copy_context()`` carries it). Falls back to the session whose
    thread_id matches this thread — that's the original, still-valid path
    for the /ask/stream worker thread itself.
    """
    if not task_id or not _sessions:
        return
    session = _current_session.get()
    if session is not None:
        _owner[task_id] = session
        session.note_task(task_id)
        return
    tid = threading.get_ident()
    with _lock:
        sessions = [s for s in _sessions if s.thread_id == tid and s.owns_current_thread()]
    for matched in sessions:
        _owner[task_id] = matched
        matched.note_task(task_id)


@contextmanager
def session() -> Iterator[ActivitySession]:
    """Register a new activity session for the duration of an ``/ask/stream``.

    Does not bind the ContextVar — see ``bind_current``. The generator that
    owns this session is resumed across thread-pool threads, so a set/reset
    pair here would raise ``Token was created in a different Context``.
    """
    s = ActivitySession()
    with _lock:
        _sessions.append(s)
    try:
        yield s
    finally:
        with _lock:
            if s in _sessions:
                _sessions.remove(s)
            for k in [k for k, v in _owner.items() if v is s]:
                _owner.pop(k, None)
        s.close()
