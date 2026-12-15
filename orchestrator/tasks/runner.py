"""Runs dispatched tasks as background worker threads.

Each worker just runs the normal agent loop (core.run) on the task's request,
in its own thread, so the manager/voice loop never blocks. A queued task starts
as soon as the machine has room for it (live load and free memory — see
orchestrator/capacity.py); there is no fixed count unless AANYA_MAX_WORKERS /
AANYA_MAX_WORKERS_PER_USER set one. When several wait, the user running the
FEWEST tasks goes first (oldest-queued first within a user) — see _Scheduler.

Supervision is event-driven, not polled: a task fires an event on finish,
failure, or (once) if it runs past the watchdog threshold. IMPORTANT: the
watchdog only NOTIFIES — it never cancels. A task is cancelled only when the
user explicitly asks (cancel_task -> task.cancel_event.set()).

ONE production-only exception, deliberately different from dev: a shared server
cannot let a stuck worker hold a slot (and a user's share of slots) for ever,
so AANYA_WORKER_MAX_SECONDS (production default 6h; dev default 0 = unlimited,
exactly as before) cooperatively cancels a worker that runs longer and marks
it FAILED with "stopped: exceeded the maximum run time". Cooperative like
every cancel here: it lands at the next step boundary, not mid-tool.

Every lifecycle transition is also mirrored, best-effort, into `store.py`'s
durable Postgres shadow — so a task's identity/status/outcome survive this
process dying (a reload, a crash), and a resumed session (via resume_task)
can find out what happened instead of it silently vanishing. See store.py's
own docstring for why this exists.
"""

import os
import re
import sys
import threading
from datetime import datetime, timezone
from typing import Callable

from . import progress as task_progress
from . import store as tasks_store
from .registry import (
    MONITOR_SOURCE_KINDS,
    Task,
    TaskRegistry,
    TaskStatus,
    normalize_source_kind,
)

_WATCHDOG_SECONDS = 240  # 4 min: fire a one-shot "still working" notice, do NOT cancel

# Names of the manager-only tools workers must NOT see (no nested task-spawning).
MANAGER_ONLY_TOOLS = {
    "start_task", "list_tasks", "task_status", "cancel_task", "resume_task", "send_thought",
}

# Videos, images and decks are made with the coding agents too, but the
# reviewer judges code correctness. On these it argued about wording and cost a
# whole second run, so they skip review. A task counts as one when its run
# attached such a file, or its title or request says that is what it makes.
_MEDIA_TYPES = ("image/", "video/", "application/pdf", "application/vnd.openxmlformats-officedocument.presentationml")
_MEDIA_NAME_RE = re.compile(r"\.(png|jpe?g|gif|webp|avif|svg|mp4|m4v|mov|webm|pptx|key|pdf)$", re.I)
_MEDIA_WORDS_RE = re.compile(
    r"\b(videos?|films?|image|images|photos?|posters?|mockups?|t-?shirts?|tees?|"
    r"logos?|thumbnails?|illustrations?|decks?|slides?|slideshow|presentations?|pptx)\b",
    re.I,
)



# A quick errand that only READ something (a price, a feed, a status) gives the
# reviewer nothing it can check: it sees a number and no way to verify it is live, so it
# flags a correct answer and that sends the task back for a full re-check (measured:
# +8 s to review, +18 s more when it flagged). Such tasks skip the review. Anything that
# could have changed something (a write, a send, a coding agent, an unknown tool) is
# still reviewed.
_READ_TOOLS = frozenset({
    "lookup", "everyday", "web_search", "read_file", "view_image", "search_memory", "search_knowledge",
    "list_knowledge", "global_knowledge", "get_tool_schema", "task_note", "task_progress", "wait_for",
})
_SHELL_WRITES = re.compile(
    r"(>|\btee\b|\brm\b|\bmv\b|\bcp\b|\bsed\s+-i|\bgit\s+(push|commit|reset|checkout)|\bkill\b|"
    r"\bchmod\b|\bchown\b|\bdd\b|\bsudo\b|\bsystemctl\b|\binstall\b|-X\s*(POST|PUT|DELETE|PATCH)|"
    r"--data|--form|\s-d\s|\s-F\s|\.post\(|\.put\(|\.delete\(|open\([^)]*['\"][wa]|\bsend\b|\bdelete\b)",
    re.I,
)


def _is_read_only_errand(task: Task, source: str) -> bool:
    if not str(task.request or "").lstrip().lower().startswith("depth: quick"):
        return False
    try:
        from ..memory import store as _mem

        rows = _mem.actions_for_source(source)
    except Exception:
        return False
    if not rows:
        return False
    for r in rows:
        name = r.get("tool_name") or ""
        if name in _READ_TOOLS:
            continue
        if name in ("run_shell", "terminal"):
            cmd = re.sub(r"\d?>\s*/dev/null|\d>&\d", "", str(r.get("args_preview") or ""))
            if _SHELL_WRITES.search(cmd):
                return False
            continue
        return False
    return True

def _is_media_task(task: Task, files: list) -> bool:
    for f in files or []:
        if str(f.get("content_type") or "").startswith(_MEDIA_TYPES) or _MEDIA_NAME_RE.search(str(f.get("filename") or "")):
            return True
    return bool(_MEDIA_WORDS_RE.search(f"{task.title}\n{task.request}"))

_registry = TaskRegistry()


class _Waiter:
    __slots__ = ("user", "seq", "event")

    def __init__(self, user: str, seq: int):
        self.user, self.seq, self.event = user, seq, threading.Event()


