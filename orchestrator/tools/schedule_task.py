import re

from ..schedules import spec as _spec
from ..schedules import store
from . import registry as _registry
from .base import Tool
from .registry import register


def _validate_check_args(tool_name: str, args: dict):
    tool = _registry._REGISTRY.get(tool_name)
    if tool is None:
        return f"'{tool_name}' is not a registered tool"
    return _registry._validate_arguments(tool_name, tool, args)


def build_precheck_or_error(check_tool, check_args, fire_when, check_expect,
                            check_fingerprint_regex, fire_on_first):
    """Shared by schedule_task and update_schedule: returns (precheck|None, error|None)."""
    try:
        pre = _spec.build_precheck(
            check_tool, check_args, fire_when, check_expect, check_fingerprint_regex, fire_on_first,
            registered_names=_registry.registered_names(),
            validate_args=_validate_check_args,
        )
    except ValueError as exc:
        return None, f"error: {exc}"
    return pre, None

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
    check_tool: str = "",
    check_args=None,
    fire_when: str = "",
    check_expect: str = "",
    check_fingerprint_regex: str = "",
    fire_on_first=False,
    timezone: str = "",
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
            timezone=(timezone or "").strip() or None,
        )
    except ValueError as exc:
        return f"error: {exc}"

    from .. import user_time

    if user_time.unknown() and (kind or "").strip().lower() != "interval":
        if not timezone and not re.search(r"(Z|[+-]\d\d:?\d\d)$", (at or "").strip()):
            # Saved as the server's hour it would fire at the wrong time, silently.
            return ("error: this person's time zone is not known, so a clock time cannot be scheduled yet. If you "
                    "know their city (from this conversation or memory), call this again with `timezone` (e.g. "
                    "'Asia/Kolkata'); otherwise ask them which city they are in.")
        if timezone:
            from .. import initiative

            initiative.note_timezone(timezone)
    precheck, err = build_precheck_or_error(
        check_tool, check_args, fire_when, check_expect, check_fingerprint_regex, fire_on_first
    )
    if err:
        return err
    if precheck:
        schedule_spec = dict(schedule_spec, precheck=precheck)

    # Remember which conversation this was set up in, so the fired result is
    # delivered back there (e.g. the WhatsApp thread).
    try:
        from .. import conversations as _conv

        convo_id = _conv.current_id()
    except Exception:  # noqa: BLE001
        convo_id = None
    sid = store.create(title, request, kind.strip().lower(), schedule_spec, next_run,
                       conversation_id=convo_id)
    if sid is None:
        return "error: couldn't save the schedule (the schedule store is unavailable)."
    cadence = _spec.describe(kind.strip().lower(), schedule_spec)
    text = (
        f"Scheduled '{title}' (#{sid}) — {cadence}. First run at "
        f"{next_run.strftime('%A %d %b %Y, %H:%M %Z')}. I'll run it automatically then."
    )
    if precheck:
        text += (
            f" It has a zero-cost {_spec.describe_precheck(precheck)}; the worker only runs when "
            "that fires"
            + (" (the first run just records the baseline)."
               if precheck["fire_when"] in ("changed", "new_items") and not precheck.get("fire_on_first")
               else ".")
        )
    return text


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
            "\n\nPRECHECK (strongly preferred for any recurring MONITOR): if the job's purpose is to "
            "notice new or changed state — new mail from someone, a page/file/API/queue changing, a "
            "status flipping, something appearing — ALWAYS attach a precheck: `check_tool` (a "
            "registered tool, e.g. composio_multi_execute_tool / run_shell / web_api_call / read_file) + "
            "`check_args` (its exact arguments, same names as calling it directly) + `fire_when`. "
            "The scheduler runs that ONE tool call itself with no model involved, and only "
            "dispatches the full worker when the condition holds, handing it the check output "
            "inside the brief so it needn't repeat the read. Without a precheck every tick costs a "
            "full worker (7-11 model calls) just to conclude 'nothing new'. Modes: "
            "'new_items' — fire when a new item appears (set `check_fingerprint_regex` to extract "
            "item ids, e.g. '\"id\":\\s*\"([0-9a-f]+)\"' for Gmail results; items dropping out of "
            "a time window do NOT fire — use this for inboxes, feeds, lists); 'changed' — fire when "
            "the output differs from last time (a page, a file, a status); 'nonempty' — fire when "
            "the output has any content; 'matches' — fire when `check_expect` (substring or regex) "
            "is found. For new_items/changed the first run only records a baseline unless "
            "`fire_on_first` is true. The check's time window belongs in `check_args` (e.g. a Gmail "
            "query with newer_than:2d), NOT in `request`. Later, add/replace a precheck on an "
            "existing schedule with update_schedule."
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
                "timezone": {"type": "string", "description": "Only when the time is in a different zone from the person's own, or theirs is not known: a zone name like 'Asia/Kolkata'. Otherwise leave it out."},
                "check_tool": {"type": "string", "description": "Optional precheck: the registered tool to run WITHOUT a model each tick (e.g. 'composio_multi_execute_tool', 'run_shell', 'web_api_call', 'read_file'). The worker is dispatched only when fire_when holds on its output."},
                "check_args": {"type": "object", "description": "Arguments for check_tool, exactly as you would call it directly (validated against its schema). Put any time window here (e.g. a Gmail query 'from:x@y.com newer_than:2d')."},
                "fire_when": {"type": "string", "enum": ["new_items", "changed", "nonempty", "matches"], "description": "When the precheck fires the worker. new_items: a new item appeared (use check_fingerprint_regex to extract ids; disappearing items don't fire). changed: output differs from last run. nonempty: output has content. matches: check_expect found. Default 'changed'."},
                "check_expect": {"type": "string", "description": "For fire_when='matches': substring or regex to look for in the precheck output."},
                "check_fingerprint_regex": {"type": "string", "description": "Optional regex whose matches (first capture group) are the comparable items — e.g. message ids from a JSON listing: '\"id\":\\s*\"([0-9a-f]+)\"'. Makes new_items/changed robust to ordering, snippets and label changes."},
                "fire_on_first": {"type": "boolean", "description": "For new_items/changed: also dispatch the worker on the very first run (default false — the first run only records the baseline)."},
            },
            "required": ["title", "request", "kind"],
        },
        handler=_schedule_task,
    )
)
