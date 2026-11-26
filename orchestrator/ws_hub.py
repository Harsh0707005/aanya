"""Process-wide WebSocket fan-out for live activity and background tasks.

The desktop app (and any other client) keeps one persistent ``/ws`` connection
instead of polling ``GET /tasks``. Worker threads emit events through the
same paths they already use (``activity.publish``, ``runner._emit``,
``TaskRegistry.add_activity``); this module fans those out to every
authenticated socket.

Design (mirrors ``activity.py``):
  - Zero cost when nothing is listening — ``broadcast`` is a list check.
  - A broken/slow subscriber must never break the agent loop.
  - Thread-safe: worker threads enqueue via ``call_soon_threadsafe``;
    only the asyncio loop ever touches the WebSocket.

Event shapes (one JSON object per message), aligned with ``/ask/stream`` SSE
so a client can share handlers:

    {"type":"hello"}
    {"type":"snapshot","tasks":[ <Task.summary()>, ... ]}
    {"type":"activity","text":"...","task_id":"t1"?,"conversation_id"?}
    {"type":"task","task_id":"t1","status":"started|done|failed|...","title":"...","result"?,"error"?,"conversation_id"?}
    {"type":"task_log","task_id":"t1","message":"...","conversation_id"?}
    {"type":"aanya","state":"busy|idle"}      # the foreground manager (an /ask
                                              # turn) started / finished
    {"type":"ping"} / {"type":"pong"}
    {"type":"error","error":"..."}

Audience: ``activity`` and ``task_log`` are the server brain's internal
thinking / every user's task logs and are delivered to ADMIN connections
only. ``task`` lifecycle events go to an admin, or to the user who owns the
task. ``hello`` / ``snapshot`` / ``aanya`` / ping / pong / error go to all.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any, Callable

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect, WebSocketState

from .tasks.registry import MONITOR_SOURCE_KINDS as _MONITOR_SOURCE_KINDS
from .textutil import strip_ansi_fields

_QUEUE_MAX = 1024
_HEARTBEAT_SECONDS = 25.0

_lock = threading.Lock()
_connections: list["WsConnection"] = []

# Set by the server to its in-flight /ask counter so a fresh client's
# snapshot can say whether the foreground manager is busy right now (the
# desktop "office" scene uses it to decide whether aanya is at her desk or
# napping). Optional — without it the snapshot reports idle.
_busy_provider: Callable[[], int] | None = None


def set_busy_provider(fn: Callable[[], int] | None) -> None:
    global _busy_provider
    _busy_provider = fn


def aanya_busy() -> bool:
    try:
        return bool(_busy_provider and _busy_provider() > 0)
    except Exception:
        return False


# Event types that carry the server brain's internal thinking / other users'
# task logs. Process-wide by construction (``activity.publish`` and
# ``TaskRegistry.add_activity`` have no caller identity), so only an admin
# connection may receive them.
_ADMIN_ONLY_EVENTS = frozenset({"activity", "task_log"})

# Events that describe a TASK. A monitor / scheduled run's events must never
# land in a conversation client's task stream (see WsConnection.wants) — it is
# readable via the read-only /monitors API instead.
_TASK_EVENTS = frozenset({"task", "task_log", "task_progress", "task_update"})


def _event_is_monitor(event: dict) -> bool:
    """Whether a WS event concerns a monitor / scheduled run. Prefers the
    event's own ``source_kind`` tag; falls back to a live-registry lookup so
    even an untagged event is filtered. Never raises."""
    try:
        if event.get("source_kind") in _MONITOR_SOURCE_KINDS:
            return True
        tid = event.get("task_id")
        if not tid:
            return False
        from .tasks import runner as task_runner

        task = task_runner.registry().get(str(tid))
        return task is not None and task_runner.task_is_monitor(task)
    except Exception:
        return False


def _task_owned_by(task_id: str, user_id: Any) -> bool:
    """Whether ``task_id`` belongs to ``user_id`` — the same owner semantics
    as ``tasks.runner.task_visible_to_caller``: the owner id sees NULL-owned
    (legacy / unbound) or its own tasks; any other account sees only tasks
    stamped with its id. Unknown task / unknown user → False (fail closed).
    Never raises."""
    try:
        from . import user_scope
        from .tasks import runner as task_runner

        if user_id is None:
            return False
        task = task_runner.registry().get(task_id)
        if task is None:
            return False
        task_uid = getattr(task, "user_id", None)
        if user_id == user_scope.OWNER_USER_ID:
            return task_uid is None or task_uid == user_scope.OWNER_USER_ID
        return task_uid is not None and task_uid == user_id
    except Exception:
        return False


def _same_user(event_user: Any, conn_user: Any) -> bool:
    """Owner-equivalence for per-user events: an unbound identity (legacy
    callers, tests, the CLI) IS the owner, matching user_scope's semantics."""
    from . import user_scope

    def norm(u: Any) -> str:
        return str(u if u is not None else user_scope.OWNER_USER_ID)

    return norm(event_user) == norm(conn_user)