class _Scheduler:
    """Background-worker admission with fair queueing.

    A task calls ``acquire(user)`` and blocks (it stays QUEUED) until granted;
    ``release(user)`` frees it. A queued task is granted when the machine has
    room for one more worker RIGHT NOW (``admit(running_total)`` — live load
    and free memory, see orchestrator/capacity.py) and, only if one was set,
    under the explicit ceilings. Among queued tasks whose user is under the
    per-user ceiling, the user currently running the FEWEST tasks goes first
    (ties: whoever's oldest queued task arrived first), and that user's OLDEST
    task is granted. So one user's long queue cannot starve another's.

    There is no fixed worker count by default. It used to be 5 (dev) / 32
    (production); with a coding-agent limit of 1 on top, workers waiting for
    that agent held all 5 slots and unrelated tasks queued behind them while
    the machine sat idle. ``global_cap`` / ``per_user_cap`` are optional
    ceilings (AANYA_MAX_WORKERS / AANYA_MAX_WORKERS_PER_USER).

    Capacity changes without any task finishing, so waiters re-check every
    half second rather than only on release.
    """

    _POLL_SECONDS = 0.5

    def __init__(self, global_cap: int | None = None, per_user_cap: int | None = None, admit=None, cap_for=None):
        self.global_cap = max(1, int(global_cap)) if global_cap else None
        self.per_user_cap = max(1, int(per_user_cap)) if per_user_cap else None
        self._admit = admit
        self._cap_for = cap_for  # optional: user -> their own cap (None = no cap)
        self._lock = threading.Lock()
        self._running: dict[str, int] = {}
        self._waiting: list[_Waiter] = []  # arrival order
        self._seq = 0
        self.last_wait_reason = ""

    @classmethod
    def from_env(cls) -> "_Scheduler":
        from .. import capacity

        def _opt(name: str) -> int | None:
            raw = (os.environ.get(name) or "").strip()
            try:
                n = int(raw) if raw else 0
            except ValueError:
                n = 0
            return n if n > 0 else None

        def _admit(running_total: int) -> tuple[bool, str]:
            return capacity.check("worker", running_total)

        from .. import deployment

        # No limit on how many tasks one person runs at once, unless an operator
        # sets AANYA_MAX_WORKERS_PER_USER. What the machine can carry (capacity)
        # and the fair ordering below are what share it out.
        per_user = deployment.env_int("AANYA_MAX_WORKERS_PER_USER", 0, 0)
        return cls(_opt("AANYA_MAX_WORKERS"), per_user if per_user > 0 else None, admit=_admit)

    def _user_cap(self, user: str) -> int | None:
        if self._cap_for is None:
            return self.per_user_cap
        try:
            return self._cap_for(user)
        except Exception:
            return self.per_user_cap

    def acquire(self, user: str) -> None:
        with self._lock:
            self._seq += 1
            waiter = _Waiter(user, self._seq)
            self._waiting.append(waiter)
            self._grant_locked()
        while not waiter.event.wait(self._POLL_SECONDS):
            with self._lock:
                self._grant_locked()

    def release(self, user: str) -> None:
        with self._lock:
            n = self._running.get(user, 0) - 1
            if n > 0:
                self._running[user] = n
            else:
                self._running.pop(user, None)
            if self._admit is not None:
                from .. import capacity

                capacity.release("worker")
            self._grant_locked()

    def _grant_locked(self) -> None:
        while self._waiting:
            total = sum(self._running.values())
            if self.global_cap is not None and total >= self.global_cap:
                self.last_wait_reason = f"{total} workers running (ceiling {self.global_cap})"
                return
            if self._admit is not None:
                ok, reason = self._admit(total)
                if not ok:
                    self.last_wait_reason = reason
                    return
            oldest: dict[str, _Waiter] = {}
            caps: dict[str, int | None] = {}
            for w in self._waiting:  # arrival order -> first seen is the user's oldest
                if w.user not in caps:
                    caps[w.user] = self._user_cap(w.user)
                cap = caps[w.user]
                if cap is None or self._running.get(w.user, 0) < cap:
                    oldest.setdefault(w.user, w)
            if not oldest:
                self.last_wait_reason = "every waiting user is at their own limit"
                return
            pick = min(oldest.values(), key=lambda w: (self._running.get(w.user, 0), w.seq))
            self._waiting.remove(pick)
            self._running[pick.user] = self._running.get(pick.user, 0) + 1
            self.last_wait_reason = ""
            if self._admit is not None:
                from .. import capacity

                capacity.reserve("worker")
            pick.event.set()

    def stats(self) -> dict:
        with self._lock:
            queued: dict[str, int] = {}
            for w in self._waiting:
                queued[w.user] = queued.get(w.user, 0) + 1
            out = {
                "mode": "capacity" if self._admit is not None else "fixed",
                "global_cap": self.global_cap,
                "per_user_cap": self.per_user_cap,
                "running_total": sum(self._running.values()),
                "running": dict(self._running),
                "queued_total": len(self._waiting),
                "queued": queued,
                "waiting_because": self.last_wait_reason if self._waiting else "",
            }
        if self._admit is not None:
            try:
                from .. import capacity

                out["capacity"] = capacity.status()
            except Exception:
                pass
        return out


_scheduler = _Scheduler.from_env()


def scheduler_stats() -> dict:
    return _scheduler.stats()


def _slot_user(task) -> str:
    """The scheduler's per-user key for a task (None = the owner, as
    everywhere else in user_scope)."""
    from .. import user_scope

    return str(getattr(task, "user_id", None) or user_scope.OWNER_USER_ID)


def _worker_max_seconds() -> int:
    from .. import deployment

    return deployment.env_int("AANYA_WORKER_MAX_SECONDS", 0, 6 * 3600)

# Run once per process, on the first dispatch — not at bare module import, so
# hermetic tests that merely import this module don't pay a DB round trip.
# Marks any task a PREVIOUS (now-dead) process left QUEUED/RUNNING as
# INTERRUPTED, so a later "is the earlier task done" question gets an honest
# answer instead of the task having just silently disappeared.
_orphan_sweep_done = False
_auto_resume_done = False
_swept_rows: list[dict] = []
_sweep_lock = threading.Lock()


_AUTO_RESUME_MAX_CHAIN = 2  # a task resumed this many times already is left for a person


