from ..tasks import runner
from .base import Tool
from .registry import register


def _cancel_task(task_id: str) -> str:
    task = runner.registry().get(str(task_id if task_id is not None else "").strip())
    if task is None:
        return f"error: no task with id '{task_id}'. Call list_tasks to see current tasks."
    if task.is_terminal():
        return f"Task {task.id} \"{task.title}\" is already {task.status.value} — nothing to cancel."
    # Signal cooperative cancellation. The worker stops at its next step boundary
    # and transitions to CANCELLED. (Only ever done because the user asked.)
    runner.request_cancel(task)
    return (
        f"Cancelling task {task.id} \"{task.title}\". It will stop shortly (at its next step). "
        "Tell the user it's being cancelled."
    )


register(
    Tool(
        name="cancel_task",
        description=(
            "Cancel a running or queued background task by its id. ONLY call this when the user "
            "explicitly asks to cancel/stop a task — never cancel on your own initiative, no "
            "matter how long a task has been running. Find the id with list_tasks if needed."
        ),
        parameters={
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "The task id (e.g. 't1') to cancel, as shown by list_tasks.",
                }
            },
            "required": ["task_id"],
        },
        handler=_cancel_task,
    )
)
