"""In-memory registry of background tasks (workers) the manager has dispatched.

Thread-safe: the voice/manager thread reads it while worker threads update it.
In-memory only for now — tasks do not survive a process restart.
"""

import itertools
import threading
import time
from dataclasses import dataclass, field
from enum import Enum


class TaskStatus(str, Enum):
    QUEUED = "queued"      # created, waiting for a free slot (cap is 5)
    RUNNING = "running"    # actively executing in a worker thread
    DONE = "done"          # finished successfully
    FAILED = "failed"      # raised / errored
    CANCELLED = "cancelled"  # cancelled by the user (never automatically)


_TERMINAL = {TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED}

# The three run sources a task can have. "task" is the default — a normal
# background worker dispatched from a conversation. "schedule" is a scheduled
# job fired by schedules/runner, "watcher" is a monitor event fired by
# watchers/manager. The two monitor kinds are NOT conversation work: they must
# never surface in a conversation's task list or live stream (see
# tasks.runner.MONITOR_SOURCE_KINDS and the filters in server.py / ws_hub.py).
# Defined in this lowest layer so every consumer shares one definition.
SOURCE_KINDS = ("task", "schedule", "watcher")
MONITOR_SOURCE_KINDS = frozenset({"schedule", "watcher"})


def normalize_source_kind(source_kind) -> str:
    """Coerce anything to one of the three known kinds. A missing / None /
    unknown value reads as "task" — backwards compatible with every task
    created before source_kind existed, and with a plain object (a test stub)
    that simply has no such attribute."""
    kind = str(source_kind or "").strip().lower()
    return kind if kind in SOURCE_KINDS else "task"

# How many recent activity entries a task keeps. Bounded so a long worker
# can't unbounded-grow memory; old entries drop first. Sized for the app
# task-inspection drawer (and task_status) to show a useful live trail.
_MAX_ACTIVITY = 80

# Throttle incremental conversation-trace writes: at most one merge per
# task every N seconds (the terminal persist still writes the full trail).
_PERSIST_MIN_INTERVAL_S = 4.0
_last_persist_at: dict[str, float] = {}
_persist_lock = threading.Lock()


def _persist_activity_line(conversation_id: str, task_id: str, message: str) -> None:
    """Best-effort: append one activity line onto the parent exchange so a
    an app reload mid-task still shows the thoughts/log stream."""
    now = time.monotonic()
    with _persist_lock:
        last = _last_persist_at.get(task_id, 0.0)
        if now - last < _PERSIST_MIN_INTERVAL_S:
            return
        _last_persist_at[task_id] = now
    try:
        from ..logging_store import find_parent_exchange_for_task, merge_exchange_trace
    except Exception:
        return
    try:
        parent_eid = find_parent_exchange_for_task(conversation_id, task_id)
        if not parent_eid:
            return
        merge_exchange_trace(parent_eid, {
            "activity": [{"text": message, "task_id": task_id}],
            "tasks": [{
                "id": task_id,
                "task_id": task_id,
                "status": "running",
                "activity": [{"text": message, "task_id": task_id}],
            }],
        })
    except Exception:
        pass


