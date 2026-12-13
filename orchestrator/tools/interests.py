"""interests — what aanya is keeping an eye out for on the person's behalf.

aanya builds this list herself from what the person asks
(orchestrator/initiative.py) and sometimes goes and looks things up for them
unasked. This tool lets a conversation see and change the list: when the
person says "stop looking for internships", "I found a flat, you can stop",
or "keep an eye out for cheap flights to Goa".
"""

from __future__ import annotations

from .. import initiative
from .base import Tool
from .registry import register


def _find(ref) -> dict | None:
    items = initiative.list_interests()
    try:
        wanted = int(ref)
        return next((i for i in items if i["id"] == wanted), None)
    except (TypeError, ValueError):
        pass
    text = str(ref or "").strip().lower()
    if not text:
        return None
    return (next((i for i in items if i["topic"].lower() == text), None)
            or next((i for i in items if text in i["topic"].lower() or i["topic"].lower() in text), None))


def _interests(action: str = "list", topic: str = "", detail: str = "", kind: str = "want",
               interest: str = "", enabled: bool | None = None) -> str:
    action = (action or "list").strip().lower()
    if action == "list":
        items = initiative.list_interests()
        state = initiative.get_state()
        head = ("She looks into these on her own from time to time."
                if state["enabled"] else "Looking into things on her own is switched OFF.")
        if not items:
            return head + " Nothing on the list yet."
        return head + "\n" + "\n".join(
            f"- #{i['id']} ({i['kind']}) {i['topic']}" + (f": {i['detail']}" if i["detail"] else "")
            for i in items)
    if action == "add":
        if not topic.strip():
            return "error: 'topic' is required to add an interest."
        new_id = initiative.save_interest(topic, detail, kind, strength=0.8)
        return f"Added (#{new_id}). She will look into it on her own when it seems worth it." if new_id \
            else "error: could not save it right now."
    if action in ("drop", "met"):
        found = _find(interest or topic)
        if not found:
            return "error: no interest on the list matches that. Use action='list' to see them."
        ok = initiative.close_interest(found["id"], "met" if action == "met" else "dropped")
        return (f"Done: she will no longer look into '{found['topic']}' on her own." if ok
                else "error: could not update it right now.")
    if action == "switch":
        if enabled is None:
            return "error: 'enabled' (true or false) is required for action='switch'."
        initiative.set_enabled(bool(enabled))
        return ("She will look into things on her own again." if enabled
                else "Switched off: she will not start anything on her own until it is switched back on.")
    return "error: unknown action. Use list, add, drop, met or switch."


register(
    Tool(
        name="interests",
        description=(
            "The list of things you keep an eye out for on the person's behalf and sometimes look "
            "into on your own, unasked (a job search, a taste, something they want). You build it "
            "yourself from what they ask; use this tool when THEY speak about it: 'stop looking "
            "for X' or 'not interested in X any more' (action='drop'), 'I found one, you can stop' "
            "(action='met'), 'keep an eye out for X' (action='add'), 'what are you watching for "
            "me' (action='list'), 'stop doing things on your own' / 'start again' "
            "(action='switch', enabled=false/true)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "add", "drop", "met", "switch"]},
                "topic": {"type": "string", "description": "For add: a few plain words, e.g. 'ML internships'."},
                "detail": {"type": "string", "description": "For add: the specifics that matter (city, budget, dates, tastes)."},
                "kind": {"type": "string", "enum": ["want", "like", "ongoing"]},
                "interest": {"type": "string", "description": "For drop/met: the interest's id or its topic."},
                "enabled": {"type": "boolean", "description": "For switch."},
            },
            "required": ["action"],
        },
        handler=_interests,
    )
)
