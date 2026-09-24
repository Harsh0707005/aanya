import os

from ..tasks import runner
from ..tasks import store as tasks_store
from .base import Tool
from .registry import register


def _list_tasks() -> str:
    lines = []
    # Filter the shared in-memory registry to the effective caller — without
    # this a non-owner's list_tasks surfaces every user's live workers.
    live = runner.tasks_for_caller()
    if live:
        for t in live:
            s = t.summary()
            line = f"{s['id']}: \"{s['title']}\" — {s['status']} ({s['elapsed_seconds']}s)"
            if s["status"] == "failed" and s["error"]:
                line += f" — error: {s['error']}"
            elif s["status"] == "running" and s["current_step"]:
                line += f" — now: {s['current_step']}"
            thoughts = s.get("thoughts") or {}
            pending = thoughts.get("pending") or 0
            undelivered = thoughts.get("undelivered") or 0
            if pending > 0:
                line += f" — {pending} thought(s) from you waiting to be delivered"
            elif undelivered > 0:
                line += (
                    f" — {undelivered} thought(s) arrived after it finished (not delivered)"
                )
            lines.append(line)

    # Cross-session tasks: rows this SAME process didn't create, so they're
    # not already covered by the live list above — from an earlier process
    # that died (a restart, a crash) or, if that dead process's own worker
    # never got to update the row, may show a stale 'queued'/'running' until
    # the next process's orphan sweep catches it. recent_tasks is already
    # scoped to the effective caller in the store.
    my_pid = os.getpid()
    earlier = [r for r in tasks_store.recent_tasks(limit=15) if r["pid"] != my_pid]
    if earlier:
        if lines:
            lines.append("")
        lines.append("From earlier sessions (this process didn't run these):")
        for r in earlier:
            when = r["finished_at"] or r["started_at"] or r["created_at"]
            when_str = when.strftime("%d %b %H:%M") if when else "?"
            line = f"  task_key={r['id']}: \"{r['title']}\" — {r['status']} ({when_str})"
            if r["status"] == tasks_store.INTERRUPTED:
                line += " — use resume_task to continue it"
            elif r["status"] == "failed" and r["error"]:
                line += f" — error: {r['error']}"
            lines.append(line)

    if not lines:
        return "No background tasks."
    return "\n".join(lines)


register(
    Tool(
        name="list_tasks",
        description=(
            "List background tasks: this process's LIVE ones (queued, running, done, failed, "
            "cancelled) with elapsed time and current step, PLUS recent tasks from EARLIER "
            "process lifetimes (e.g. one interrupted by a restart) that this process didn't run "
            "itself — labeled with a numeric task_key. Use this to answer 'what are you working "
            "on', 'what's still running', 'did the earlier task finish', or to find a task's id "
            "before checking task_status, resuming it with resume_task (interrupted/failed/"
            "cancelled ones), or cancelling it. Always reflects real current state, not memory — "
            "check this instead of assuming a prior task's fate."
        ),
        parameters={"type": "object", "properties": {}},
        handler=_list_tasks,
    )
)
