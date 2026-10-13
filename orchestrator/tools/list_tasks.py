import os

from ..tasks import runner
from ..tasks import store as tasks_store
from .base import Tool
from .registry import register


def _list_tasks(include_archived: bool = False) -> str:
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

    # Scheduled / monitor runs stay out of the listing above (they are not
    # conversation work), but one that is RUNNING right now must be visible:
    # a job can start work through a schedule (a "refill" job dispatching
    # one-shot schedules), and when the user said stop, the manager saw
    # nothing running and reported "nothing is running" while two such runs
    # kept going. Finished ones stay hidden.
    active_monitor = [
        t
        for t in runner.registry().all()
        if runner.task_is_monitor(t) and not t.is_terminal() and runner.task_visible_to_caller(t)
    ]
    if active_monitor:
        if lines:
            lines.append("")
        lines.append(
            "Running now from a schedule or monitor (real work in progress; "
            "cancel_task stops it):"
        )
        for t in active_monitor:
            s = t.summary()
            line = f"  {s['id']}: \"{s['title']}\" — {s['status']} ({s['elapsed_seconds']}s)"
            if s["current_step"]:
                line += f" — now: {s['current_step']}"
            lines.append(line)

    # Cross-session tasks: rows this SAME process didn't create, so they're
    # not already covered by the live list above — from an earlier process
    # that died (a restart, a crash) or, if that dead process's own worker
    # never got to update the row, may show a stale 'queued'/'running' until
    # the next process's orphan sweep catches it. recent_tasks is already
    # scoped to the effective caller in the store.
    my_pid = os.getpid()

    def _is_monitor_row(r: dict) -> bool:
        # A monitor / scheduled run's durable source is 'schedule:...' or
        # 'watcher:...'. These are NOT conversation work — keep them out of the
        # manager's task listing (and so out of any assistant message built
        # from it). They are surfaced by the read-only GET /monitors API.
        return runner.source_is_monitor(str(r.get("source") or "").split(":", 1)[0])

    earlier = [
        r
        for r in tasks_store.recent_tasks(limit=15)
        if r["pid"] != my_pid and not _is_monitor_row(r)
    ]
    if include_archived:
        # Fetched separately: archived rows are old by definition, so they'd
        # never make it into the newest-first window above.
        earlier += [
            r
            for r in tasks_store.recent_tasks(limit=15, only_archived=True)
            if not _is_monitor_row(r)
        ]
    hidden = 0 if include_archived else tasks_store.count_archived()
    if earlier or hidden:
        if lines:
            lines.append("")
        lines.append("From earlier sessions (this process didn't run these):")
        for r in earlier:
            when = r["finished_at"] or r["started_at"] or r["created_at"]
            when_str = when.strftime("%d %b %H:%M") if when else "?"
            if r["status"] == tasks_store.ARCHIVED:
                line = (
                    f"  task_key={r['id']}: \"{r['title']}\" — archived/closed, NOT pending "
                    f"({when_str}) — {r.get('archived_reason') or 'auto-archived as stale'} "
                    "(resume_task can still revive it if it is genuinely wanted)"
                )
                lines.append(line)
                continue
            line = f"  task_key={r['id']}: \"{r['title']}\" — {r['status']} ({when_str})"
            if r["status"] == tasks_store.INTERRUPTED:
                line += " — use resume_task to continue it"
            elif r["status"] == "failed" and r["error"]:
                line += f" — error: {r['error']}"
            lines.append(line)
        if hidden:
            lines.append(
                f"  ({hidden} older task(s) are archived/closed as stale and hidden here — "
                "call list_tasks with include_archived=true to see them)"
            )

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
            "itself — labeled with a numeric task_key. Old interrupted tasks are auto-archived "
            "as stale and NOT shown unless include_archived=true is passed; archived ones are "
            "closed (NOT pending) but still retrievable and resumable. Use this to answer 'what are you working "
            "on', 'what's still running', 'did the earlier task finish', or to find a task's id "
            "before checking task_status, resuming it with resume_task (interrupted/failed/"
            "cancelled ones), or cancelling it. Always reflects real current state, not memory — "
            "check this instead of assuming a prior task's fate."
        ),
        parameters={
            "type": "object",
            "properties": {
                "include_archived": {
                    "type": "boolean",
                    "description": (
                        "Also list old interrupted tasks that were auto-archived as stale. "
                        "They are closed, NOT pending, and hidden by default. Default false."
                    ),
                },
            },
        },
        handler=_list_tasks,
    )
)