@dataclass
class Task:
    id: str
    title: str          # short human label, written by the manager, for announcements
    request: str        # the actual instruction the worker's core.run executes
    # Chat thread the manager turn that dispatched this task belonged to —
    # The app uses it to map a WS completion event back to the right
    # conversation even after the originating /ask/stream has ended.
    conversation_id: str | None = None
    # What kind of run this is: "task" (default — a normal conversation-owned
    # background worker), "schedule" (a scheduled job) or "watcher" (a monitor
    # event). Normalised on the way in; an unknown/missing value is "task".
    source_kind: str = "task"
    # What KIND of work this is: "general" or "code" (implementing/changing
    # code in a repository). A code task runs core.run with profile="code",
    # which makes the worker delegate the implementation to a coding agent
    # instead of hand-editing files through the shell.
    kind: str = "general"
    status: TaskStatus = TaskStatus.QUEUED
    result: str | None = None
    error: str | None = None
    # Set by the independent reviewer sub-agent after a task completes:
    # (verdict, severity, note) — verdict 'ok'|'concerns', severity
    # ''|'minor'|'major'|'critical'.
    review: tuple[str, str, str] | None = None
    # True if a severe concern was handed back to aanya and the result was
    # re-checked (fixed or defended) before being reported.
    rechecked: bool = False
    # Files the worker's run attached (outbound_files), filled when it ends.
    attachments: list = field(default_factory=list)
    # The manager mission this task belongs to (tasks/supervisor.py), if any.
    mission_id: str | None = None
    # Set while the worker is waiting for the person to answer a question
    # card (tools/ask_user.py): the question text. Not stalled, not working.
    waiting_input: str | None = None
    # The latest plain-words progress update sent to the person
    # (tasks/updates.py): {"text", "at", "elapsed_seconds"}.
    update: dict | None = None
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    # Set ONLY when the user asks to cancel — never by the manager on its own.
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    # Live "what's it doing" log: [{"ts": float, "message": str}, ...], oldest
    # first, capped at _MAX_ACTIVITY. Populated automatically (one entry per
    # tool call, via runner._run_task's on_tool_start/on_tool_result hooks) and
    # optionally enriched by the worker itself via the task_progress tool.
    # Survives past a terminal status, so "what did it just finish doing" still
    # answers something after done/failed/cancelled.
    activity: list[dict] = field(default_factory=list, repr=False)
    # Per-task thought inbox (hint mode): ordered list of
    # {"text": str, "delivered": bool, "ts": float}. The manager posts via
    # send_thought; the worker drains at the top of each loop turn. In-memory
    # only — same lifetime as cancel_event (does not survive a restart).
    inbox: list[dict] = field(default_factory=list, repr=False)

    def is_terminal(self) -> bool:
        return self.status in _TERMINAL

    def is_monitor(self) -> bool:
        """True for a scheduled / watcher run — one that is NOT part of any
        conversation and must be kept out of conversation-facing surfaces."""
        return self.source_kind in MONITOR_SOURCE_KINDS

    def elapsed_seconds(self) -> float:
        end = self.finished_at or time.time()
        start = self.started_at or self.created_at
        return max(0.0, end - start)

    def summary(self) -> dict:
        """Compact, human/LLM-friendly view (no threading internals)."""
        now = time.time()
        undelivered_count = sum(1 for i in self.inbox if not i["delivered"])
        if self.is_terminal():
            thoughts = {"pending": 0, "undelivered": undelivered_count}
        else:
            thoughts = {"pending": undelivered_count, "undelivered": 0}
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status.value,
            "conversation_id": self.conversation_id,
            "source_kind": self.source_kind,
            "elapsed_seconds": round(self.elapsed_seconds(), 1),
            "result": self.result,
            "error": self.error,
            "attachments": list(self.attachments),
            # Most recent activity message, or None if nothing's been posted
            # yet (e.g. still queued, or a task that made no tool calls).
            "current_step": self.activity[-1]["message"] if self.activity else None,
            "recent_activity": [
                {"seconds_ago": round(max(0.0, now - a["ts"]), 1), "message": a["message"]}
                for a in self.activity
            ],
            "thoughts": thoughts,
            "update": (self.update or {}).get("text") if not self.is_terminal() else None,
            # The step it is on, in plain words (now_line.py).
            "now": getattr(self, "now", None) if not self.is_terminal() else None,
        }


