import difflib
import re

from ..tasks import runner
from .base import Tool
from .registry import register

# Two dispatches of the same work must not both run — they'd duplicate effort
# and, for code tasks, edit the same files concurrently. This happened for real:
# Whisper hallucinated a command out of room noise, and the manager (with the
# original request still in recent-turn history) re-dispatched an in-flight
# tool-build as a second task. The transcript filter in voice/stt.py addresses
# that cause; this guard is the structural backstop, catching a duplicate
# whatever the reason (garbled audio, the user repeating themselves, the model
# losing track of what it already started).
_DUPLICATE_SIMILARITY = 0.85


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", (text or "").lower()).strip()


def _duplicate_of(request: str, title: str):
    """An active (queued/running) task that is effectively this same work, or
    None. Compares the request text, falling back to the title."""
    req, ttl = _normalize(request), _normalize(title)
    for task in runner.registry().active():
        # A monitor / scheduled run is not the user's work — it must never
        # block a start_task as a "duplicate" of it.
        if task.is_monitor():
            continue
        for new, existing in ((req, _normalize(task.request)), (ttl, _normalize(task.title))):
            if not new or not existing:
                continue
            if difflib.SequenceMatcher(None, new, existing).ratio() >= _DUPLICATE_SIMILARITY:
                return task
    return None


def _start_task(title: str, request: str, replace_running: bool = False) -> str:
    title = (title or "").strip()
    request = (request or "").strip()
    if not request:
        return "error: 'request' (the instruction to carry out) is required"
    if not title:
        title = request[:60]

    existing = _duplicate_of(request, title)
    replaced = ""
    if existing is not None:
        if not replace_running:
            return (
                f"refused: this is already running as task {existing.id} "
                f"(\"{existing.title}\", status {existing.status.value}) — not starting a "
                "duplicate. Do NOT dispatch this work again. If the user asked about it, "
                "tell them it's still in progress. If the user explicitly asked to retry / "
                "restart / run it again, call start_task again with replace_running=true, "
                f"which cancels {existing.id} first."
            )
        # The user asked for a fresh run: stop the old one (cooperatively — it
        # halts at its next step) and go ahead. Without this, an explicit
        # "try again" was refused as a duplicate for as long as the stale task
        # sat in the registry, and the only way out was restarting aanya.
        existing.cancel_event.set()
        replaced = f" Cancelled the earlier task {existing.id} first, as requested."

    from .. import conversations as conv_store

    task = runner.dispatch(
        title=title,
        request=request,
        voice=True,
        conversation_id=conv_store.current_id(),
    )
    return (
        f"Started background task {task.id}: \"{task.title}\".{replaced} It is running now "
        "in the background. Tell the user briefly that you've started it; do NOT report a "
        "result yet — you'll be notified when it finishes."
    )


register(
    Tool(
        name="start_task",
        description=(
            "Run a request as a background task so you (the manager) stay free to keep "
            "talking to the user. Use this for anything that isn't near-instant: integration "
            "work (email/calendar/Trello/etc.), cursor_agent/claude_code coding tasks, "
            "reconnaissance, or any multi-step tool work. Returns immediately with a task id; "
            "the work runs in the background and you're notified when it's done. Do NOT wait "
            "for it or claim a result — starting is not finishing."
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "Short human label naming the actual work, for status and spoken announcements (e.g. 'check Google emails on primary', 'reschedule the Trello card').",
                },
                "request": {
                    "type": "string",
                    "description": "The full, complete instruction the background worker should carry out — everything it needs to do the task without you.",
                },
                "replace_running": {
                    "type": "boolean",
                    "description": (
                        "Set true ONLY when the user explicitly asked to retry / restart / "
                        "run this again and start_task refused it as a duplicate of a task "
                        "that is still active: the earlier task is cancelled first, then "
                        "this one starts. Never set it on your own initiative."
                    ),
                },
            },
            "required": ["title", "request"],
        },
        handler=_start_task,
    )
)
