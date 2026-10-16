"""See, keep or stop the processes aanya's background work started.

Anything a background task leaves running is cleaned up automatically once the
task is over (orchestrator/proc_guard.py). Use `keep` for something that is
meant to stay up after the task (a dev server the person asked for), and
`stop` to end one now.
"""

from __future__ import annotations

from .. import proc_guard
from .base import Tool
from .registry import register


def _processes(action: str = "list", pid: int | None = None) -> str:
    action = (action or "list").strip().lower()
    if action == "list":
        rows = proc_guard.listing()
        if not rows:
            return "No processes from aanya's background work are running."
        lines = []
        for r in rows:
            flags = []
            if r["keep"]:
                flags.append("kept")
            if r["finished"]:
                flags.append("its task is over")
            if r["orphaned"]:
                flags.append("orphaned")
            lines.append(
                f"pid {r['pid']} · {r['cpu']:.0f}% cpu · {r['command'][:120]}"
                + (f" · from {r['work']}" if r.get("work") else "")
                + (f" ({', '.join(flags)})" if flags else "")
            )
        recent = proc_guard.reaped[-5:]
        if recent:
            lines.append("Recently cleaned up: " + "; ".join(f"pid {x['pid']} {x['cmd'][:60]}" for x in recent))
        return "\n".join(lines)
    if pid is None:
        return f"error: '{action}' needs pid"
    if action == "keep":
        return (f"pid {pid} will be left running after its task ends."
                if proc_guard.keep(int(pid)) else f"error: pid {pid} isn't one of aanya's tracked processes")
    if action == "release":
        return (f"pid {pid} will be cleaned up when its task is over."
                if proc_guard.keep(int(pid), False) else f"error: pid {pid} isn't one of aanya's tracked processes")
    if action == "stop":
        return f"stopped pid {pid}." if proc_guard.stop(int(pid)) else f"error: pid {pid} isn't one of aanya's tracked processes"
    return "error: action must be list, keep, release or stop"


register(
    Tool(
        name="processes",
        aliases={"id": "pid", "process_id": "pid"},
        description=(
            "The processes your background tasks started (dev servers, builds, watchers, "
            "anything a shell command or coding agent left running). Whatever is still "
            "running when its task is over is cleaned up automatically. action=list shows "
            "them; keep <pid> leaves one running after its task (only when the person wants "
            "it up, e.g. a dev server they asked for); stop <pid> ends one now."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "keep", "release", "stop"]},
                "pid": {"type": "integer", "description": "Process id, for keep / release / stop."},
            },
            "required": ["action"],
        },
        handler=_processes,
        parallel_safe=False,
    )
)