def resume_interrupted_after_restart() -> list[str]:
    """Called once at process start. Tasks the previous process was running are
    marked interrupted (as before) and the recent ones are picked back up
    automatically, the way a durable job queue retries work whose worker died.

    A restart (a deploy, the auto-reloader, a crash) used to leave that work
    INTERRUPTED until someone asked about it; six such tasks in one week ran
    for up to 2.5 hours and then simply stopped. Each resume gets the original
    request plus the real logged trail and is told to verify current state
    before trusting or redoing earlier steps (resume_task's brief).

    Only conversation work (source 'task'): schedules and watchers fire again
    on their own. Only tasks from the last AANYA_AUTO_RESUME_HOURS (12), and at
    most twice per original task, so a task that itself brings the process
    down cannot loop. Off unless AANYA_AUTO_RESUME=1: it re-ran outward work (filing, sending) on every launch. Returns the new ids.
    """
    global _auto_resume_done
    with _sweep_lock:
        if _auto_resume_done:
            return []
        _auto_resume_done = True
    _sweep_orphans_once()
    interrupted = list(_swept_rows)
    if os.environ.get("AANYA_AUTO_RESUME", "0").strip().lower() in ("0", "false", "no", "off"):
        return []
    try:
        hours = float(os.environ.get("AANYA_AUTO_RESUME_HOURS", "12") or 12)
    except ValueError:
        hours = 12.0
    rows = tasks_store.rows_for_auto_resume([r["id"] for r in interrupted], hours)
    started: list[str] = []
    from .. import user_scope
    from ..tools.resume_task import build_resumed_request

    for row in rows:
        if str(row["source"]).split(":", 1)[0] != "task":
            continue
        if row["resumes_so_far"] >= _AUTO_RESUME_MAX_CHAIN:
            print(f"[tasks] not auto-resuming task {row['id']}: already resumed "
                  f"{row['resumes_so_far']} times", file=sys.stderr, flush=True)
            continue
        brief = build_resumed_request({**row, "status": tasks_store.INTERRUPTED})
        token = user_scope.set_current_user_id(row["user_id"])
        try:
            new = dispatch(title=f"Resume: {row['title']}"[:200], request=brief,
                           voice=True, resumed_from=row["id"])
        except Exception as exc:
            print(f"[tasks] auto-resume of task {row['id']} failed: {exc}", file=sys.stderr, flush=True)
            continue
        finally:
            user_scope.reset_current_user_id(token)
        started.append(new.id)
        print(f"[tasks] auto-resumed task {row['id']} (\"{row['title']}\") as {new.id}",
              file=sys.stderr, flush=True)
    return started


def _sweep_orphans_once() -> None:
    """Mark the previous process's unfinished tasks interrupted, once per
    process, whoever calls first (the first dispatch or startup recovery). The
    rows it marked are kept in _swept_rows so recovery can resume them even if
    a dispatch got here first."""
    global _orphan_sweep_done
    with _sweep_lock:
        if _orphan_sweep_done:
            return
        _orphan_sweep_done = True
        try:
            _swept_rows.extend(tasks_store.mark_orphans_interrupted())
        except Exception:
            return
    try:
        interrupted = list(_swept_rows)
        for row in interrupted:
            print(
                f"[tasks] task {row['id']} (\"{row['title']}\", was {row['local_id']} "
                f"under pid {row['pid']}) marked interrupted — its process is gone",
                file=sys.stderr,
            )
        # Old interrupted rows are plainly abandoned by now — close them so
        # they stop presenting as pending. Kept, never deleted.
        archived = tasks_store.archive_stale_interrupted()
        for row in archived:
            print(
                f"[tasks] task {row['id']} (\"{row['title']}\", was {row['local_id']} "
                f"under pid {row['pid']}) archived as stale — interrupted long ago, not pending",
                file=sys.stderr,
            )
        if archived:
            print(
                f"[tasks] archived {len(archived)} stale interrupted task(s) — rows kept, not deleted",
                file=sys.stderr,
            )
    except Exception:
        pass


def _epoch_to_dt(ts: float | None):
    return datetime.fromtimestamp(ts, tz=timezone.utc) if ts else None


def _persist(task: Task, source: str, resumed_from: int | None = None) -> None:
    """Best-effort durable-shadow write mirroring `task`'s current state.
    Never allowed to affect the actual task — store.upsert already swallows
    its own errors, this just also guards the call site."""
    try:
        tasks_store.upsert(
            pid=os.getpid(),
            local_id=task.id,
            source=source,
            title=task.title,
            request=task.request,
            status=task.status.value,
            result=task.result,
            error=task.error,
            review=task.review,
            rechecked=task.rechecked,
            started_at=_epoch_to_dt(task.started_at),
            finished_at=_epoch_to_dt(task.finished_at),
            resumed_from=resumed_from,
        )
    except Exception:
        pass

def request_cancel(task: Task) -> None:
    """Stop a task AND record the stop durably right away. The worker only
    writes CANCELLED when it reaches its next step, so closing aanya first left
    the row 'running', which the next start swept to 'interrupted' and resumed:
    a task the person had stopped came back on every launch."""
    task.cancel_event.set()
    try:
        tasks_store.mark_cancel_requested(os.getpid(), task.id)
    except Exception:
        pass


# Event kinds passed to the sink: "started", "done", "failed", "slow",
# "cancelled", "tool_failed" (a tool call inside the task errored — fired at
# most once per task so a retry loop doesn't spam repeated notices). `detail`
# carries extra context for the kind (e.g. the failed tool's name for
# "tool_failed"); empty string when not applicable.
EventSink = Callable[[str, Task, str], None]


def _default_sink(kind: str, task: Task, detail: str = "") -> None:
    print(f"[tasks] event: {kind} — {task.id} '{task.title}' {detail}".rstrip(), file=sys.stderr, flush=True)


_event_sink: EventSink = _default_sink


def set_event_sink(sink: EventSink) -> None:
    """Install the callback that reacts to task events (the voice loop uses this
    to queue spoken announcements). Runs on the worker's thread — keep it quick
    and thread-safe (e.g. just enqueue)."""
    global _event_sink
    _event_sink = sink


# Additional, concurrent listeners (each open /ask/stream registers one).
# Unlike the single `_event_sink`, these never replace each other: two users'
# overlapping streams each keep receiving their own tasks' events no matter
# which stream ends first.
_listeners: dict[int, EventSink] = {}
_listeners_lock = threading.Lock()
_listener_seq = 0


def add_event_listener(listener: EventSink) -> int:
    """Register a listener called for EVERY task event (after the main sink).
    Returns a handle for remove_event_listener. Keep it quick + thread-safe."""
    global _listener_seq
    with _listeners_lock:
        _listener_seq += 1
        _listeners[_listener_seq] = listener
        return _listener_seq


def remove_event_listener(handle: int) -> None:
    with _listeners_lock:
        _listeners.pop(handle, None)


def _notify_listeners(kind: str, task: Task, detail: str) -> None:
    with _listeners_lock:
        current = list(_listeners.values())
    for listener in current:
        try:
            listener(kind, task, detail)
        except Exception as exc:  # one bad listener must not starve the rest
            print(f"[tasks] event listener error: {exc}", file=sys.stderr, flush=True)


