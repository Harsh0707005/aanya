"""Tells the `task_progress` tool which background task it's running inside.

Mirrors `memory.scratchpad`'s ContextVar pattern: `runner._run_task` sets the
current task id once, in the worker's own thread, before calling `core.run`.
A ContextVar (not a plain module variable) is what makes this safe under
`core._run_parallel`'s ThreadPoolExecutor — pool threads don't inherit thread
state, but they DO inherit a copied context (`contextvars.copy_context().run`),
so a tool call made concurrently with others in the same task still finds the
right task id.

The foreground manager never sets this, so it stays None there — a call to
task_progress from the manager itself correctly reports "no active task".
"""

import contextvars

_current_task_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "current_task_id", default=None
)


def set_current(task_id: str | None) -> None:
    _current_task_id.set(task_id)


def current_task_id() -> str | None:
    return _current_task_id.get()
