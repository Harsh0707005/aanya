"""listen tool: start or stop listening to a conversation on the person's
computer, and read back what was said in any conversation aanya heard.

The recording happens inside the aanya desktop app on the person's own
computer (it owns the recorder, the on-screen indicator and the upload), so
start / stop are sent over the device link to their connected device. Reading
(status, list, get, search) and forget use the brain's own store, scoped to
the caller.

Declared runs_on="server" on purpose: the brain always runs this handler and
the handler picks the person's device, which works the same whether the brain
is this Mac (local) or aanya-server.
"""
from __future__ import annotations

import re

from .base import Tool
from .registry import register

_DEVICE_TOOL = "listen"
_PAGE_CHARS = 14_000
_NO_DEVICE = (
    "error: listening happens in the aanya desktop app on the person's computer, and no app that can "
    "listen is connected right now. Ask them to open the aanya app (signed in, latest version) and try again."
)


def _device():
    from .. import device_registry, origin_device, user_scope

    uid = str(user_scope.effective_user_id())
    live = [d for d in device_registry.registry.list_live(uid)
            if (getattr(d, "transport", "") or "") == "ws" and _DEVICE_TOOL in tuple(d.capabilities or ())]
    try:
        here = origin_device.current()
    except Exception:  # noqa: BLE001
        here = None
    live.sort(key=lambda d: 0 if here and d.device_id == here else 1)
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


def _one_line(row: dict) -> str:
    from ..listen import process

    when = (row.get("started_at") or "")[:16].replace("T", " ")
    state = {"listening": "listening now", "processing": "writing notes", "failed": "failed"}.get(row["status"], "")
    bits = [f"#{row['id']}", row.get("title") or "(untitled)", when, process.clock(row.get("duration_ms") or 0)]
    who = with_whom(row)
    if who:
        bits.append("with " + ", ".join(who[:8]))
    if state:
        bits.append(f"[{state}]")
    return " · ".join(b for b in bits if b)


def with_whom(row: dict) -> list[str]:
    """Who the conversation was with: the calendar invitation's people when
    there was a matching event, else the names heard in it."""
    notes = row.get("notes") or {}
    cal = (notes.get("calendar") or {}).get("attendees") or []
    return list(cal) or list(notes.get("people") or [])


def _day(value: str, name: str):
    import datetime as dt

    try:
        d = dt.datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{name} must be a date like 2026-11-24")
    return d if d.tzinfo else d.astimezone()


def _resolve(session_id):
    """The conversation meant: a number, or the newest one when none is given."""
    from ..listen import store

    if session_id not in (None, "", 0, "0"):
        try:
            return store.get(int(session_id))
        except (TypeError, ValueError):
            return None
    rows = store.list_sessions(1)
    return rows[0] if rows else None


def _status() -> str:
    from ..listen import process, store

    row = store.active()
    if row is None:
        return "Not listening right now."
    prog = process.progress(row["id"])
    return (f"Listening now: conversation #{row['id']}"
            + (f" “{row['title']}”" if row.get("title") else "")
            + f", {process.clock(row.get('duration_ms') or 0)} heard so far"
            + (f", {prog['waiting']} piece(s) still being transcribed" if prog["waiting"] else "")
            + ". Read it with action='get'.")


def _list(date_from: str = "", date_to: str = "", query: str = "") -> str:
    import datetime as dt

    from ..listen import store

    try:
        since = _day(date_from, "date_from") if date_from else None
        until = _day(date_to, "date_to") if date_to else None
    except ValueError as exc:
        return f"error: {exc}"
    if until is not None and len(str(date_to).strip()) <= 10:
        until += dt.timedelta(days=1)          # a bare date means the whole of that day
    rows = store.list_sessions(50, since=since, until=until, query=query or None)
    if not rows:
        return ("No conversation in that range." if (since or until or query)
                else "aanya has not listened to any conversation yet.")
    return "\n".join(_one_line(r) + (f"\n   {r['summary'][:200]}" if r.get("summary") else "") for r in rows)


def _notes_text(notes: dict | None) -> str:
    n = notes or {}
    out = []
    for key, head in (("decisions", "Decisions"), ("open_questions", "Open questions"), ("people", "People")):
        if n.get(key):
            out.append(f"{head}: " + "; ".join(n[key]))
    if n.get("action_items"):
        out.append("Action items:")
        for it in n["action_items"]:
            tail = ", ".join(x for x in (it.get("owner"), it.get("due")) if x)
            out.append(f"- {it['text']}" + (f" ({tail})" if tail else ""))
    return "\n".join(out)


