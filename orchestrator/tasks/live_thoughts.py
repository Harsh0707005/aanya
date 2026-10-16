"""Messages for a task that arrive while one long tool call is running.

A worker reads its inbox between steps (core._run_loop's thought_source). A
Cursor or Claude Code call is ONE step that can run for many minutes, so a
message about the code being written used to wait until the agent finished —
and then the work had to be redone. The runner binds the task's inbox here;
the coding-agent tools check it while their agent runs, and when a message
arrives they stop the agent and resume the same session with it (the agent
keeps everything it had done).

A ContextVar, so it follows the worker into the tool-pool threads core uses
(copy_context) and never leaks across tasks.
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass
from typing import Callable


@dataclass
class Inbox:
    pending: Callable[[], bool]
    drain: Callable[[], list[str]]


_current: contextvars.ContextVar[Inbox | None] = contextvars.ContextVar("aanya_live_thoughts", default=None)


def bind(inbox: Inbox | None):
    return _current.set(inbox)


def reset(token) -> None:
    try:
        _current.reset(token)
    except Exception:
        pass


def current() -> Inbox | None:
    return _current.get()


def pending() -> bool:
    inbox = _current.get()
    if inbox is None:
        return False
    try:
        return bool(inbox.pending())
    except Exception:
        return False


def drain() -> list[str]:
    inbox = _current.get()
    if inbox is None:
        return []
    try:
        return [t for t in inbox.drain() if t]
    except Exception:
        return []


def continuation_prompt(thoughts: list[str]) -> str:
    """What the resumed agent is told: the new message(s), then carry on."""
    lines = "\n".join(f"- {t}" for t in thoughts)
    return (
        "I stopped you because the person sent a message about this work while you were "
        f"running:\n{lines}\n\n"
        "Take it into account and carry on with the task from where you are. Check what "
        "you already changed rather than starting over, and adjust it if the message "
        "changes what's needed. When you're done, report as you would have."
    )
