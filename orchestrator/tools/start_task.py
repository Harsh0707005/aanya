from ..tasks import runner
from .base import Tool
from .registry import register


def _start_task(title: str, request: str) -> str:
    title = (title or "").strip()
    request = (request or "").strip()
    if not request:
        return "error: 'request' (the instruction to carry out) is required"
    if not title:
        title = request[:60]
    task = runner.dispatch(title=title, request=request, voice=True)
    return (
        f"Started background task {task.id}: \"{task.title}\". It is running now in the "
        "background. Tell the user briefly that you've started it; do NOT report a result "
        "yet — you'll be notified when it finishes."
    )


register(
    Tool(
        name="start_task",
        description=(
            "Run a request as a background task so you (the manager) stay free to keep "
            "talking to the user. Use this for anything that isn't near-instant: integration "
            "work (email/calendar/Trello/etc.), cursor_agent/claude_code coding tasks, "
            "reconnaissance, or any multi-step tool work. Returns immediately with a task id; "
            "the work runs in the background and you're notified when it's done. Do NOT wait "
            "for it or claim a result — starting is not finishing."
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "Short human label naming the actual work, for status and spoken announcements (e.g. 'check Google emails on primary', 'reschedule the Trello card').",
                },
                "request": {
                    "type": "string",
                    "description": "The full, complete instruction the background worker should carry out — everything it needs to do the task without you.",
                },
            },
            "required": ["title", "request"],
        },
        handler=_start_task,
    )
)