class WsConnection:
    """One authenticated ``/ws`` client."""

    def __init__(
        self,
        ws: WebSocket,
        loop: asyncio.AbstractEventLoop,
        *,
        user_id: Any = None,
        is_admin: bool = False,
        monitors: bool = False,
    ) -> None:
        self.ws = ws
        self.loop = loop
        self.q: asyncio.Queue = asyncio.Queue(maxsize=_QUEUE_MAX)
        # None = receive every task; a set restricts to those ids.
        self.task_ids: set[str] | None = None
        # Caller identity. The default is the safe one: not an admin.
        self.user_id = user_id
        self.is_admin = bool(is_admin)
        # Off by default: a conversation client does NOT receive monitor /
        # scheduled runs. A Monitors surface opts in with
        # {"type":"subscribe","monitors":true}.
        self.monitors = bool(monitors)
        self._closed = False

    def wants(self, event: dict) -> bool:
        try:
            kind = event.get("type")
            tid = event.get("task_id")
            if kind == "aanya":
                # Busy/idle is per user: a process-wide flag told every
                # connection when ANY other user's turn started or ended.
                if "user_id" not in event:
                    return True  # untagged (legacy/test) event; every real broadcaster tags it
                return _same_user(event.get("user_id"), self.user_id)
            if kind in {"hello", "snapshot", "ping", "pong", "error"}:
                return True
            if kind in ("input_request", "input_resolved"):
                # A question aanya asked one person is theirs alone — admins too.
                return _same_user(event.get("user_id"), self.user_id)
            # A monitor / scheduled run is not conversation work: it must never
            # land in a conversation client's task stream (this gate applies to
            # admins too — admin-ness does not make it a conversation event).
            # It is readable via GET /monitors; a client that wants the LIVE
            # feed opts in with {"type":"subscribe","monitors":true}, or
            # subscribes to that specific task id.
            if kind in _TASK_EVENTS and _event_is_monitor(event):
                subscribed = self.task_ids is not None and tid and str(tid) in self.task_ids
                if not (self.monitors or subscribed):
                    return False
            if not self.is_admin:
                # Brain thinking lines + task logs: admin-only.
                if kind in _ADMIN_ONLY_EVENTS:
                    return False
                # Task lifecycle: ONLY the caller's own tasks. A subscription
                # narrows what an owner sees; it must never WIDEN it — task ids
                # are sequential ("t1", "t2", …), so honouring
                # {"type":"subscribe","task_ids":["t1"]} for a task the caller
                # does not own let any signed-in user watch anyone's tasks
                # (title, status, result) by guessing ids.
                if kind in ("task", "task_update"):
                    if not (tid and _task_owned_by(str(tid), self.user_id)):
                        return False
            if self.task_ids is None:
                return True
            if not tid:
                # Foreground (no task) activity — always deliver.
                return True
            return tid in self.task_ids
        except Exception:
            return False

    def put(self, event: dict | None) -> None:
        """Enqueue from ANY thread. Drops the event if the client is too slow."""
        if self._closed:
            return

        def _enqueue() -> None:
            if self._closed:
                return
            try:
                self.q.put_nowait(event)
            except asyncio.QueueFull:
                # Prefer latest state over blocking a worker. Drop this one.
                pass
            except Exception:
                pass

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            _enqueue()
            return
        try:
            self.loop.call_soon_threadsafe(_enqueue)
        except RuntimeError:
            # Loop closed — connection is gone.
            pass
        except Exception:
            pass

    def close(self) -> None:
        self._closed = True
        try:
            self.loop.call_soon_threadsafe(lambda: self.q.put_nowait(None))
        except Exception:
            pass


