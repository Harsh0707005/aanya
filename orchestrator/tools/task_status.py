from ..tasks import runner
from .base import Tool
from .registry import register


def _task_status(task_id: str) -> str:
    task = runner.registry().get((task_id or "").strip())
    if task is None:
        return f"error: no task with id '{task_id}'. Call list_tasks to see current tasks."
    s = task.summary()
    out = f"{s['id']}: \"{s['title']}\" — {s['status']} ({s['elapsed_seconds']}s)."
    if s["status"] == "done" and s["result"]:
        out += f" Result: {s['result']}"
    elif s["status"] == "failed" and s["error"]:
        out += f" Error: {s['error']}"
    if s["current_step"]:
        out += f" Currently/last: {s['current_step']}"
    activity = s["recent_activity"]
    if activity:
        out += "\nRecent activity (most recent last):\n" + "\n".join(
            f"  [{a['seconds_ago']}s ago] {a['message']}" for a in activity
        )
    return out


register(
    Tool(
        name="task_status",
        description=(
            "Get the live status of a single background task by its id, including what it is "
            "ACTUALLY DOING right now (its current step and a recent-activity log with "
            "timestamps, populated automatically from its tool calls) and, if finished, its "
            "result or error. Use it to answer 'how's the X task going' / 'what is it doing "
            "right now' / to retrieve a completed task's result. Find the id with list_tasks "
            "first if you don't have it."
        ),
        parameters={
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "The task id (e.g. 't1') as shown by list_tasks or when the task was started.",
                }
            },
            "required": ["task_id"],
        },
        handler=_task_status,
    )
)
