"""task_note — the agent's working scratchpad for the current task.

Use it mid-task to jot the things worth holding onto for the rest of THIS task
but not forever: an approach that already failed (so you don't retry it), a
value/finding you derived early and will need later, the plan you're following.
Each task_note call returns the full pad so far, so the notes stay in recent
context even as tool output piles up — then they're wiped when the task ends.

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
    # Return the WHOLE pad, not just an ack. The notes used to be re-rendered
    # into the system prompt on every turn, which rewrote the cached prefix
    # each time a note was added. Now the latest task_note result always
    # carries the full current pad, so the notes stay in recent context and
    # the prompt prefix stays byte-identical.
    ns = scratchpad.notes()
    return (f"Noted ({len(ns)} working note(s) for this task). Your notes so far:\n"
            + "\n".join(f"- {n}" for n in ns))


register(Tool(
    name="task_note",
    aliases={'content': 'note', 'text': 'note', 'message': 'note'},
    description=(
        "Jot a short working note for the CURRENT task — an approach that "
        "failed (so you won't re-try it), a finding/value you'll need again "
        "later in this same task, or the plan you're working. Each call returns "
        "your FULL list of notes so far, so they stay in recent context; they are "
        "discarded when the task ends. Use this on longer multi-step tasks to avoid re-treading "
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
