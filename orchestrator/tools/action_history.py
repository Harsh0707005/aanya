"""Query your own structured action history — every tool call is logged as a
row (tool, args, status, duration, when), so questions like 'how many times did
you touch X this week', 'did that call actually succeed', or 'what did you do
while I was out' are real answers instead of guesses."""

from ..memory import store
from .base import Tool
from .registry import register


def _query_actions(tool_name: str = "", since_minutes=None, status: str = "", limit=30) -> str:
    tool_name = (tool_name or "").strip() or None
    status = (status or "").strip().lower() or None
    try:
        since = int(since_minutes) if since_minutes not in (None, "") else None
    except (TypeError, ValueError):
        since = None
    try:
        lim = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        lim = 30

    rows = store.query_actions(tool_name=tool_name, since_minutes=since, status=status, limit=lim)
    counts = store.action_tool_counts(since_minutes=since)

    if not rows and not counts:
        return "No matching actions in the log."

    lines = []
    if counts:
        window = f" (last {since} min)" if since else ""
        summary = ", ".join(f"{name}×{n}" for name, n in counts[:12])
        lines.append(f"Tool usage{window}: {summary}")
        lines.append("")
    for r in rows[:lim]:
        when = r["created_at"].strftime("%d %b %H:%M") if r["created_at"] else "?"
        dur = f", {r['duration_ms']}ms" if r["duration_ms"] is not None else ""
        src = f" [{r['source'].split(':')[0]}]" if r.get("source") else ""
        flag = "" if r["status"] == "ok" else f" ⚠{r['status']}"
        lines.append(f"{when}  {r['tool_name']}{flag}{src}{dur} — {(r['args_preview'] or '')[:80]}")
    return "\n".join(lines)


register(Tool(
    name="query_actions",
    description=(
        "Look through your own structured history of tool calls to answer questions about what you've "
        "actually DONE — 'how many times did you deploy this week', 'what were you doing while I was "
        "out', 'did that Trello call succeed', 'what have you run today'. Every tool call is logged "
        "with its status (ok/error/refused), duration, and when. Filter by tool_name, a recency window "
        "(since_minutes), and/or status. Returns a usage summary plus the matching recent calls."
    ),
    parameters={
        "type": "object",
        "properties": {
            "tool_name": {"type": "string", "description": "Only actions using this exact tool (e.g. 'cursor_agent'). Omit for all tools."},
            "since_minutes": {"type": "integer", "description": "Only actions in the last N minutes (e.g. 1440 = last day, 10080 = last week). Omit for all time."},
            "status": {"type": "string", "enum": ["ok", "error", "refused"], "description": "Only actions with this outcome. Omit for all."},
            "limit": {"type": "integer", "description": "Max individual actions to list (default 30)."},
        },
        "required": [],
    },
    handler=_query_actions,
))
