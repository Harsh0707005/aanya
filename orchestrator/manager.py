"""Shared manager-mode helpers used by BOTH the text interactive session and
the voice loop, so the two behave identically (test in text -> works in voice).

The manager loop itself is just `core.run(text, manager=True)`; the only thing
that differs between surfaces is how announcements are delivered (printed vs
spoken), so that's abstracted behind an event sink the caller installs.
"""

from .tasks.registry import Task


def format_announcement(kind: str, task: Task) -> str | None:
    """Turn a task event into a short, human sentence naming the actual work.
    Generalized — the human phrasing comes from the task's own title, which the
    manager wrote from the user's request, so no per-integration hardcoding."""
    title = task.title
    if kind == "done":
        msg = f"Your task, {title}, is done."
        if task.result:
            msg += f" {task.result}"
        # If the independent reviewer flagged a concern, pass it on so the user
        # hears the caveat rather than a confidently-wrong result.
        if task.review and task.review[0] == "concerns" and task.review[1]:
            msg += f" One caveat though — {task.review[1]}"
        return msg
    if kind == "failed":
        msg = f"Heads up — the task {title} ran into a problem."
        if task.error:
            msg += f" {task.error}"
        return msg
    if kind == "slow":
        return f"Just so you know, {title} is still running — it's taking a while."
    if kind == "cancelled":
        return f"Okay, I've cancelled {title}."
    return None
