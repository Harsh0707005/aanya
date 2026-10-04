from ..tasks import runner
from ..tasks import store as tasks_store
from .base import Tool
from .registry import register


def _from_store(task_id: str) -> str | None:
    """Fallback when the id isn't in THIS process's live registry — most
    likely because it belongs to an earlier process (a restart happened),
    or the model passed the durable numeric task_key instead of the local
    't1' id. Try BOTH: an all-digit id is the durable task_key (precise);
    otherwise best-guess by local_id (see find_by_local_id's own caveat)."""
    tid = (task_id or "").strip()
    row = None
    if tid.isdigit():
        row = tasks_store.get_task(int(tid))
    if row is None:
        row = tasks_store.find_by_local_id(tid)
    if row is None:
        return None
    out = f"{row['local_id']} (task_key={row['id']}, from an earlier session): \"{row['title']}\" — {row['status']}"
    if row["status"] == "done" and row["result"]:
        out += f". Result: {row['result']}"
    elif row["status"] == "failed" and row["error"]:
        out += f". Error: {row['error']}"
    elif row["status"] == tasks_store.INTERRUPTED:
        out += ". Its process died mid-work — use resume_task with task_key={} to continue it.".format(row["id"])
    return out


def _task_status(task_id: str) -> str:
    # Coerce first: the schema says string, but the model sometimes passes the
    # numeric task_key as an int, and "(int or '').strip()" threw
    # 'int object has no attribute strip', crashing the tool.
    task_id = str(task_id if task_id is not None else "").strip()
    task = runner.registry().get(task_id)
    if task is None:
        fallback = _from_store(task_id)
        if fallback is not None:
            return fallback
        return (
            f"error: no task with id '{task_id}' in this session, and none found in the "
            "durable task history either. Call list_tasks to see current and recent tasks."
        )
    s = task.summary()
    out = f"{s['id']}: \"{s['title']}\" — {s['status']} ({s['elapsed_seconds']}s)."
    if s["status"] == "done" and s["result"]:
        out += f" Result: {s['result']}"
    elif s["status"] == "failed" and s["error"]:
        out += f" Error: {s['error']}"
    if s["current_step"]:
        out += f" Currently/last: {s['current_step']}"
    thoughts = s.get("thoughts") or {}
    pending = thoughts.get("pending") or 0
    undelivered = thoughts.get("undelivered") or 0
    if pending > 0:
        out += f" Thoughts: {pending} waiting to be delivered"
    elif undelivered > 0:
        out += (
            f" Thoughts: {undelivered} undelivered (arrived after the task ended)"
        )
    activity = s["recent_activity"]
    if activity:
        out += "\nRecent activity (most recent last):\n" + "\n".join(
            f"  [{a['seconds_ago']}s ago] {a['message']}" for a in activity
        )
    return out


register(
    Tool(
        name="task_status",
        aliases={'id': 'task_id', 'task': 'task_id'},
        description=(
            "Get the status of a single background task by its id, including what it is "
            "ACTUALLY DOING right now (its current step and a recent-activity log with "
            "timestamps, populated automatically from its tool calls) and, if finished, its "
            "result or error. Falls back to the durable task history if the id isn't live in "
            "this process (e.g. after a restart), clearly labeling that case and pointing at "
            "resume_task if it was interrupted. Use it to answer 'how's the X task going' / "
            "'what is it doing right now' / 'did the earlier task finish'. Find the id with "
            "list_tasks first if you don't have it."
        ),
        parameters={
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "The task id (e.g. 't1') as shown by list_tasks or when the task was started.",
                }
            },
            "required": ["task_id"],
        },
        handler=_task_status,
    )
)
