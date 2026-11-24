"""import_memory: start learning from another assistant's export or handover.

The Memory screen is the usual way in; this is the same job for when the
person asks in chat, or when aanya has fetched the export herself.
"""
from __future__ import annotations

from pathlib import Path

from .. import user_workspace
from ..memory_import import process, store
from .base import Tool
from .registry import register


def _stop_this_task() -> None:
    """End the background task this call came from, so it cannot go on trying
    other routes after it has handed the import to the person."""
    try:
        from ..tasks import progress, runner

        tid = progress.current_task_id()
        task = runner.registry().get(tid) if tid else None
        if task is not None:
            task.cancel_event.set()
    except Exception:
        pass


def _import_memory(source: str = "other", path: str = "", text: str = "", import_id: int = 0,
                   action: str = "start", label: str = "", message: str = "") -> str:
    source = (source or "other").strip().lower()
    if source not in store.SOURCES:
        return "error: source must be chatgpt, claude or other"
    if action == "status":
        rows = store.list_imports(10)
        if not rows:
            return "No imports yet."
        return "\n".join(
            f"#{r['id']} {process.origin_label(r)}: {r['status']}"
            + (f", {r['saved']} things learned" if r.get("saved") else "")
            + (f" ({r['error']})" if r.get("error") else "")
            for r in rows)
    if action in ("need_user", "give_up"):
        if not import_id or store.get(import_id) is None:
            return "error: no such import"
        msg = " ".join((message or "").split())
        if action == "need_user" and len(msg) < 12:
            return ("error: say in `message`, in one plain sentence for the person, what you need from them "
                    "(e.g. 'Sign in to ChatGPT in my browser, then press Try again.').")
        process.block(import_id, msg or process._default_ask(source))
        _stop_this_task()
        return ("Recorded. The person now sees this in Memory with buttons to try again or upload the file "
                "themselves. STOP here: do not try another route, and end your run with one short sentence.")
    if action != "start":
        return "error: action must be start, status, need_user or give_up"
    waiting = int(import_id) if import_id and store.get(import_id) is not None else None
    if text and not path:
        if len(text.strip()) < 40:
            return "error: text is too short to learn from"
        new_id = process.begin_text(source, text.strip(), label=label)
        return f"Started import #{new_id}. It runs in the background." if new_id else "error: imports are unavailable right now"
    if not path:
        return "error: give path (the export file) or text (the other assistant's answer)"
    resolved, err = user_workspace.confine(path)
    if err or resolved is None:
        return f"error: {err or 'that path cannot be used'}"
    p = Path(resolved)
    if not p.is_file():
        return f"error: no file at {p}"
    if p.suffix.lower() not in (".zip", ".json", ".txt", ".md"):
        return "error: the export must be a .zip, .json, .txt or .md file"
    new_id = process.begin_file(source, p, filename=p.name, label=label, import_id=waiting)
    if not new_id:
        return "error: imports are unavailable right now"
    return (f"Started import #{new_id} from {p.name}. It runs in the background and the person sees progress "
            f"in Memory; what it learns shows there as imported from {store.SOURCES[source]}.")


register(
    Tool(
        name="import_memory",
        description=(
            "Bring the person's memory over from another assistant (ChatGPT, Claude, or any other). Give the "
            "export file they downloaded (path: a .zip or conversations.json) or the text another assistant "
            "wrote about them (text). It starts a background job that reads it and saves what it finds as "
            "ordinary memories, labelled as imported; the person watches progress in Memory. Use it when they "
            "ask to import, migrate or transfer their memory or history from another assistant. If they have "
            "no file yet, point them to Memory, then 'Bring memory over', which has the steps. "
            "action: start (default), status; and, only for an import a task brief asked you to fetch: need_user "
            "(with message: you hit something only the person can do, such as signing in or a code) or give_up."
        ),
        parameters={
            "type": "object",
            "properties": {
                "source": {"type": "string", "enum": ["chatgpt", "claude", "other"],
                           "description": "Which assistant it came from."},
                "path": {"type": "string", "description": "The export file: a .zip, .json, .txt or .md."},
                "text": {"type": "string", "description": "What another assistant wrote about the person, pasted in."},
                "label": {"type": "string", "description": "For source 'other': the assistant's name, e.g. Gemini."},
                "import_id": {"type": "integer", "description": "Only when a task brief gave you one."},
                "action": {"type": "string", "enum": ["start", "status", "need_user", "give_up"]},
                "message": {"type": "string", "description": "need_user: one plain sentence for the person saying what you need from them."},
            },
            "required": ["source"],
        },
        handler=_import_memory,
        parallel_safe=False,
    )
)