class TaskRegistry:
    def __init__(self) -> None:
        self._tasks: dict[str, Task] = {}
        self._lock = threading.Lock()
        self._counter: itertools.count | None = None

    def _next_number(self) -> int:
        # Started on first use, above every id saved before, so a restart never
        # hands out an id an older message already shows (see
        # store.highest_local_number). Not at import: tests and tools that
        # import this never touch the database.
        if self._counter is None:
            start = 1
            try:
                from orchestrator.tasks import store

                start = store.highest_local_number() + 1
            except Exception:
                start = 1
            self._counter = itertools.count(max(1, start))
        return next(self._counter)

    def create(
        self,
        title: str,
        request: str,
        conversation_id: str | None = None,
        source_kind: str = "task",
        kind: str = "general",
    ) -> Task:
        with self._lock:
            task_id = f"t{self._next_number()}"
            task = Task(
                id=task_id,
                title=title.strip(),
                request=request,
                conversation_id=conversation_id,
                source_kind=normalize_source_kind(source_kind),
                kind=(kind or "general").strip().lower() if (kind or "").strip().lower() in ("code", "general") else "general",
            )
            self._tasks[task_id] = task
            return task

    def get(self, task_id: str) -> Task | None:
        with self._lock:
            return self._tasks.get(task_id)

    def all(self) -> list[Task]:
        with self._lock:
            return list(self._tasks.values())

    def active(self) -> list[Task]:
        with self._lock:
            return [t for t in self._tasks.values() if not t.is_terminal()]

    def update(self, task_id: str, **fields) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return
            for key, value in fields.items():
                setattr(task, key, value)

    def add_activity(self, task_id: str, message: str) -> bool:
        """Append one live-progress entry to a task's activity log. Cheap
        (a list append under the existing lock) and safe to call from any
        thread, including a tool-call pool thread. Returns False if the task
        doesn't exist (e.g. it raced with something else), so callers can
        report that rather than silently no-op."""
        message = (message or "").strip()
        if not message:
            return False
        conversation_id = None
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return False
            self._append_activity_unlocked(task, message)
            conversation_id = task.conversation_id
        try:
            from .. import ws_hub

            ws_hub.broadcast_task_log(task_id, message[:300])
        except Exception:
            pass
        # Persist incrementally onto the conversation so a reload mid-task
        # (or after a crash before the terminal merge) still shows the log.
        if conversation_id:
            try:
                _persist_activity_line(conversation_id, task_id, message[:300])
            except Exception:
                pass
        return True

    def _append_activity_unlocked(self, task: Task, message: str) -> None:
        """Caller must already hold self._lock."""
        task.activity.append({"ts": time.time(), "message": message[:300]})
        if len(task.activity) > _MAX_ACTIVITY:
            del task.activity[: len(task.activity) - _MAX_ACTIVITY]

    def post_thought(self, task_id: str, text: str) -> dict:
        """Append a thought to a task's inbox. Even for a terminal task the
        thought is recorded (as undelivered) — never silently dropped.
        Returns {"found": bool, "terminal": bool}; {"found": False} alone
        when the id isn't in the registry."""
        text = (text or "").strip()
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return {"found": False}
            terminal = task.is_terminal()
            task.inbox.append({"text": text, "delivered": False, "ts": time.time()})
            return {"found": True, "terminal": terminal}

    def has_undelivered(self, task_id: str) -> bool:
        """Whether a running task has a thought it hasn't read yet. Doesn't
        mark anything delivered (tasks/live_thoughts.py polls this while a
        coding agent runs)."""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.is_terminal():
                return False
            return any(not e["delivered"] for e in task.inbox)

    def drain_thoughts(self, task_id: str) -> list[str]:
        """Mark every undelivered inbox entry delivered and return their
        texts FIFO. Cheap (lock + list walk). Returns [] if the task is
        missing, already terminal (late thoughts stay undelivered), or the
        inbox is empty — so a task that never receives thoughts is a no-op."""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.is_terminal():
                return []
            out: list[str] = []
            for entry in task.inbox:
                if entry["delivered"]:
                    continue
                entry["delivered"] = True
                text = entry["text"]
                out.append(text)
                snippet = text[:160] + ("..." if len(text) > 160 else "")
                self._append_activity_unlocked(task, f"delivered your thought: {snippet}")
            return out
