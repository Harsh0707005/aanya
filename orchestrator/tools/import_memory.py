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


def _import_memory(source: str = "other", path: str = "", text: str = "", import_id: int = 0,
                   action: str = "start", label: str = "") -> str:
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
    if action == "give_up":
        if not import_id or store.get(import_id) is None:
            return "error: no such import"
        store.update(import_id, finished=True, status="failed", stage="",
                     error="aanya asked for the export. When the email with the link arrives, upload the zip here.")
        return "Noted. Tell the person to upload the export zip in Memory when the email arrives."
    if action != "start":
        return "error: action must be start, status or give_up"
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
            "action: start (default), status, or give_up (only for an import you were asked to fetch and could not)."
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
                "action": {"type": "string", "enum": ["start", "status", "give_up"]},
            },
            "required": ["source"],
        },
        handler=_import_memory,
        parallel_safe=False,
    )
)
