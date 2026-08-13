"""Shared manager-mode helpers used by BOTH the text interactive session and
the voice loop, so the two behave identically (test in text -> works in voice).

The manager loop itself is just `core.run(text, manager=True)`; the only thing
that differs between surfaces is how announcements are delivered (printed vs
spoken), so that's abstracted behind an event sink the caller installs.
"""

from .tasks.registry import Task


from .tasks import summarize


def format_announcement(
    kind: str, task: Task, detail: str = "", voice: bool = False
) -> str | None:
    """Turn a task event into a short, human sentence naming the actual work.
    Generalized — the human phrasing comes from the task's own title, which the
    manager wrote from the user's request, so no per-integration hardcoding."""
    title = task.title
    if kind == "reviewing":
        return f"Now reviewing the work on {title}."
    if kind == "tool_failed":
        # detail is the failed tool's name — humanize it, don't read a raw
        # identifier. Generic phrasing works for any tool, not hardcoded.
        what = detail.replace("_", " ") if detail else "something"
        return f"Quick note on {title} — {what} didn't work, trying a different approach."
    if kind == "done":
        msg = f"Your task, {title}, is done."
        if task.result:
            # Spoken/on-screen only: a code task ends with a real deliverable
            # (commit, migration, env var, deploy steps) and reporting all of it
            # out loud takes minutes. The terminal banner and the stored result
            # keep the full text, so nothing is lost — see tasks/summarize.py.
            result = summarize.for_speech(task.result) if voice else task.result
            msg += f" {result}"
        # Surface what the independent reviewer / re-check produced.
        if getattr(task, "rechecked", False):
            # A severe concern was handed back to aanya and resolved — the
            # result above is already the re-checked/corrected one.
            msg += " I double-checked this one after a review flag."
        elif task.review and task.review[0] == "concerns":
            note = task.review[2] if len(task.review) > 2 else ""
            if note:
                msg += f" One caveat though — {note}"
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
