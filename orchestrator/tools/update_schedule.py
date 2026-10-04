from ..schedules import spec as _spec
from ..schedules import store
from .base import Tool
from .registry import register
from .schedule_task import build_precheck_or_error


def _update_schedule(
    schedule_id,
    check_tool: str = "",
    check_args=None,
    fire_when: str = "",
    check_expect: str = "",
    check_fingerprint_regex: str = "",
    fire_on_first=False,
    remove_precheck=False,
) -> str:
    try:
        sid = int(schedule_id)
    except (TypeError, ValueError):
        return "error: schedule_id must be a number (the #id shown by list_schedules)."
    current = store.get_schedule(sid)
    if current is None:
        return f"error: no scheduled task with id {sid} (use list_schedules to see current ones)."

    if remove_precheck:
        if not store.update_precheck(sid, None):
            return f"error: couldn't update schedule #{sid}."
        return f"Removed the precheck from #{sid} ('{current['title']}'); every tick now runs the full worker."

    precheck, err = build_precheck_or_error(
        check_tool, check_args, fire_when, check_expect, check_fingerprint_regex, fire_on_first
    )
    if err:
        return err
    if precheck is None:
        return (
            "error: nothing to change — give check_tool (+ check_args, fire_when, ...) to set a "
            "precheck, or remove_precheck=true to drop the existing one."
        )
    if not store.update_precheck(sid, precheck):
        return f"error: couldn't update schedule #{sid}."
    note = (
        " The next run records the baseline; the worker fires on the following change."
        if precheck["fire_when"] in ("changed", "new_items") and not precheck.get("fire_on_first")
        else ""
    )
    return f"Updated #{sid} ('{current['title']}') with a {_spec.describe_precheck(precheck)}.{note}"


register(
    Tool(
        name="update_schedule",
        description=(
            "Add, replace or remove the zero-LLM PRECHECK on an existing scheduled task (by its "
            "#id from list_schedules) without recreating it. Use it to turn a recurring monitor "
            "that runs a full worker every tick into one that only wakes a worker when its check "
            "actually finds something: give check_tool + check_args (exactly as you would call that "
            "tool) + fire_when ('new_items' with a check_fingerprint_regex for inboxes/feeds/lists; "
            "'changed' for a page/file/status; 'nonempty'; 'matches' + check_expect). "
            "remove_precheck=true drops it. The stored baseline is reset on every update."
        ),
        parameters={
            "type": "object",
            "properties": {
                "schedule_id": {"type": "integer", "description": "The #id of the schedule, as shown by list_schedules."},
                "check_tool": {"type": "string", "description": "Registered tool to run as the precheck (no model involved)."},
                "check_args": {"type": "object", "description": "Arguments for check_tool, exactly as when calling it directly."},
                "fire_when": {"type": "string", "enum": ["new_items", "changed", "nonempty", "matches"], "description": "When the precheck dispatches the worker. Default 'changed'."},
                "check_expect": {"type": "string", "description": "For fire_when='matches': substring or regex to look for."},
                "check_fingerprint_regex": {"type": "string", "description": "Regex whose matches (first group) are the comparable items, e.g. message ids."},
                "fire_on_first": {"type": "boolean", "description": "Also fire on the first run instead of only recording a baseline."},
                "remove_precheck": {"type": "boolean", "description": "true to remove the schedule's precheck entirely."},
            },
            "required": ["schedule_id"],
        },
        handler=_update_schedule,
    )
)
