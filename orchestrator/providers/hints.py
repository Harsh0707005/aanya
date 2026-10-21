"""Per-run hints a provider adapter may read — things the core knows about
the run (how much thinking the request deserves) that the fixed
``ModelProvider.complete(messages, tools, system)`` signature does not carry.

A ContextVar, so a hint set in core.run reaches the adapter on that thread
and in the tool pool threads it spawns (they copy the context), and never
leaks into another run.

The only hint today is ``reasoning_effort``. Measured on gpt-5 with the real
~41k-token prompt: the API default spent 790-1,380 output tokens thinking and
took 12-19 s for ordinary turns; ``low`` halved that (7-9 s) and still chose
a tool where one was needed; ``minimal`` was faster again but guessed the
time in Tokyo instead of checking, so it is not used. A person waiting on a
reply gets ``low``; a deep request, a background worker, the reviewer and the
supervisor keep the API default. ``OPENAI_REASONING_EFFORT`` in the
environment overrides the hint everywhere.
"""

from __future__ import annotations

import contextvars

reasoning_effort: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "aanya_reasoning_effort", default=None
)


def set_reasoning_effort(value: str | None) -> contextvars.Token:
    return reasoning_effort.set(value)


def reset_reasoning_effort(token: contextvars.Token) -> None:
    try:
        reasoning_effort.reset(token)
    except ValueError:
        reasoning_effort.set(None)


def effort_for_run(level: str, worker: bool) -> str | None:
    """The reasoning effort a run should ask for: 'low' for a quick or
    standard turn someone is waiting on; None (the API default) for a deep
    request or any background run."""
    if worker or level == "deep":
        return None
    return "low"
