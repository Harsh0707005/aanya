from ..schedules import spec as _spec
from ..schedules import store
from .base import Tool
from .registry import register


def _schedule_task(
    title: str,
    request: str,
    kind: str,
    at: str = "",
    every_seconds=None,
    time: str = "",
    weekday: str = "",
    day=None,
) -> str:
    title = (title or "").strip()
    request = (request or "").strip()
    if not title or not request:
        return "error: both 'title' (a short label) and 'request' (what to do) are required"
    try:
        schedule_spec, next_run = _spec.build_schedule(
            kind=kind,
            at=at or None,
            every_seconds=every_seconds,
            time=time or None,
            weekday=weekday or None,
            day=day,
        )
    except ValueError as exc:
        return f"error: {exc}"

    sid = store.create(title, request, kind.strip().lower(), schedule_spec, next_run)
    if sid is None:
        return "error: couldn't save the schedule (the schedule store is unavailable)."
    cadence = _spec.describe(kind.strip().lower(), schedule_spec)
    return (
        f"Scheduled '{title}' (#{sid}) — {cadence}. First run at "
        f"{next_run.strftime('%A %d %b %Y, %H:%M %Z')}. I'll run it automatically then."
    )


register(
    Tool(
        name="schedule_task",
        description=(
            "Schedule a request to run automatically, later and/or repeatedly, WITHOUT the user "
            "present — at that time aanya runs it through the normal agent (any tools). Use this when "
            "the user says things like 'every morning at 8 check my email', 'remind me to X tomorrow "
            "at 3pm', 'every hour do Y', 'on the 1st of each month summarize Z'. Give a short human "
            "`title`, the full instruction in `request`, and pick a `kind` with its matching fields: "
            "'once' needs `at` (ISO datetime); 'interval' needs `every_seconds`; 'daily' needs `time` "
            "(HH:MM); 'weekly' needs `time` + `weekday`; 'monthly' needs `time` + `day`. Times are "
            "the user's local time. Convert natural phrasing to the right fields (e.g. 'every 2 "
            "hours' -> interval every_seconds=7200; 'weekdays 9am' isn't directly supported, use "
            "daily and mention the caveat, or schedule per-day). To change/stop one, use "
            "cancel_schedule; to see them, list_schedules."
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short human label for the schedule, e.g. 'morning email check'."},
                "request": {"type": "string", "description": "The full instruction to run at the scheduled time, as if the user asked it."},
                "kind": {"type": "string", "enum": ["once", "interval", "daily", "weekly", "monthly"], "description": "The recurrence type."},
                "at": {"type": "string", "description": "For kind='once': ISO local datetime, e.g. '2026-07-28T15:00'."},
                "every_seconds": {"type": "integer", "description": "For kind='interval': seconds between runs (min 60). e.g. 3600=hourly, 7200=every 2h, 86400=daily."},
                "time": {"type": "string", "description": "For daily/weekly/monthly: 24-hour time HH:MM, e.g. '09:00'."},
                "weekday": {"type": "string", "description": "For kind='weekly': day name like 'monday' (or 0-6, 0=Monday)."},
                "day": {"type": "integer", "description": "For kind='monthly': day of month 1-31 (clamped to the month's length)."},
            },
            "required": ["title", "request", "kind"],
        },
        handler=_schedule_task,
    )
)
