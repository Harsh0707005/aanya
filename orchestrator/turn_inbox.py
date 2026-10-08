"""Mid-turn messages for a running foreground answer ("interjections").

While aanya is still working on a spoken (or typed) request, the user can say
something more — a forgotten detail, a correction, "skip that, just give me the
total". Rather than starting a second, competing run, the client posts the text
here and the running ``core.run`` picks it up before its next model decision
(``thought_source``), the same way a background worker reads ``send_thought``.

One inbox per open run, keyed by (user, conversation). A post goes to the newest
open run for that conversation. When the run ends, anything it never got to read
is returned so the caller can send it as an ordinary next turn — nothing the user
said is dropped. In-process and thread-safe; never raises.
"""
from __future__ import annotations

import itertools
import threading

_lock = threading.Lock()
_ids = itertools.count(1)
# token -> {"key": (user, conversation), "items": [str], "open": bool}
_runs: dict[int, dict] = {}


def _key(conversation_id, user_id) -> tuple[str, str] | None:
    if conversation_id is None or str(conversation_id) == "":
        return None
    return (str(user_id or ""), str(conversation_id))


def open(conversation_id, user_id=None) -> int | None:  # noqa: A001 - mirrors close()
    key = _key(conversation_id, user_id)
    if key is None:
        return None
    with _lock:
        token = next(_ids)
        _runs[token] = {"key": key, "items": [], "open": True}
        return token


def post(conversation_id, text: str, user_id=None) -> bool:
    """Queue ``text`` for the newest open run of this conversation. False when none is open."""
    key = _key(conversation_id, user_id)
    text = (text or "").strip()
    if key is None or not text:
        return False
    with _lock:
        live = [t for t, r in _runs.items() if r["open"] and r["key"] == key]
        if not live:
            return False
        _runs[max(live)]["items"].append(text)
        return True


def drain(token) -> list[str]:
    """Everything posted since the last drain (the running loop calls this each step)."""
    if token is None:
        return []
    with _lock:
        run = _runs.get(token)
        if not run:
            return []
        items, run["items"] = run["items"], []
        return items


def close(token) -> list[str]:
    """End the run; return what it never read."""
    if token is None:
        return []
    with _lock:
        run = _runs.pop(token, None)
        return list(run["items"]) if run else []


def is_open(conversation_id, user_id=None) -> bool:
    key = _key(conversation_id, user_id)
    if key is None:
        return False
    with _lock:
        return any(r["open"] and r["key"] == key for r in _runs.values())