def registry() -> TaskRegistry:
    return _registry


def task_visible_to_caller(task: Task) -> bool:
    """Whether the effective caller may see/control this in-memory task.

    Mirrors ``user_scope.scope_clause`` owner semantics: the owner sees
    tasks with ``user_id`` NULL (legacy / unbound CLI) or equal to
    ``OWNER_USER_ID``; every other account sees only its own stamped
    tasks. Fail closed — a non-owner never sees a task whose owner is
    missing or mismatched.
    """
    from .. import user_scope

    uid = user_scope.effective_user_id()
    task_uid = getattr(task, "user_id", None)
    if uid == user_scope.OWNER_USER_ID:
        return task_uid is None or task_uid == user_scope.OWNER_USER_ID
    return task_uid is not None and task_uid == uid


def source_is_monitor(source_kind) -> bool:
    """True when a run source is a monitor/scheduled kind (not conversation work)."""
    return normalize_source_kind(source_kind) in MONITOR_SOURCE_KINDS


def task_is_monitor(task) -> bool:
    """True when this task is a monitor / scheduled run rather than conversation
    work — source_kind 'schedule' or 'watcher'. Robust to plain objects (tests
    hand us SimpleNamespace stubs): a missing source_kind reads as 'task'."""
    try:
        return task.is_monitor()
    except AttributeError:
        return getattr(task, "source_kind", "task") in MONITOR_SOURCE_KINDS


def _filter_task_sources(tasks, *, include_monitors: bool, sources) -> list:
    """Apply the caller's source filter to a list of tasks.

    `sources`, when given, is an explicit allow-list of source kinds and wins
    over `include_monitors` (so `sources={'schedule'}` returns ONLY scheduled
    runs). Otherwise monitors are dropped unless `include_monitors` is set —
    the default that every conversation-facing surface uses."""
    if sources is not None:
        wanted = {normalize_source_kind(s) for s in sources}
        return [t for t in tasks if getattr(t, "source_kind", "task") in wanted]
    if include_monitors:
        return list(tasks)
    return [t for t in tasks if not task_is_monitor(t)]


def tasks_for_caller(*, include_monitors: bool = False, sources=None) -> list[Task]:
    """Live registry entries visible to the effective caller.

    By DEFAULT excludes monitor / scheduled runs (source_kind 'schedule' or
    'watcher') — those are not part of any conversation and are surfaced by
    the read-only GET /monitors API instead. Pass include_monitors=True (or an
    explicit `sources` allow-list) to opt in."""
    live = [t for t in _registry.all() if task_visible_to_caller(t)]
    return _filter_task_sources(live, include_monitors=include_monitors, sources=sources)


def get_task_for_caller(task_id: str) -> Task | None:
    """One live task by id, or None if missing / not visible (404 shape)."""
    task = _registry.get(task_id)
    if task is None or not task_visible_to_caller(task):
        return None
    return task


def _emit(kind: str, task: Task, detail: str = "") -> None:
    try:
        _event_sink(kind, task, detail)
    except Exception as exc:  # a bad sink must never take down a worker
        print(f"[tasks] event sink error: {exc}", file=sys.stderr, flush=True)
    _notify_listeners(kind, task, detail)
    try:
        from . import supervisor

        supervisor.notify(kind, task)
    except Exception:
        pass
    # Persistent WebSocket clients (the desktop app) always get lifecycle events,
    # even when no /ask/stream sink is installed — that's the whole point
    # of replacing GET /tasks polling. Best-effort; never take down a worker.
    try:
        from .. import ws_hub

        ws_hub.broadcast_task(kind, task, detail)
    except Exception:
        pass


def _task_error_text(exc: BaseException, task: Task) -> str:
    """The error recorded on a failed task (shown in the app and read back by
    the manager). The run's own "stopped: ..." / "ran out of tool calls ..."
    reports (with DONE/REMAINING) are already written for
    people and pass through; anything else is a raw exception, which a
    non-owner on a production server sees as one plain sentence (the detail
    goes to the server log)."""
    text = str(exc) or exc.__class__.__name__
    if text.lstrip().lower().startswith(("stopped", "ran out of tool calls")):
        return text
    try:
        from .. import user_errors, user_scope

        uid = getattr(task, "user_id", None) or user_scope.OWNER_USER_ID
        return user_errors.for_caller(
            exc, user_errors.TASK_FAILED, user_id=uid, where=f"task {task.id} failed"
        )
    except Exception:
        return text


def _surface_undelivered(task: Task) -> str:
    """If any thoughts arrived too late to be delivered, log them on the
    activity trail and return a short detail string for the completion event.
    Empty string when there are none — callers must not pass a non-empty
    detail in that case (existing event payloads stay byte-identical)."""
    items = [i["text"] for i in task.inbox if not i["delivered"]]
    if not items:
        return ""
    snippet = items[0][:160] + ("..." if len(items[0]) > 160 else "")
    more = f" (+{len(items)-1} more)" if len(items) > 1 else ""
    _registry.add_activity(
        task.id,
        f"your thought arrived after the task ended, not delivered: {snippet}{more}",
    )
    return (
        f"{len(items)} thought(s) from the user arrived after the task ended "
        f"and were not delivered{more}"
    )


def _emit_terminal(kind: str, task: Task, source: str | None = None, conversation_id: str | None = None) -> None:
    """Emit a terminal event, attaching undelivered-thought detail only when
    there actually are undelivered thoughts (no payload change otherwise)."""
    if source and not task.attachments:
        task.attachments = _worker_attachments(source, conversation_id)
    detail = _surface_undelivered(task)
    if detail:
        _emit(kind, task, detail)
    else:
        _emit(kind, task)
    if source:
        _persist_chat_trail(task, source, conversation_id)
    _notify_phone(kind, task, conversation_id)


def _notify_phone(kind: str, task: Task, conversation_id: str | None) -> None:
    """A finished task is also sent to the person's phone, in case the app is
    closed. Her own self-started checks send their note themselves, and a
    cancelled task says nothing. Best-effort."""
    try:
        if kind not in ("done", "failed"):
            return
        if normalize_source_kind(getattr(task, "source_kind", "task")) == "initiative":
            return
        from .. import push, user_scope

        uid = getattr(task, "user_id", None)
        key = str(uid if uid is not None else user_scope.OWNER_USER_ID)
        if kind == "done":
            body = (task.result or "").strip() or "It's finished."
            title = task.title or "Done"
        else:
            body = "That didn't work out. Open the chat to see what happened."
            title = task.title or "aanya"
        push.send_later(key, title, body, conversation_id=conversation_id or getattr(task, "conversation_id", None), kind="task")
    except Exception:
        pass


