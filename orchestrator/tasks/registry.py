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


@dataclass
class Task:
    id: str
    title: str          # short human label, written by the manager, for announcements
    request: str        # the actual instruction the worker's core.run executes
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
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    # Set ONLY when the user asks to cancel — never by the manager on its own.
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def is_terminal(self) -> bool:
        return self.status in _TERMINAL

    def elapsed_seconds(self) -> float:
        end = self.finished_at or time.time()
        start = self.started_at or self.created_at
        return max(0.0, end - start)

    def summary(self) -> dict:
        """Compact, human/LLM-friendly view (no threading internals)."""
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status.value,
            "elapsed_seconds": round(self.elapsed_seconds(), 1),
            "result": self.result,
            "error": self.error,
        }


class TaskRegistry:
    def __init__(self) -> None:
        self._tasks: dict[str, Task] = {}
        self._lock = threading.Lock()
        self._counter = itertools.count(1)

    def create(self, title: str, request: str) -> Task:
        with self._lock:
            task_id = f"t{next(self._counter)}"
            task = Task(id=task_id, title=title.strip(), request=request)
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
