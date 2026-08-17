"""Mirror live agent activity to remote thin-client streams.

Local surfaces already print status via ``core._status``, ``ui.print_task_event``,
and nested ``↳`` sub-status lines. When aanya-server has listeners — an
``/ask/stream`` session and/or authenticated WebSocket clients — those same
emissions are ALSO forwarded in real time.

Design (mirrors ``voice/events.py``):
  - Zero cost when nothing is listening — ``publish`` is a list check + return.
  - A broken/slow subscriber must never break the agent loop.
  - Local-mode printing is unchanged: this module only ADDS a fan-out.

SSE sessions are scoped so concurrent ``/ask/stream`` callers don't see each
other's foreground lines. WebSocket clients (the PWA) receive every event —
they're a single-user persistent connection, not a per-request stream.
Background-task lines are attributed via the per-thread run label
(``ui.current_label``) once the session has noted the task id (on
``dispatch`` / task events).
"""

from __future__ import annotations

import queue
import threading
from contextlib import contextmanager
from typing import Iterator

_lock = threading.Lock()
_sessions: list["ActivitySession"] = []


class ActivitySession:
    """One streaming ``/ask`` — receives activity events until closed."""

    def __init__(self) -> None:
        self.q: queue.Queue = queue.Queue()
        self.task_ids: set[str] = set()
        self.thread_id = threading.get_ident()
        self._closed = False
        # Accumulated for persisting a reloadable thought trail on the
        # conversation exchange once the stream ends (see server.ask_stream).
        self.activity_log: list[dict] = []
        self.tasks: dict[str, dict] = {}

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

    def wants(self, label: tuple[str, str] | None) -> bool:
        if threading.get_ident() == self.thread_id:
            return True
        if label and label[0] in self.task_ids:
            return True
        return False

    def record_activity(self, event: dict) -> None:
        text = (event.get("text") or "").strip()
        if not text:
            return
        entry: dict = {"text": text}
        if event.get("task_id"):
            entry["task_id"] = event["task_id"]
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
    """
    sse = bool(_sessions)
    ws = _ws_listening()
    if not sse and not ws:
        return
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


def publish_line(text: str, *, task_id: str | None = None) -> None:
    """Convenience: mirror one already-formatted status line.

    Includes ``task_id`` on the event when known (explicit arg, or the
    current thread's run label) so PWA / thin clients can route a line to
    the right background-worker pane without re-parsing ANSI status text.
    """
    if not text:
        return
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


def note_task(task_id: str) -> None:
    """Attribute a background task to the session on the CURRENT thread.

    Called when the manager dispatches work so subsequent worker-thread
    status lines (labeled with that task id) reach the right stream.
    """
    if not task_id or not _sessions:
        return
    tid = threading.get_ident()
    with _lock:
        sessions = [s for s in _sessions if s.thread_id == tid]
    for session in sessions:
        session.note_task(task_id)


@contextmanager
def session() -> Iterator[ActivitySession]:
    """Register a new activity session for the duration of an ``/ask/stream``."""
    s = ActivitySession()
    with _lock:
        _sessions.append(s)
    try:
        yield s
    finally:
        with _lock:
            if s in _sessions:
                _sessions.remove(s)
        s.close()