def _worker_attachments(source: str, conversation_id: str | None) -> list:
    """The files (images, videos, documents) the worker's run attached, read
    from its own exchange. Best-effort: empty on any problem."""
    try:
        from ..logging_store import get_exchange_trace, latest_worker_exchange_id_for_source

        eid = latest_worker_exchange_id_for_source(source, conversation_id)
        if not eid:
            return []
        files = (get_exchange_trace(eid) or {}).get("attachments") or []
        return [f for f in files if isinstance(f, dict) and f.get("id")]
    except Exception:
        return []


_TERMINAL_STATUSES = frozenset(
    {"done", "failed", "cancelled", "canceled", "error", "interrupted"}
)


def dispatch_digest(tasks: list) -> str:
    """Build the live / final status text for a multi-worker manager turn.

    Pure: takes a list of task dicts (id/title/status/result/error, optionally
    activity/current_step/elapsed_seconds) and returns markdown the desktop app
    can show as the assistant message. While any task is still running it says
    what was handed off and, per worker, what it is doing right now plus what it
    has just done; once every task is terminal it consolidates each outcome.
    Empty input → empty string."""
    cleaned: list[dict] = []
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        tid = t.get("id") or t.get("task_id")
        if not tid:
            continue
        cleaned.append(t)
    if not cleaned:
        return ""

    def _status(t: dict) -> str:
        return str(t.get("status") or "").lower()

    def _title(t: dict) -> str:
        return (t.get("title") or t.get("id") or t.get("task_id") or "task").strip()

    def _clip(text, limit: int = 280) -> str:
        """Whitespace-normalize, then shorten on a sentence (or word) boundary
        and mark the elision with "…" — so a truncated value still reads as
        prose instead of a chopped-off fragment."""
        s = " ".join(str(text or "").split())
        if len(s) <= limit:
            return s
        window = s[:limit]
        for stop in (". ", "! ", "? ", "; "):
            cut = window.rfind(stop)
            if cut >= limit // 2:
                return window[: cut + 1].strip() + " …"
        cut = window.rfind(" ")
        if cut > 0:
            window = window[:cut]
        return window.rstrip() + " …"

    def _elapsed(t: dict) -> str:
        """A short "2m 14s" / "1h 03m" label from ``elapsed_seconds``, or "" when
        the caller didn't supply it. Never reads the clock — stays pure."""
        try:
            secs = float(t.get("elapsed_seconds"))
        except (TypeError, ValueError):
            return ""
        if secs < 0:
            return ""
        mins, s = divmod(int(secs), 60)
        hours, mins = divmod(mins, 60)
        if hours:
            return f"{hours}h {mins:02d}m"
        if mins:
            return f"{mins}m {s:02d}s"
        return f"{s}s"

    def _recent(t: dict, n: int = 2) -> list[str]:
        """The last few distinct, non-empty activity lines, oldest→newest."""
        raw = t.get("activity") or t.get("recent_activity") or []
        seen: list[str] = []
        for entry in raw:
            if isinstance(entry, str):
                text = entry
            elif isinstance(entry, dict):
                text = entry.get("message") or entry.get("text") or ""
            else:
                text = ""
            text = " ".join(str(text).split())
            if text and text not in seen:
                seen.append(text)
        return seen[-n:] if n else []

    # Plain words for a helper's latest step: the same vocabulary the desktop
    # app uses (renderer/plain-words.js), so the saved summary reads like the
    # live view did. Notes a helper wrote ("note: …") are already plain.
    _PLAIN_STEPS = (
        ("web search", "Searching the web"), ("web fetch", "Reading a web page"),
        ("browser navigate", "Opening a web page"), ("browser", "Using a web page"),
        ("cursor agent", "Writing code"), ("claude code", "Writing code"),
        ("run shell", "Working on the Mac"), ("terminal", "Working on the Mac"),
        ("read file", "Reading a file"), ("composio", "Working in your apps"),
        ("consult", "Getting a second opinion"), ("wait for", "Waiting for something to finish"),
    )

    def _plain_step(line: str) -> str:
        text = " ".join(str(line or "").split())
        if not text:
            return ""
        if text.lower().startswith("note:"):
            return text[5:].strip()
        low = text.lower()
        if low.startswith("using ") or " done — " in low or " failed — " in low:
            for key, phrase in _PLAIN_STEPS:
                if key in low:
                    return phrase
            return "Working on it"
        return text

    def _state_word(t: dict) -> str:
        st = _status(t) or "running"
        return {"started": "starting", "queued": "waiting to start", "running": "working"}.get(st, st)

    def _running_block(t: dict) -> str:
        title = _title(t)
        elapsed = _elapsed(t)
        head = f"… **{title}** — {_state_word(t)}" + (f" · {elapsed}" if elapsed else "")
        now = t.get("current_step")
        now = " ".join(str(now).split()) if now else (_recent(t, 1) or [""])[-1]
        now = _plain_step(now)
        return head + (f"\n   {_clip(now, 200)}" if now else "")

    def _finished_block(t: dict) -> str:
        title = _title(t)
        st = _status(t)
        tail = f" · {_elapsed(t)}" if _elapsed(t) else ""
        if st == "done":
            body = _clip(t.get("result"), 700)
            return f"✓ **{title}** — done{tail}" + (f"\n{body}" if body else "")
        if st == "failed":
            return (
                f"**{title}** — didn't finish{tail}: "
                f"{_clip(t.get('error') or 'no reason was given', 400)}"
            )
        if st in ("cancelled", "canceled"):
            return f"**{title}** — stopped{tail}"
        if st == "interrupted":
            return f"**{title}** — interrupted when aanya restarted, before it finished{tail}"
        return f"**{title}** — {st or 'done'}{tail}"

    active = [t for t in cleaned if _status(t) not in _TERMINAL_STATUSES]
    finished = [t for t in cleaned if _status(t) in _TERMINAL_STATUSES]

    # Single finished helper: its own result is the message.
    if not active and len(cleaned) == 1:
        only = cleaned[0]
        if _status(only) == "done" and only.get("result"):
            return str(only["result"])
        if _status(only) == "failed" and only.get("error"):
            return f"I couldn't finish this: {only['error']}"
        if _status(only) in ("cancelled", "canceled"):
            return f"Stopped: **{_title(only)}**."

    total, n_active, n_finished = len(cleaned), len(active), len(finished)
    helpers = "a helper" if total == 1 else f"{total} helpers"

    if n_active:
        if n_finished:
            opening = f"Handed this to {helpers}: **{n_finished}** done, **{n_active}** still working."
        else:
            opening = f"Handed this to {helpers}. Still working on it."
    else:
        opening = "All done." if total == 1 else f"All {total} are finished."

    blocks = [_finished_block(t) for t in finished]
    blocks += [_running_block(t) for t in active]
    return "\n\n".join([opening, *blocks])