def has_subscribers() -> bool:
    with _lock:
        return bool(_connections)


def connected_user_ids() -> dict[str, int]:
    """How many open ``/ws`` sockets each user has right now, keyed by the
    user id as a string. A chat socket is open while the desktop app is
    running and signed in, so this is the "online" signal for the admin
    panel's presence view. Anonymous/unknown connections are left out."""
    with _lock:
        conns = list(_connections)
    counts: dict[str, int] = {}
    for conn in conns:
        if conn._closed or conn.user_id is None:
            continue
        key = str(conn.user_id)
        counts[key] = counts.get(key, 0) + 1
    return counts


def reset() -> None:
    """Drop every connection. Tests use this so module state doesn't leak."""
    with _lock:
        conns = list(_connections)
        _connections.clear()
    for conn in conns:
        conn._closed = True


def connect(ws: WebSocket, *, user_id: Any = None, is_admin: bool = False) -> WsConnection:
    """Register a socket. Defaults are the safe ones (not an admin), so a
    caller that supplies no identity never receives brain activity."""
    loop = asyncio.get_running_loop()
    conn = WsConnection(ws, loop, user_id=user_id, is_admin=is_admin)
    with _lock:
        _connections.append(conn)
    return conn


def disconnect(conn: WsConnection) -> None:
    conn.close()
    with _lock:
        if conn in _connections:
            _connections.remove(conn)


def broadcast(event: dict) -> None:
    """Fan an event out to every interested connection. Safe from any thread.

    Defensively strips ANSI from text-bearing fields so ANY event shape
    reaching a socket is clean (covers broadcast_task_log and anything
    that bypasses activity.publish). Cheap no-op when the strings are
    already plain.
    """
    if not event:
        return
    event = strip_ansi_fields(event)
    with _lock:
        if not _connections:
            return
        conns = list(_connections)
    scrubbed = None
    # Task-scoped events say whether the task is the RECEIVER's own ("mine"),
    # so an admin's app — which is allowed to see everyone's tasks — can still
    # draw only that person's workers (office mode). Per connection, since the
    # same event goes to several people.
    tid = event.get("task_id")
    tagged = bool(tid) and event.get("type") in ("task", "task_log", "activity", "task_update")
    for conn in conns:
        try:
            if conn.wants(event):
                if conn.is_admin or not _scrub_for(conn):
                    payload = event
                else:
                    # Someone other than the owner: no internal step text.
                    if scrubbed is None:
                        scrubbed = _public_event(event)
                    payload = scrubbed
                if payload:
                    if tagged:
                        payload = {**payload, "mine": _task_owned_by(str(tid), conn.user_id)}
                    conn.put(payload)
        except Exception:
            pass


def send_to_user(user_id: Any, event: dict) -> int:
    """Send one event to every connection of one person, as it is. Used for a
    person's own chat turn (turn_stream), whose events were already prepared
    for them. Returns how many connections took it. Safe from any thread."""
    if not event:
        return 0
    with _lock:
        conns = list(_connections)
    n = 0
    for conn in conns:
        try:
            if _same_user(user_id, conn.user_id):
                conn.put(event)
                n += 1
        except Exception:
            pass
    return n


def _scrub_for(conn) -> bool:
    try:
        from . import public_surface

        return public_surface.should_scrub(conn.user_id)
    except Exception:
        return True


def _public_event(event: dict) -> dict | None:
    from . import public_surface

    kind = event.get("type")
    if kind == "task":
        return public_surface.scrub_task_event(event)
    if kind in ("input_request", "input_resolved"):
        return public_surface.scrub_input_event(event)
    if kind in ("activity", "task_log"):
        key = "text" if kind == "activity" else "message"
        text = public_surface.scrub_line(event.get(key))
        return {**event, key: text} if text else None
    return event


