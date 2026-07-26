from ..schedules import store
from .base import Tool
from .registry import register


def _list_schedules() -> str:
    rows = store.all_schedules()
    if not rows:
        return "No scheduled tasks."
    lines = []
    for r in rows:
        when = r["next_run_at"].strftime("%a %d %b %H:%M %Z") if r["next_run_at"] else "—"
        state = "" if r["enabled"] else " (finished/disabled)"
        lines.append(
            f"#{r['id']}: \"{r['title']}\" — {r['cadence']}, next run {when}{state}. "
            f"Task: {r['request'][:100]}"
        )
    return "\n".join(lines)


register(
    Tool(
        name="list_schedules",
        description=(
            "List all scheduled tasks with their cadence (once/interval/daily/weekly/monthly), the "
            "next time each will run, and what it does. Use this to answer 'what have you got "
            "scheduled', or to find a schedule's id before cancelling it."
        ),
        parameters={"type": "object", "properties": {}},
        handler=_list_schedules,
    )
)
