"""app_note — aanya's tool for remembering how to control a native app.

The desktop analog of site_note. When she works out how to do something in an
app — a quirk (Finder's search field isn't in the accessibility tree, use
vision), the working approach for a fiddly action (switch Slack workspace via
the far-left rail icons), where a control lives — she saves it here keyed by
the app's name. Next time she drives that app, the notes are surfaced to her
automatically, so she goes straight to what works instead of re-probing.

Generic over any app — nothing here is tied to a specific one.
"""

from __future__ import annotations

from .. import app_memory, deployment, shared_knowledge
from .base import Tool
from .registry import register

_BASE = ("save", "recall", "forget", "list_apps")
_SHARED_ACTIONS = ("flag", "moderate")
_VALID = _BASE + (_SHARED_ACTIONS if deployment.is_production() else ())


def _app_note(action: str, app: str = "", note: str = "", kind: str = "note", moderation: str = "") -> str:
    act = (action or "").strip().lower()
    if act not in _BASE + _SHARED_ACTIONS:
        return f"error: unknown action {action!r}. Valid: {', '.join(_VALID)}."

    if act in _SHARED_ACTIONS:
        if not shared_knowledge.enabled():
            return "Shared app knowledge is not active on this deployment."
        key = app_memory.app_key(app)
        if not key:
            return "error: 'app' is required."
        if act == "flag":
            if not (note or "").strip():
                return "error: 'note' (the shared hint to report) is required to flag."
            return shared_knowledge.flag("app_landmarks", key, note)
        return shared_knowledge.moderate("app_landmarks", key, note, moderation or "list")

    if act == "list_apps":
        apps = app_memory.known_apps()
        if not apps:
            return "You have no app-control notes yet."
        return "Apps you have control notes for:\n" + "\n".join(f"- {a}" for a in sorted(apps))

    a = (app or "").strip()
    if not a:
        return "error: 'app' (the app's name, e.g. Finder or Slack) is required."

    if act == "recall":
        m = app_memory.render_map(a)
        return m or f"No control notes yet for {a}."

    if act == "forget":
        n = (note or "").strip() or None
        removed = app_memory.forget(a, n)
        if n is None:
            return f"Cleared all control notes for {a} ({removed} removed)."
        return (
            f"Removed {removed} note(s) matching that on {a}."
            if removed else f"No note matching that on {a}."
        )

    # save
    n = (note or "").strip()
    if not n:
        return "error: 'note' (the thing to remember about controlling the app) is required to save."
    ok = app_memory.add(a, n, kind=(kind or "note"))
    if not ok:
        return "error: could not save the app note (store unavailable)."
    return f"Saved to your control notes for {a}: [{(kind or 'note').strip().lower()}] {n}"


register(
    Tool(
        name="app_note",
        description=(
            "Your durable memory of how to CONTROL a native app (Finder, Slack, etc.) with "
            "desktop_control. Save what you learn the moment you learn it, so next time you "
            "go straight to what works instead of re-probing the accessibility tree and "
            "falling back to vision by trial and error. Call it when: a control isn't in the "
            "AX tree and you had to use vision (save that as a 'quirk'); you found the working "
            "way to do a fiddly action (save the 'approach'); or you located where a control "
            "lives. Actions: save (app + note, optional kind: quirk/approach/element/path/note); "
            "recall (app — get what you know); forget (app, optional note); list_apps"
            + ("; flag (report a wrong/inappropriate shared hint from another user); moderate (admins only)" if deployment.is_production() else "")
            + ". When you "
            "start driving an app you've used before, its notes are shown to you automatically — "
            "this tool is for adding to them and looking one up on demand."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(_VALID),
                    "description": "save | recall | forget | list_apps",
                },
                "app": {
                    "type": "string",
                    "description": "The app's name (e.g. Finder, Slack, Safari). Required for save/recall/forget.",
                },
                "note": {
                    "type": "string",
                    "description": "For save: the concrete, reusable thing to remember (a quirk, an approach, where a control is). For forget: the exact note to drop (omit to clear the whole app).",
                },
                "kind": {
                    "type": "string",
                    "enum": list(app_memory.KINDS),
                    "description": "Optional category when saving: quirk (a gotcha), approach (how to do a thing), element (where a control is), path (a menu/shortcut route), note.",
                },
                **(
                    {
                        "moderation": {
                            "type": "string",
                            "enum": ["list", "hide", "unhide", "delete"],
                            "description": "Admin only, with action='moderate': list shared rows for the app, or hide/unhide/delete the one matching 'note'.",
                        }
                    }
                    if deployment.is_production()
                    else {}
                ),
            },
            "required": ["action"],
        },
        handler=_app_note,
        # Read-modify-write on shared per-app state — keep off the parallel path.
        parallel_safe=False,
    )
)