def task_event(kind: str, task: Any, detail: str = "") -> dict:
    """Structured task-lifecycle event — same shape ``/ask/stream`` already uses."""
    task_id = getattr(task, "id", None)
    event: dict = {
        "type": "task",
        "task_id": str(task_id) if task_id is not None else None,
        "status": kind,
        "title": getattr(task, "title", None) or "",
    }
    # Tag a monitor / scheduled run with its source so a client can tell it
    # apart (and so wants() keeps it out of the conversation task stream). A
    # normal conversation task is left byte-identical — no key is added — to
    # keep every existing payload/signature unchanged.
    source_kind = getattr(task, "source_kind", "task")
    if source_kind in _MONITOR_SOURCE_KINDS:
        event["source_kind"] = source_kind
    cid = getattr(task, "conversation_id", None)
    if cid:
        event["conversation_id"] = str(cid)
    if kind == "done":
        event["result"] = getattr(task, "result", None)
    # Images/videos the worker produced, so the chat can show them as soon as
    # it finishes. Only present when there are some.
    files = getattr(task, "attachments", None)
    if kind in ("done", "failed", "cancelled") and files:
        event["attachments"] = list(files)
    elif kind == "failed":
        event["error"] = getattr(task, "error", None)
    elif kind == "cancelled":
        result = getattr(task, "result", None)
        if result:
            event["result"] = result
    current = None
    try:
        activity = getattr(task, "activity", None) or []
        if activity:
            current = activity[-1].get("message")
    except Exception:
        current = None
    if current:
        event["current_step"] = current
    if detail:
        event["detail"] = detail
    return event


def broadcast_task(kind: str, task: Any, detail: str = "") -> None:
    if not has_subscribers():
        return
    try:
        broadcast(task_event(kind, task, detail))
    except Exception:
        pass


def broadcast_task_update(task: Any, text: str) -> None:
    """A plain-words progress update for a running task (tasks/updates.py).
    Its own event type: an app that does not know it ignores it."""
    if not text or not has_subscribers():
        return
    event: dict = {
        "type": "task_update",
        "task_id": str(getattr(task, "id", "") or ""),
        "title": getattr(task, "title", None) or "",
        "text": text,
        "elapsed_seconds": round(task.elapsed_seconds()) if hasattr(task, "elapsed_seconds") else None,
    }
    source_kind = getattr(task, "source_kind", "task")
    if source_kind in _MONITOR_SOURCE_KINDS:
        event["source_kind"] = source_kind
    cid = getattr(task, "conversation_id", None)
    if cid:
        event["conversation_id"] = str(cid)
    try:
        broadcast(event)
    except Exception:
        pass


def broadcast_aanya(busy: bool, user_id: Any = None) -> None:
    """The foreground manager went busy (an /ask turn began) or idle (the
    last in-flight turn ended). Emitted by the server's own in-flight
    counter, so it fires for every client that talks to this server (desktop app,
    desktop, voice in server mode), not just the one that asked."""
    if not has_subscribers():
        return
    try:
        broadcast({"type": "aanya", "state": "busy" if busy else "idle",
                   "user_id": str(user_id) if user_id is not None else None})
    except Exception:
        pass


def task_conversation_id(task_id: str | None) -> str | None:
    """The conversation a task was dispatched from, or None (no task, no
    conversation, or the task no longer exists). Shared by ``broadcast_task_log``
    and ``activity.publish`` so every WS event that names a task ALSO names its
    owning conversation explicitly — a client should never have to guess
    which conversation a live update belongs to from DOM presence or timing."""
    if not task_id:
        return None
    try:
        from .tasks import runner as task_runner

        task = task_runner.registry().get(task_id)
        cid = getattr(task, "conversation_id", None) if task else None
        return str(cid) if cid else None
    except Exception:
        return None


def broadcast_task_log(task_id: str, message: str) -> None:
    if not task_id or not message or not has_subscribers():
        return
    event: dict = {"type": "task_log", "task_id": task_id, "message": message}
    cid = task_conversation_id(task_id)
    if cid:
        event["conversation_id"] = cid
    broadcast(event)


