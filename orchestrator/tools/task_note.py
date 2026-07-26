"""task_note — the agent's working scratchpad for the current task.

Use it mid-task to jot the things worth holding onto for the rest of THIS task
but not forever: an approach that already failed (so you don't retry it), a
value/finding you derived early and will need later, the plan you're following.
The notes are re-shown at the top of your prompt every turn, so they stay in
view even as tool output piles up — then they're wiped when the task ends.

This is NOT long-term memory: durable facts about the user/project go through
`remember`. This is throwaway working state for one task."""

from ..memory import scratchpad
from .base import Tool
from .registry import register


def _task_note(note: str = "") -> str:
    note = (note or "").strip()
    if not note:
        return "error: note is empty."
    if not scratchpad.add_note(note):
        return "error: no active task to attach a note to."
    return f"Noted (working memory, {len(scratchpad.notes())} note(s) so far)."


register(Tool(
    name="task_note",
    description=(
        "Jot a short working note for the CURRENT task — an approach that "
        "failed (so you won't re-try it), a finding/value you'll need again "
        "later in this same task, or the plan you're working. Your notes are "
        "shown back to you at the top of every turn until the task ends, then "
        "discarded. Use this on longer multi-step tasks to avoid re-treading "
        "dead ends or losing track. For anything worth remembering beyond this "
        "task (facts about the user or project), use `remember` instead."
    ),
    parameters={
        "type": "object",
        "properties": {
            "note": {"type": "string", "description": "The working note to record (one short sentence)."},
        },
        "required": ["note"],
    },
    handler=_task_note,
))
