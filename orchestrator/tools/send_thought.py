from ..tasks import runner
from .base import Tool
from .registry import register


def _send_thought(task_id: str, thought: str) -> str:
    task_id = (task_id or "").strip()
    thought = (thought or "").strip()
    if not thought:
        return "error: 'thought' (what you want the task to consider) is required"
    res = runner.registry().post_thought(task_id, thought)
    if not res.get("found"):
        return (
            f"error: no task with id '{task_id}' in this session. "
            "Call list_tasks to see current tasks."
        )
    if res.get("terminal"):
        return (
            f"Task {task_id} already finished — your thought was recorded as undelivered "
            "(it will show in task_status/list_tasks). Tell the user their note arrived "
            "after the task ended and offer to redo/resume it with that thought included."
        )
    snippet = thought[:120] + ("..." if len(thought) > 120 else "")
    return (
        f'Thought queued for task {task_id}: "{snippet}". It will be delivered to the '
        "worker at its next step and acknowledged in its live progress."
    )


register(
    Tool(
        name="send_thought",
        description=(
            "Manager-only: post a thought / new direction / extra information into a "
            "running or queued background task's inbox. The worker receives it before its "
            "next step, acknowledges it in live progress, and adjusts its plan. Use when "
            "the user says something like 'for that task, also do X' / 'tell that task Y' / "
            "'that's going the wrong direction, do Z instead' while a task is in flight. "
            "NOT for starting a new task (use start_task) and NOT for cancelling "
            "(use cancel_task). Find the id with list_tasks if needed."
        ),
        parameters={
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": (
                        "The live task id (e.g. 't1') as shown by list_tasks."
                    ),
                },
                "thought": {
                    "type": "string",
                    "description": (
                        "The direction / note / extra info to inject into the task."
                    ),
                },
            },
            "required": ["task_id", "thought"],
        },
        handler=_send_thought,
    )
)
