"""Resume a task that didn't finish — most commonly one INTERRUPTED by this
process dying (a reload, a crash) mid-work. Real incident this exists for: a
background task doing a multi-round build-verify-fix cycle got killed by an
auto-reloader restart; the NEW process had no memory of it at all, and asked
to check on it, went off re-deriving context from scratch and chasing an
unrelated tangent instead of finishing the one real step left.

Unlike start_task (a brand-new request), this pulls the original task's real
progress from the durable action log (tasks/store.py + memory/store.py's
actions_for_source) and hands it back as context — so the new worker knows
what already happened instead of guessing or blindly redoing it.
"""

from ..memory import store as memory_store
from ..tasks import runner
from ..tasks import store as tasks_store
from .base import Tool
from .registry import register

_ACTIVE_STATUSES = {"queued", "running"}


def _format_trail(source: str) -> str:
    trail = memory_store.actions_for_source(source, limit=200)
    if not trail:
        return "(no tool calls were logged for it — it may not have gotten far, or logging was unavailable)"
    lines = []
    for a in trail:
        flag = "" if a["status"] == "ok" else f" [{a['status']}]"
        args = (a.get("args_preview") or "")[:150]
        out = (a.get("result_preview") or "")[:150]
        lines.append(f"- {a['tool_name']}{flag}: {args} -> {out}")
    return "\n".join(lines)


def build_resumed_request(row: dict, notes: str = "") -> str:
    """The brief for a worker continuing `row`: what happened, the original
    request, the real logged trail, and to verify current state first."""
    if row["status"] == tasks_store.INTERRUPTED:
        prior_outcome = (
            "It was INTERRUPTED — its owning process died mid-work (e.g. a restart), not "
            "because it failed on its own or the user cancelled it."
        )
    elif row["status"] == tasks_store.ARCHIVED:
        prior_outcome = (
            "It was auto-ARCHIVED as stale — it had been interrupted long ago and was closed "
            "as not pending, NOT because it failed or the user cancelled it."
        )
        if row.get("archived_reason"):
            prior_outcome += f" ({row['archived_reason']})"
    elif row["status"] == "failed":
        prior_outcome = f"It previously FAILED with: {row['error']}"
    elif row["status"] == "cancelled":
        prior_outcome = "It was previously CANCELLED by the user."
    else:
        prior_outcome = f"Its last known status was '{row['status']}'."

    resumed_request = (
        "This is a RESUMPTION of an earlier task that did not finish. "
        f"{prior_outcome}\n\n"
        "ORIGINAL REQUEST (this is still the actual goal — carry it out):\n"
        f"{row['request']}\n\n"
        "WHAT IT ALREADY DID (its logged tool calls, oldest first):\n"
        f"{_format_trail(row['source'])}\n\n"
        "IMPORTANT: do not blindly trust the above as still true — verify the CURRENT real "
        "state (files, deployed code, database rows, running services, whatever the task "
        "involves) before assuming any earlier step still holds; time has passed and things "
        "may have changed. Do not repeat a step you can confirm already succeeded. Do repeat "
        "anything you can't confirm actually landed. Pick up wherever the real state shows "
        "work is genuinely still needed, then finish the original goal."
    )
    if notes and notes.strip():
        resumed_request += f"\n\nADDITIONAL NOTE FROM THE USER: {notes.strip()}"

    return resumed_request


def _resume_task(task_key, notes: str = "") -> str:
    from .. import quota

    try:
        quota.check()  # production only; a no-op in dev
    except quota.QuotaExceeded as exc:
        return f"refused: {exc.message} Nothing was resumed."
    try:
        key = int(task_key)
    except (TypeError, ValueError):
        return (
            "error: task_key must be the numeric durable id shown by list_tasks for an "
            "earlier-session task — not a 't1'-style local id (those only make sense within "
            "the CURRENT process; use list_tasks to see the durable id)."
        )

    row = tasks_store.get_task(key)
    if row is None:
        return f"error: no persisted task with id {key}. Call list_tasks to see recent tasks."

    if row["status"] in _ACTIVE_STATUSES:
        return (
            f"refused: task {key} (\"{row['title']}\") currently shows status "
            f"'{row['status']}' — it may still be genuinely running (check list_tasks/"
            "task_status first). If its owning process actually died, the orphan sweep will "
            "mark it interrupted shortly; try again in a moment."
        )
    if row["status"] == "done":
        return (
            f"Task {key} (\"{row['title']}\") already completed successfully — nothing to "
            f"resume. Result: {row['result']}"
        )

    resumed_request = build_resumed_request(row, notes)
    new_task = runner.dispatch(
        title=f"Resume: {row['title']}",
        request=resumed_request,
        voice=True,
        resumed_from=key,
    )
    return (
        f"Resuming as new background task {new_task.id} (continuing task {key}, "
        f"\"{row['title']}\"). It has the original request plus a summary of what was "
        "already done, and has been told to verify current state before trusting old "
        "progress rather than redoing everything blindly. Tell the user briefly that you're "
        "resuming it; do NOT report a result yet."
    )


register(
    Tool(
        name="resume_task",
        description=(
            "Resume a background task that didn't finish — most often one marked "
            "'interrupted' (its owning process died mid-work, e.g. an auto-reload or crash), "
            "but also usable for one that failed or was cancelled. Unlike start_task, this "
            "pulls the original task's ACTUAL prior progress (its logged tool calls, not just "
            "its title) and hands it to the new worker as context, with an explicit instruction "
            "to verify current state rather than blindly redo or blindly trust old progress. "
            "Use this instead of re-deriving context from scratch or dispatching a brand-new "
            "task when list_tasks shows an earlier-session task that never actually finished. "
            "task_key is the NUMERIC durable id list_tasks shows for cross-session entries — "
            "not a current-process 't1'-style id."
        ),
        parameters={
            "type": "object",
            "properties": {
                "task_key": {
                    "type": "integer",
                    "description": "The durable numeric id of the interrupted/failed/cancelled task, as shown by list_tasks.",
                },
                "notes": {
                    "type": "string",
                    "description": "Optional extra instruction/context to add on top of the original request (e.g. something the user just said about it).",
                },
            },
            "required": ["task_key"],
        },
        handler=_resume_task,
    )
)
