"""task_progress — post a live status update for the background task you're
currently running as, so the manager can see WHAT you're doing right now
(not just queued/running/done) if the user asks while you're still working.

Different from task_note: task_note is a PRIVATE scratchpad only you see
again later, in this same run's own prompt. task_progress is a PUBLIC log the
manager reads right now via task_status/list_tasks. Every tool call you make
already appends a mechanical entry here automatically (e.g. "using
run_shell..."); call this yourself when that's not descriptive enough — a
real step/progress headline like "step 2/5: parsed the account list" or
"first auth flow failed, trying delegated login instead".
"""

from ..tasks import progress as _task_progress
from ..tasks import runner
from .base import Tool
from .registry import register


def _task_progress_tool(update: str = "") -> str:
    update = (update or "").strip()
    if not update:
        return "error: update is empty."
    try:
        from ..humanise import auto as _humanise_auto

        update = _humanise_auto.polish_short(update)
    except Exception:
        pass
    task_id = _task_progress.current_task_id()
    if task_id is None:
        return "error: no active background task — task_progress only has an effect inside a background task."
    # "progress:" so the chat can show it as the helper's own words (not a tool step).
    if not runner.registry().add_activity(task_id, f"progress: {update}"):
        return f"error: task '{task_id}' no longer exists."
    return "Progress noted — the manager can see this now."


register(
    Tool(
        name="task_progress",
        aliases={'note': 'update', 'message': 'update', 'text': 'update', 'status': 'update'},
        description=(
            "Post a short live status update for the background task you're currently "
            "running as, e.g. 'step 2/5: parsed the account list' or 'first approach "
            "failed, trying a different auth flow'. The manager can read this via "
            "task_status/list_tasks WHILE you're still working, so use it on any "
            "multi-step task to keep your progress visible to the user. Has no effect "
            "outside a background task (e.g. called by the foreground manager)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "update": {
                    "type": "string",
                    "description": "One short sentence: what you're doing right now or just finished.",
                },
            },
            "required": ["update"],
        },
        handler=_task_progress_tool,
    )
)
