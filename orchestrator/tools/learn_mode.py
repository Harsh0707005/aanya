"""learn_mode tool: start/stop a teach-by-demonstration recording, and list or
forget what was learned.

The recording itself happens on the user's Mac, inside the aanya desktop app
(it owns the recorder, the on-screen indicator and the upload), so start /
stop / status are sent over the app-native device link to the user's own
connected Mac (device_link.hub, user-scoped via device_registry). list and
forget read the brain's learn_sessions store directly.

Declared runs_on="server" on purpose: the brain always runs this handler and
the handler itself picks the user's device, which works the same whether the
brain is this Mac (local mode) or aanya-server.
"""
from __future__ import annotations

from .base import Tool
from .registry import register

_DEVICE_TOOL = "learn_mode"
_NO_DEVICE = (
    "error: learn mode records on your Mac, and the aanya desktop app isn't connected right now. "
    "Open the aanya desktop app (signed in) and try again — or press Cmd+Shift+L in the app to start."
)


def _device():
    from .. import device_registry, user_scope

    uid = str(user_scope.effective_user_id())
    live = [d for d in device_registry.registry.list_live(uid)
            if (getattr(d, "transport", "") or "") == "ws" and _DEVICE_TOOL in tuple(d.capabilities or ())]
    return uid, (live[0] if live else None)


def _call_device(args: dict, timeout_s: float = 60.0) -> str:
    from .. import device_link

    uid, dev = _device()
    if dev is None:
        return _NO_DEVICE
    res = device_link.hub.call(uid, dev.device_id, _DEVICE_TOOL, args, timeout_s=timeout_s)
    if not res.get("ok"):
        return f"error: {res.get('error') or 'the desktop app did not answer'}"
    payload = res.get("payload") or {}
    return str(payload.get("text") or payload)


def _fmt_session(s: dict) -> str:
    bits = [f"#{s['id']}", s.get("title") or s.get("topic") or "(untitled)", f"[{s.get('status')}]"]
    if s.get("stage") and s.get("status") == "processing":
        bits.append(f"— {s['stage']}")
    if s.get("error"):
        bits.append(f"— {s['error'][:120]}")
    return " ".join(bits)


def _list() -> str:
    from ..learn import store

    rows = store.list_sessions(20)
    if not rows:
        return "Nothing learned by demonstration yet."
    lines = []
    for r in rows:
        line = _fmt_session(r)
        k = r.get("knowledge") or {}
        procs = [p.get("title") for p in (k.get("procedures") or [])]
        if procs:
            line += " — can do: " + "; ".join(procs[:4])
        lines.append(line)
    return "\n".join(lines)


def _forget(session_id) -> str:
    from .. import app_memory, site_memory
    from ..learn import store
    from ..workflows import store as wf_store

    try:
        sid = int(session_id)
    except (TypeError, ValueError):
        return "error: forget needs session_id (a number from list)"
    row = store.get(sid)
    if row is None:
        return f"error: no learn session #{sid}"
    k = row.get("knowledge") or {}
    removed = 0
    for site in k.get("sites") or []:
        for lm in site.get("landmarks") or []:
            removed += site_memory.forget(site.get("host", ""), lm.get("note"))
    for app in k.get("apps") or []:
        for n in app.get("notes") or []:
            removed += app_memory.forget(app.get("app", ""), n.get("note"))
    for wf in (k.get("saved") or {}).get("workflows") or []:
        if wf.get("id") and wf_store.delete(int(wf["id"])):
            removed += 1
    store.delete(sid)
    return f"Forgot learn session #{sid} and {removed} landmark(s)/workflow(s) it had taught."


def _learn_mode(action: str, topic: str = "", session_id=None) -> str:
    action = (action or "").strip().lower()
    if action == "start":
        return _call_device({"action": "start", "topic": (topic or "").strip()[:200]})
    if action == "stop":
        return _call_device({"action": "stop"}, timeout_s=90.0)
    if action == "status":
        return _call_device({"action": "status"})
    if action == "list":
        return _list()
    if action == "forget":
        return _forget(session_id)
    return "error: action must be one of start, stop, status, list, forget"


register(Tool(
    name="learn_mode",
    description=(
        "Learn mode: the user TEACHES you by demonstration. 'start' begins recording their Mac screen, their "
        "spoken narration and what they click/type (passwords are never recorded) while they show you how to "
        "use a website or app — e.g. 'aanya, learn this', 'watch how I check attendance on my college portal', "
        "'let me teach you how to use X'. 'stop' ends it (also when they say 'done', 'that's it', 'stop "
        "learning'); the recording is then uploaded and processed in the background into site maps, guided "
        "workflows and facts you will use automatically next time. 'status' says whether it is recording. "
        "'list' shows what was learned; 'forget' deletes one session and what it taught. After 'start', tell "
        "the user in one short sentence that you're watching and to narrate as they go, and stay quiet."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["start", "stop", "status", "list", "forget"]},
            "topic": {"type": "string", "description": "What is being taught, in a few words, e.g. 'university portal grades and attendance' (start only)."},
            "session_id": {"type": "integer", "description": "Learn session number (forget only)."},
        },
        "required": ["action"],
    },
    handler=_learn_mode,
    parallel_safe=False,
))