def _get(session_id=None, query: str = "", last_minutes=None, page=1) -> str:
    from ..listen import process

    row = _resolve(session_id)
    if row is None:
        return "error: no such conversation (action='list' shows them)"
    rows = process.lines(row["id"])
    head = _one_line(row)
    if row.get("summary"):
        head += "\nSummary: " + row["summary"]
    extra = _notes_text(row.get("notes"))
    if extra:
        head += "\n" + extra
    if not rows:
        prog = process.progress(row["id"])
        return head + ("\n(Nothing transcribed yet." +
                       (f" {prog['waiting']} piece(s) are being transcribed." if prog["waiting"] else "") + ")")
    note = ""
    if last_minutes:
        try:
            cut = max(r["end_ms"] for r in rows) - int(float(last_minutes) * 60_000)
            rows = [r for r in rows if r["end_ms"] >= cut]
            note = f"(the last {last_minutes} minute(s))"
        except (TypeError, ValueError):
            pass
    q = (query or "").strip()
    if q:
        words = [w for w in re.findall(r"[^\W_]+", q.lower()) if len(w) > 2] or [q.lower()]
        hits = [i for i, r in enumerate(rows) if any(w in r["text"].lower() for w in words)]
        if not hits:
            return head + f"\n(No line mentions “{q}”.)"
        keep = sorted({j for i in hits for j in range(max(0, i - 2), min(len(rows), i + 3))})
        rows = [rows[j] for j in keep]
        note = f"(lines about “{q}”, with the lines around them)"
    text = process.render(rows)
    pages = max(1, -(-len(text) // _PAGE_CHARS))
    try:
        page = max(1, min(pages, int(page or 1)))
    except (TypeError, ValueError):
        page = 1
    if pages > 1:
        start = (page - 1) * _PAGE_CHARS
        text = text[start:start + _PAGE_CHARS]
        note = (note + " " if note else "") + f"(part {page} of {pages}; pass page= for the rest, or query= to find something)"
    return head + "\n\nTranscript " + note + "\n" + text


def _search(query: str) -> str:
    from ..listen import store

    q = (query or "").strip()
    if not q:
        return "error: search needs query"
    rows = store.search(q, 10)
    if not rows:
        return f"No conversation mentions “{q}”."
    out = []
    for r in rows:
        line = _one_line(r)
        m = re.search(r"[^\n]*" + re.escape(q) + r"[^\n]*", r.get("transcript") or "", re.I)
        if m:
            line += "\n   " + m.group(0)[:260]
        out.append(line)
    return "\n".join(out) + "\nRead one with action='get', session_id=<number>, query=<words>."


def _forget(session_id) -> str:
    from ..listen import process, store

    try:
        row = store.get(int(session_id))
    except (TypeError, ValueError):
        return "error: forget needs session_id (a number from list)"
    if row is None:
        return f"error: no conversation #{session_id}"
    process.forget_saved(row.get("saved"))
    store.delete(row["id"])
    return f"Deleted conversation #{row['id']}: its transcript, notes and audio."


def _listen(action: str, title: str = "", session_id=None, query: str = "", last_minutes=None, page=1,
            date_from: str = "", date_to: str = "") -> str:
    action = (action or "").strip().lower()
    if action == "start":
        return _call_device({"action": "start", "title": (title or "").strip()[:200]})
    if action == "stop":
        return _call_device({"action": "stop"}, timeout_s=120.0)
    if action == "status":
        return _status()
    if action == "list":
        return _list(date_from, date_to, query)
    if action == "get":
        return _get(session_id, query, last_minutes, page)
    if action == "search":
        return _search(query)
    if action == "forget":
        return _forget(session_id)
    return "error: action must be one of start, stop, status, list, get, search, forget"


register(Tool(
    name="listen",
    description=(
        "Listening: hear a meeting, call or any conversation on the person's computer (their microphone and "
        "the computer's own sound, so both sides of a call), and recall what was said. 'start' begins "
        "listening in their aanya desktop app, which shows an indicator the whole time (e.g. 'listen to this "
        "meeting', 'take notes on this call', 'start listening'); 'stop' ends it ('stop listening', 'the "
        "meeting is over') and notes are then written in the background. Only start when the person asks. "
        "'status' says whether she is listening. 'get' reads a conversation: its summary, decisions, action "
        "items and transcript (\"You\" is the person, \"Others\" is everyone else). It works WHILE listening "
        "too, for 'what did they just say' (last_minutes) or 'what was the deadline they mentioned' (query). "
        "With no session_id it reads the newest conversation. 'list' shows them with when each happened, how "
        "long it ran and who it was with; narrow it with date_from / date_to ('which meetings did I have "
        "this week', 'who did I talk to on Monday'). 'search' finds the "
        "ones that mention something, 'forget' deletes one with its audio. Use this for any question about "
        "what was said in a meeting or conversation she listened to."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["start", "stop", "status", "list", "get", "search", "forget"]},
            "title": {"type": "string", "description": "A name for the conversation, if the person gave one (start only)."},
            "session_id": {"type": "integer", "description": "Conversation number from list (get, forget). Omit on get for the newest."},
            "query": {"type": "string", "description": "Words to find (search; on get, returns only the matching lines with their surroundings)."},
            "last_minutes": {"type": "number", "description": "On get: only the last N minutes of the conversation."},
            "page": {"type": "integer", "description": "On get: which part of a long transcript (default 1)."},
            "date_from": {"type": "string", "description": "On list: first day to include, YYYY-MM-DD."},
            "date_to": {"type": "string", "description": "On list: last day to include, YYYY-MM-DD."},
        },
        "required": ["action"],
    },
    handler=_listen,
    parallel_safe=False,
    aliases={"id": "session_id", "name": "title", "minutes": "last_minutes"},
))