def _task_elapsed_seconds(task: Task) -> float | None:
    """Round a live task's elapsed seconds for the digest, or None when it can't
    be read (e.g. it never started). Purely a READ of the Task — this never
    changes what is persisted, only enriches what the digest can say."""
    try:
        return round(task.elapsed_seconds(), 1)
    except Exception:
        return None


def _persist_chat_trail(task: Task, source: str, conversation_id: str | None) -> None:
    """Write this worker's activity + result onto the conversation so an app
    reload shows the real breakdown instead of the manager's 'started' ack.

    When several workers share one manager turn, ``outcome`` is a live digest
    of every task on that turn (running / done / failed) — updated as each
    worker finishes — so a reload never resurrects the stale "N workers on it"
    ack. Best-effort: a DB blip must never affect the actual task.

    OWNERSHIP: a task may only ever write its trail/outcome onto a conversation
    it is genuinely owned by. The worker's own exchange row is looked up by
    (source, conversation_id) — see latest_worker_exchange_id_for_source — so a
    task with NO conversation (a watcher / schedule / any dispatch not started
    from a chat thread) can never land on a conversation's exchange, however
    often task ids/titles have been reused across restarts. Such a task may
    still persist to its own conversation-less source record.
    """
    try:
        from ..logging_store import (
            find_parent_exchange_for_task,
            get_exchange_trace,
            latest_worker_exchange_id_for_source,
            merge_exchange_trace,
        )
    except Exception:
        return
    status = task.status.value if hasattr(task.status, "value") else str(task.status)
    activity_entries = [
        {"text": a.get("message", ""), "task_id": task.id}
        for a in (task.activity or [])
        if a.get("message")
    ]
    task_payload = {
        "id": task.id,
        "task_id": task.id,
        "title": task.title,
        "status": status,
        "result": task.result,
        "error": task.error,
        "elapsed_seconds": _task_elapsed_seconds(task),
        "activity": activity_entries,
    }
    if task.attachments:
        task_payload["attachments"] = list(task.attachments)
    patch = {"tasks": [task_payload]}
    if activity_entries:
        patch["activity"] = activity_entries

    # Per-worker exchange: keep a simple single-task outcome (its own result).
    worker_outcome = None
    if status == "done" and task.result:
        worker_outcome = task.result
    elif status == "failed" and task.error:
        worker_outcome = f"I couldn't finish this: {task.error}"
    worker_patch = dict(patch)
    if worker_outcome:
        worker_patch["outcome"] = worker_outcome

    try:
        worker_eid = latest_worker_exchange_id_for_source(source, conversation_id)
        if worker_eid:
            merge_exchange_trace(worker_eid, worker_patch)
        if conversation_id:
            parent_eid = find_parent_exchange_for_task(conversation_id, task.id)
            if parent_eid and parent_eid != worker_eid:
                # Merge this task first, then rebuild the digest from the
                # full task list now on the parent (includes siblings).
                merge_exchange_trace(parent_eid, patch)
                try:
                    existing = get_exchange_trace(parent_eid) or {}
                    all_tasks = list(existing.get("tasks") or [])
                except Exception:
                    all_tasks = [task_payload]
                digest = dispatch_digest(all_tasks)
                if digest:
                    merge_exchange_trace(parent_eid, {"outcome": digest})
    except Exception:
        pass


def dispatch(
    title: str,
    request: str,
    voice: bool = True,
    source_kind: str = "task",
    resumed_from: int | None = None,
    conversation_id: str | None = None,
    kind: str = "general",
) -> Task:
    """Create a task and start it in the background. Returns immediately.
    kind: "general" (default) or "code" — a code task runs with
    core.run(profile="code") so the worker delegates implementation to a
    coding agent instead of hand-editing files (see core._HandWorkGuard).
    source_kind tags the run's `source` (default 'task'; the scheduler passes
    'schedule' so scheduled runs are attributed as scheduled, not conversation).
    resumed_from, when set, links this task's durable row back to the earlier
    (interrupted) task's durable id it's continuing — see resume_task.
    conversation_id, when set, is passed through to the worker's core.run so
    its exchange (and the final result) land in the same chat thread the
    manager turn that dispatched it belongs to — that's what lets the app
    reload a background-task outcome instead of staying stuck on 'started'."""
    source_kind = normalize_source_kind(source_kind)
    _sweep_orphans_once()
    # Capture the caller's identity HERE (this thread still carries the
    # request-scoped ContextVar) and pass it into the worker. A bare
    # threading.Thread starts with an empty context, so without this a
    # non-owner-dispatched background task would assemble context / stamp
    # exchanges / derive memories as the owner. None is fine — set_current
    # with None is a no-op relative to the unbound default (owner), so CLI /
    # scheduler / watcher / owner callers keep today's behaviour. Also stored
    # on the in-memory Task so list_tasks / GET /tasks / /ws can filter by
    # owner without waiting for the durable-shadow row.
    from .. import user_scope

    caller_user_id = user_scope.current_user_id()
    task = _registry.create(
        title=title,
        request=request,
        conversation_id=conversation_id,
        source_kind=source_kind,
        kind=kind,
    )
    task.user_id = caller_user_id
    try:
        # A task started from the phone reports in a form that can be skimmed.
        from .. import client_surface

        task.client_surface = client_surface.current()
    except Exception:
        task.client_surface = None
    try:
        from .. import origin_device

        task.origin_device = origin_device.current()
    except Exception:
        pass
    source = f"{source_kind}:{task.id}:{task.title}"
    _persist(task, source, resumed_from=resumed_from)
    # Production: a user past today's allowance gets a FAILED task with the
    # reason instead of new work (start_task checks first and says so up
    # front; this catches schedules/watchers/resume). Dev: check() is a no-op.
    from .. import quota as _quota

    try:
        _quota.check()
    except _quota.QuotaExceeded as exc:
        import time as _time

        _registry.update(task.id, status=TaskStatus.FAILED, error=exc.message, finished_at=_time.time())
        _persist(task, source)
        _emit_terminal("failed", task, source, conversation_id)
        return task
    # Put the task under the manager mission that started it, so the manager
    # keeps checking in on it while it runs (tasks/supervisor.py).
    if source_kind == "task":
        try:
            from . import supervisor

            supervisor.attach(task)
        except Exception as exc:
            print(f"[tasks] supervisor attach failed: {exc}", file=sys.stderr, flush=True)
    # Attribute this task to any active /ask/stream session on this thread so
    # the worker's later status lines reach the client that spawned it.
    try:
        from .. import activity

        activity.note_task(task.id)
    except Exception:
        pass
    thread = threading.Thread(
        target=_run_task,
        args=(task, voice, source_kind, source, conversation_id, caller_user_id),
        daemon=True,
    )
    thread.start()
    return task


