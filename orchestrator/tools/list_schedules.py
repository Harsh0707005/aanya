from ..schedules import spec as _spec
from ..schedules import store
from .base import Tool
from .registry import register


def _list_schedules() -> str:
    rows = store.all_schedules()
    if not rows:
        return "No scheduled tasks."
    from .. import user_time

    tz = user_time.tz()
    lines = []
    for r in rows:
        when = r["next_run_at"].astimezone(tz).strftime("%a %d %b %H:%M %Z") if r["next_run_at"] else "—"
        state = "" if r["enabled"] else " (finished/disabled)"
        line = (
            f"#{r['id']}: \"{r['title']}\" — {r['cadence']}, next run {when}{state}. "
            f"Task: {r['request'][:100]}"
        )
        pre = r.get("precheck")
        if pre:
            fmt = lambda d: d.astimezone(tz).strftime("%a %d %b %H:%M") if d else "never"
            line += (
                f" [{_spec.describe_precheck(pre)}; last checked {fmt(r.get('last_check_at'))}, "
                f"last fired {fmt(r.get('last_fired_at'))}"
                + (f", {r['check_failures']} failing check(s) in a row" if r.get("check_failures") else "")
                + "]"
            )
        elif r["enabled"] and r["kind"] != "once":
            line += " [no precheck — every tick runs a full worker; consider update_schedule]"
        lines.append(line)
    return "\n".join(lines)


register(
    Tool(
        name="list_schedules",
        description=(
            "List all scheduled tasks with their cadence (once/interval/daily/weekly/monthly), the "
            "next time each will run, what it does, and — for monitors — its zero-LLM precheck and "
            "when it last checked / last fired. Use this to answer 'what have you got scheduled', "
            "or to find a schedule's id before cancelling it or changing its precheck."
        ),
        parameters={"type": "object", "properties": {}},
        handler=_list_schedules,
    )
)
