import re

from ..schedules import spec as _spec
from ..schedules import store
from .base import Tool
from .registry import register

# If `request` STARTS with scheduling/recurrence language, the timing was
# wrongly baked into the action — when the job fires and re-runs that text, the
# agent would re-schedule it and loop forever. Anchored to the start so it
# catches "After three minutes, check…" / "Every day, do…" without flagging a
# legit action that merely mentions a relative date ("check today's news").
_LEADING_TIMING_RE = re.compile(
    r"^\s*("
    r"after\s+\S+\s+(second|minute|hour|day|week|month)|"
    r"in\s+\S+\s+(second|minute|hour|day|week|month)|"
    r"\S+\s+(second|minute|hour|day|week|month)s?\s+from\s+now|"
    r"every\s+(second|minute|hour|day|week|month|morning|evening|night|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)|"
    r"(daily|weekly|monthly|hourly)\b|"
    r"tomorrow|tonight|next\s+(week|month|monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
    r")",
    re.IGNORECASE,
)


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

    if _LEADING_TIMING_RE.match(request):
        return (
            "error: 'request' starts with scheduling/timing language — that would cause an infinite "
            "reschedule loop when the task fires and re-runs it. Put the timing ONLY in the schedule "
            "fields (kind/at/every_seconds/time/...), and make 'request' just the action to perform, "
            "e.g. 'Check the most recent email on my personal Gmail and report the sender and subject.'"
        )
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
            "`title`, and pick a `kind` with its matching fields: "
            "'once' needs `at` (ISO datetime); 'interval' needs `every_seconds`; 'daily' needs `time` "
            "(HH:MM); 'weekly' needs `time` + `weekday`; 'monthly' needs `time` + `day`. Times are "
            "the user's local time. Convert natural phrasing to the right fields (e.g. 'every 2 "
            "hours' -> interval every_seconds=7200; 'in 3 minutes' -> kind='once', at=now+3min). "
            "\n\nCRITICAL — the WHEN goes ONLY in the schedule fields, NEVER in `request`. `request` is "
            "purely the ACTION to perform when it fires, as a direct present-tense instruction, with "
            "NO timing or recurrence words at all (no 'after 3 minutes', 'tomorrow', 'every day', 'in "
            "an hour', 'then', 'later'). Putting timing in `request` causes an infinite loop: when the "
            "job fires and runs that text, you'd read 'after 3 minutes' as a NEW schedule and re-"
            "schedule forever. Example — user says 'after three minutes check my last email': "
            "kind='once', at=<now + 3 minutes>, request='Check the most recent email on my personal "
            "Gmail and report the sender and subject.' (NOT 'After three minutes, check...'). "
            "\n\nTo change/stop one, use cancel_schedule; to see them, list_schedules."
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short human label for the schedule, e.g. 'morning email check'."},
                "request": {"type": "string", "description": "ONLY the action to perform when it fires — a direct present-tense instruction (e.g. 'check the most recent email on my personal Gmail and report the sender and subject'). Must contain NO timing/recurrence words ('after 3 minutes', 'tomorrow', 'every day', etc.); the timing lives entirely in the schedule fields. Timing here would cause an infinite reschedule loop."},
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