def _run_task(
    task: Task,
    voice: bool,
    source_kind: str = "task",
    source: str | None = None,
    conversation_id: str | None = None,
    caller_user_id=None,
) -> None:
    from .. import user_scope

    # Re-bind on THIS thread — mirroring server.py ask_stream._run. Passing
    # None leaves the ContextVar unbound (owner default), same as before.
    _user_token = user_scope.set_current_user_id(caller_user_id)
    try:
        from .. import origin_device

        origin_device.set_current(getattr(task, "origin_device", None))
    except Exception:
        pass
    try:
        _run_task_body(task, voice, source_kind, source, conversation_id)
    finally:
        user_scope.reset_current_user_id(_user_token)


def _run_task_body(
    task: Task,
    voice: bool,
    source_kind: str = "task",
    source: str | None = None,
    conversation_id: str | None = None,
) -> None:
    import time

    source = source or f"{source_kind}:{task.id}:{task.title}"

    from .. import busy_marker

    # Blocks here (task stays QUEUED) until a slot frees — globally AND within
    # this user's share (see _Scheduler).
    slot_user = _slot_user(task)
    stop_updates = lambda: None  # replaced once the task is running
    _scheduler.acquire(slot_user)
    try:
        # Tell the auto-reloader real work is in flight for the ENTIRE task —
        # not just the core.run() call (which sets its own busy marker too, so
        # this nests harmlessly), but also the tail that marks the task DONE,
        # persists it, runs the reviewer, and SPEAKS the result. core.run
        # returning drops its own marker to zero, and a reload that had been
        # deferred for the whole task then fired in that millisecond gap,
        # wiping the in-memory task and losing the result before it surfaced.
        # Holding it here keeps the marker >= 1 until the result is fully out.
        busy_marker.enter()
        # Opportunistic cleanup of orphaned/idle worker sessions left behind if
        # a previous process exited hard. Best-effort — never load-bearing.
        try:
            from ..terminal.sessions import reap_stale

            reap_stale()
        except Exception:
            pass

        # If the user cancelled while it was queued, abort before doing any work.
        if task.cancel_event.is_set():
            _registry.update(task.id, status=TaskStatus.CANCELLED, finished_at=time.time())
            _persist(task, source)
            _emit_terminal("cancelled", task, source, conversation_id)
            return

        _registry.update(task.id, status=TaskStatus.RUNNING, started_at=time.time())
        _persist(task, source)
        _emit("started", task)  # terminal-only banner (not spoken); groups the worker's output
        task_progress.set_current(task.id)  # lets task_progress find this task from tool calls

        watchdog = threading.Timer(_WATCHDOG_SECONDS, _emit, args=("slow", task))
        watchdog.daemon = True
        watchdog.start()
        # Plain-words progress updates while it runs (tasks/updates.py).
        from . import updates as task_updates

        stop_updates = task_updates.watch(task)

        # Production-only safety cap (see module docstring). timed_out lets the
        # result handling below report "exceeded the maximum run time" instead
        # of the user-cancel outcome that cancel_event.set() would otherwise mean.
        timed_out = threading.Event()
        max_timer = None
        max_s = _worker_max_seconds()
        if max_s > 0:
            def _expire() -> None:
                timed_out.set()
                task.cancel_event.set()

            max_timer = threading.Timer(max_s, _expire)
            max_timer.daemon = True
            max_timer.start()

        # Imported lazily to avoid a circular import (core -> tools -> runner).
        from ..core import run as core_run

        # A worker can silently try a bad/nonexistent tool, hit "error:", and
        # switch approach with nothing audible to show for it. Speak the FIRST
        # such failure per task (a heads-up, not a play-by-play — a retry loop
        # failing repeatedly shouldn't spam the user with the same notice).
        failure_announced = False

        def _on_tool_start(tool_name: str) -> None:
            # Live activity, for free, for every task — no worker cooperation
            # needed. task_progress (below) lets a worker add richer notes on
            # top of this, but this alone already answers "what's it doing".
            _registry.add_activity(task.id, f"using {tool_name.replace('_', ' ')}...")

        def _on_tool_result(tool_name: str, result: str) -> None:
            nonlocal failure_announced
            failed = result.startswith("error:") or result.startswith("refused:")
            snippet = result.strip().replace("\n", " ")
            if len(snippet) > 160:
                snippet = snippet[:157] + "..."
            outcome = "failed" if failed else "done"
            _registry.add_activity(task.id, f"{tool_name.replace('_', ' ')} {outcome} — {snippet}")
            if failed and not failure_announced:
                failure_announced = True
                _emit("tool_failed", task, tool_name)

        def _thought_source() -> list[str]:
            return _registry.drain_thoughts(task.id)

        run_kwargs = {
            "voice": voice,
            "source": source,
            "cancel_event": task.cancel_event,
            "thought_source": _thought_source,
            "exclude_tools": MANAGER_ONLY_TOOLS,
            "on_tool_start": _on_tool_start,
            "on_tool_result": _on_tool_result,
        }
        if conversation_id is not None:
            run_kwargs["conversation_id"] = conversation_id
        if getattr(task, "kind", "general") == "code":
            run_kwargs["profile"] = "code"
        # Same kind of work as several expensive earlier tasks? Tell the worker,
        # with the numbers, so it reuses or builds something reusable instead of
        # re-deriving the whole procedure by hand again (tasks/repetition.py).
        brief = task.request
        try:
            from . import repetition

            note = repetition.brief_note(task.id, task.title, task.request)
        except Exception:
            note = None
        if note:
            brief = f"{note}\n\n---\n\n{task.request}"
            _registry.add_activity(
                task.id, "same kind of work as earlier tasks: told to reuse or build a reusable script first"
            )
        # A coding agent running for many minutes is one step; it checks this
        # inbox while it runs so a message about the code reaches it now.
        from . import live_thoughts

        _inbox_token = live_thoughts.bind(live_thoughts.Inbox(
            pending=lambda: _registry.has_undelivered(task.id),
            drain=lambda: _registry.drain_thoughts(task.id),
        ))
        try:
            from .. import client_surface as _client_surface

            _client_surface.set_current(getattr(task, "client_surface", None))
            result = core_run(
                brief,
                **run_kwargs,
            )
        except Exception as exc:
            live_thoughts.reset(_inbox_token)
            watchdog.cancel()
            if max_timer is not None:
                max_timer.cancel()
            _registry.update(
                task.id, status=TaskStatus.FAILED, error=_task_error_text(exc, task),
                finished_at=time.time(),
            )
            _persist(task, source)
            _emit_terminal("failed", task, source, conversation_id)
            return

        live_thoughts.reset(_inbox_token)
        watchdog.cancel()
        if max_timer is not None:
            max_timer.cancel()
        if timed_out.is_set():
            _registry.update(
                task.id, status=TaskStatus.FAILED,
                error=f"stopped: exceeded the maximum run time ({max_s // 60} minutes)",
                finished_at=time.time(),
            )
            _persist(task, source)
            _emit_terminal("failed", task, source, conversation_id)
        elif task.cancel_event.is_set():
            _registry.update(task.id, status=TaskStatus.CANCELLED, finished_at=time.time())
            _persist(task, source)
            _emit_terminal("cancelled", task, source, conversation_id)
        elif not (result or "").strip():
            # Defence in depth behind core's own empty-reply handling: a worker
            # that ends with NOTHING has not finished — surfacing that as
            # "done" (with an empty result the user never sees) hid a real
            # 13-minute run whose model went silent at the end.
            _registry.update(
                task.id, status=TaskStatus.FAILED,
                error="the worker ended without producing any result (empty reply from the model)",
                finished_at=time.time(),
            )
            _persist(task, source)
            _emit_terminal("failed", task, source, conversation_id)
        elif _is_media_task(task, _worker_attachments(source, conversation_id)):
            # A video/image/deck deliverable can't be judged from its text —
            # skip review for those only.
            _registry.update(task.id, status=TaskStatus.DONE, result=result, finished_at=time.time())
            _persist(task, source)
            _emit_terminal("done", task, source, conversation_id)
        elif _is_read_only_errand(task, source):
            _registry.update(task.id, status=TaskStatus.DONE, result=result, finished_at=time.time())
            _persist(task, source)
            _emit_terminal("done", task, source, conversation_id)
        else:
            # Every task ends by checking it actually worked: an independent,
            # cheap reviewer pass over the result (catches fabrication, over-
            # confidence, and a success claimed without the real effect being
            # verified). A severe concern is handed to adjudication, which has
            # tools to re-check the real state the reviewer couldn't.
            from .review import SEVERE, adjudicate, record_outcome_lesson, review

            _registry.add_activity(task.id, "independent review in progress...")
            _emit("reviewing", task)  # visible + spoken: the reviewer is now checking this
            # What the person said after this task started can override its
            # brief (they approved something it was told not to touch, or
            # said they're away); the reviewer must judge against that.
            brief = task.request
            try:
                from ..memory import history as _history

                later = _history.user_messages_since(
                    conversation_id, float(getattr(task, "started_at", 0) or getattr(task, "created_at", 0) or 0))
                if later:
                    brief += ("\n\nWhat the person said in the conversation after this task started "
                              "(it overrides the brief where they conflict):\n"
                              + "\n".join(f"- {q.strip()[:600]}" for q in later))
            except Exception:
                pass
            verdict, severity, note = review(brief, result)
            rechecked = False
            # Severe concern -> hand it back to aanya (developer answering a
            # reviewer) to fix or push back before the user hears the result,
            # and record a durable lesson so the mistake compounds.
            if verdict == "concerns" and severity in SEVERE:
                record_outcome_lesson(task.request, note)
                if task.cancel_event.is_set():
                    _registry.update(task.id, status=TaskStatus.CANCELLED, finished_at=time.time())
                    _persist(task, source)
                    _emit_terminal("cancelled", task, source, conversation_id)
                    return
                # The files belong to the run that made them. Adjudication logs
                # a second exchange under the same source, and the terminal
                # lookup reads only the newest one, so collect them first.
                made = _worker_attachments(source, conversation_id)
                result = adjudicate(
                    brief, result, note, source=source,
                    conversation_id=conversation_id,
                )
                rechecked = True
                seen = {f["id"] for f in made}
                made += [
                    f for f in _worker_attachments(source, conversation_id)
                    if f["id"] not in seen
                ]
                if made:
                    task.attachments = made
            _registry.update(
                task.id,
                status=TaskStatus.DONE,
                result=result,
                review=(verdict, severity, note),
                rechecked=rechecked,
                finished_at=time.time(),
            )
            _persist(task, source)
            _emit_terminal("done", task, source, conversation_id)
    finally:
        # Released last: the reloader stays deferred through result surfacing
        # AND the pty teardown below, so nothing is interrupted mid-cleanup.
        busy_marker.leave()
        # Each background task gets its own PTY session (keyed by task id);
        # tear it down here so a long-running process started mid-task can't
        # outlive the worker. No-op if the task never opened one.
        try:
            from ..terminal.sessions import teardown_for_task

            teardown_for_task(task.id)
        except Exception as exc:
            print(
                f"[tasks] terminal session teardown error for {task.id}: {exc}",
                file=sys.stderr,
                flush=True,
            )
        stop_updates()
        task_progress.set_current(None)
        _scheduler.release(slot_user)
