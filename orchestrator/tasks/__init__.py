"""Background task subsystem: the manager dispatches work to worker threads
that run the normal agent loop, while the manager/voice loop stays responsive."""

from .registry import Task, TaskRegistry, TaskStatus
from .runner import MANAGER_ONLY_TOOLS, dispatch, registry, set_event_sink

__all__ = [
    "Task",
    "TaskRegistry",
    "TaskStatus",
    "dispatch",
    "registry",
    "set_event_sink",
    "MANAGER_ONLY_TOOLS",
]
