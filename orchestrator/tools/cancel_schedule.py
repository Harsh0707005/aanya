from ..schedules import store
from .base import Tool
from .registry import register


def _cancel_schedule(schedule_id) -> str:
    try:
        sid = int(schedule_id)
    except (TypeError, ValueError):
        return "error: schedule_id must be a number (the #id shown by list_schedules)."
    if store.cancel(sid):
        return f"Cancelled scheduled task #{sid}. It won't run again."
    return f"error: no scheduled task with id {sid} (use list_schedules to see current ones)."


register(
    Tool(
        name="cancel_schedule",
        description=(
            "Permanently cancel/stop a scheduled task by its id, so it won't run again. Find the id "
            "with list_schedules if you don't have it. Use this when the user says 'stop the daily "
            "email check' or 'cancel that reminder'."
        ),
        parameters={
            "type": "object",
            "properties": {
                "schedule_id": {"type": "integer", "description": "The #id of the schedule to cancel, as shown by list_schedules."},
            },
            "required": ["schedule_id"],
        },
        handler=_cancel_schedule,
    )
)