def tasks_snapshot(*, include_monitors: bool = False, visible=None) -> list[dict]:
    """Every visible task summary.

    ``visible`` is an optional predicate applied to each Task — the SERVER
    passes the same ownership rule GET /tasks uses (runner.task_visible_to_caller)
    so the WS handshake and the REST list can never disagree about who sees
    what. Monitors are excluded unless ``include_monitors`` (they are not
    conversation work — see GET /monitors).
    """
    try:
        from .tasks import runner as task_runner

        tasks = task_runner.registry().all()
        if visible is not None:
            tasks = [t for t in tasks if visible(t)]
        if not include_monitors:
            tasks = [t for t in tasks if not task_runner.task_is_monitor(t)]
        return [t.summary() for t in tasks]
    except Exception:
        return []


def snapshot_with_backfill(*, include_monitors: bool = False, visible=None) -> list[dict]:
    """Handshake payload: task summaries PLUS a list of recent task_log
    events the client should treat as if they just arrived — so opening the
    activity drawer (or reconnecting mid-task) immediately shows live logs
    without waiting for a new tool call or a manual Refresh.
    """
    tasks = tasks_snapshot(include_monitors=include_monitors, visible=visible)
    backfill: list[dict] = []
    for t in tasks:
        tid = t.get("id") or t.get("task_id")
        if not tid:
            continue
        for entry in t.get("recent_activity") or []:
            msg = (entry or {}).get("message") if isinstance(entry, dict) else None
            if msg:
                backfill.append({
                    "type": "task_log",
                    "task_id": str(tid),
                    "message": msg,
                    "backfill": True,
                })
    return [{
        "type": "snapshot",
        "tasks": tasks,
        "activity_backfill": backfill,
        "aanya_busy": aanya_busy(),
    }]


def _handle_client_message(conn: WsConnection, msg: dict) -> None:
    kind = (msg.get("type") or "").strip()
    if kind == "ping":
        conn.put({"type": "pong"})
        return
    if kind == "pong":
        return
    if kind == "subscribe":
        # Live monitor feed is opt-in: a conversation client never receives
        # monitor activity; a Monitors surface sets monitors=true here.
        if "monitors" in msg:
            conn.monitors = bool(msg.get("monitors"))
        if "task_ids" in msg:
            ids = msg.get("task_ids")
            if not ids:
                conn.task_ids = None
            elif isinstance(ids, list):
                conn.task_ids = {str(i) for i in ids if i}
        return
    if kind == "unsubscribe":
        conn.task_ids = None
        return
    if kind == "turn_resume":
        # The socket dropped during a chat turn: send what was missed.
        from . import turn_stream

        tid = str(msg.get("turn_id") or "")
        try:
            after = int(msg.get("after") or 0)
        except (TypeError, ValueError):
            after = 0
        got = turn_stream.replay(tid, conn.user_id, after)
        if not got["known"]:
            conn.put({"type": "turn", "turn_id": tid, "gone": True})
            return
        for ev in got["events"]:
            conn.put(ev)
        upto = got["events"][-1]["seq"] if got["events"] else after
        # Tells the client where this batch ended and whether there is more.
        conn.put({"type": "turn", "turn_id": tid, "resumed": True, "upto": upto,
                  "latest": got["latest"], "done": got["done"]})
        return


async def serve(conn: WsConnection) -> None:
    """Read client messages, write queued events, and ping while idle.

    All sends go through the writer so the WebSocket is never written from
    two coroutines at once (Starlette sockets are not concurrent-send safe).
    """
    stop = asyncio.Event()

    async def reader() -> None:
        try:
            while not stop.is_set():
                raw = await conn.ws.receive_json()
                if isinstance(raw, dict):
                    _handle_client_message(conn, raw)
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            stop.set()
            conn.put(None)

    async def writer() -> None:
        try:
            while True:
                event = await conn.q.get()
                if event is None or stop.is_set():
                    break
                if conn.ws.client_state != WebSocketState.CONNECTED:
                    break
                await conn.ws.send_json(event)
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            stop.set()

    async def heartbeat() -> None:
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=_HEARTBEAT_SECONDS)
                break
            except asyncio.TimeoutError:
                conn.put({"type": "ping"})

    await asyncio.gather(reader(), writer(), heartbeat())
