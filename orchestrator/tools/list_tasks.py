from ..tasks import runner
from .base import Tool
from .registry import register


def _list_tasks() -> str:
    tasks = runner.registry().all()
    if not tasks:
        return "No background tasks."
    lines = []
    for t in tasks:
        s = t.summary()
        line = f"{s['id']}: \"{s['title']}\" — {s['status']} ({s['elapsed_seconds']}s)"
        if s["status"] == "failed" and s["error"]:
            line += f" — error: {s['error']}"
        elif s["status"] == "running" and s["current_step"]:
            line += f" — now: {s['current_step']}"
        lines.append(line)
    return "\n".join(lines)


register(
    Tool(
        name="list_tasks",
        description=(
            "List all background tasks and their live status (queued, running, done, failed, "
            "cancelled) with elapsed time, plus a running task's current step if it's posted "
            "one. Use this to answer 'what are you working on', 'what's still running', or to "
            "find a task's id before checking its full status/activity (task_status) or "
            "cancelling it. Always reflects the real current state, not memory."
        ),
        parameters={"type": "object", "properties": {}},
        handler=_list_tasks,
    )
)
