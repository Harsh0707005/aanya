"""Composio: one connection layer for hundreds of apps (Slack, Gmail, Notion,
Linear, HubSpot ...) instead of a hand-written integration per service.

aanya talks to Composio through a *session* (Composio's "tool router"). A
session exposes a small, FIXED set of meta tools — search for the right app
tool, fetch its schema, connect an account, run tools — so the model's tool
list stays the same size however many apps exist, which keeps the prompt
cache intact (see tools/composio_tools.py).

Isolation: each aanya user is a separate Composio user (``composio_user_id``),
so an account one person connects is never visible to another. The operator's
``COMPOSIO_API_KEY`` is a platform key (credentials.py treats ``COMPOSIO_*`` as
platform names); the per-user boundary is the Composio user id, not the key.

Best-effort like the rest of aanya: no key → every call returns a clear
"not configured" error, nothing raises.
"""

from __future__ import annotations

import os
import threading

from . import user_scope

_lock = threading.Lock()
_client = None
_sessions: dict[str, object] = {}  # composio user id -> session (per process)


def configured() -> bool:
    return bool((os.environ.get("COMPOSIO_API_KEY") or "").strip())


def composio_user_id(uid=None) -> str:
    """Stable Composio user id for an aanya user. The owner pseudo-user maps to
    ``aanya-owner`` so the owner's connections are the same on the Mac and on
    the server."""
    if uid is None:
        uid = user_scope.effective_user_id()
    if uid is None or str(uid) == str(user_scope.OWNER_USER_ID):
        return "aanya-owner"
    return f"aanya-{uid}"


def client():
    global _client
    with _lock:
        if _client is None:
            from composio import Composio

            _client = Composio(api_key=os.environ.get("COMPOSIO_API_KEY"))
        return _client


def session(uid=None, *, fresh: bool = False):
    """The current user's Composio session, created once per process."""
    cuid = composio_user_id(uid)
    with _lock:
        s = None if fresh else _sessions.get(cuid)
    if s is not None:
        return s
    s = client().sessions.create(user_id=cuid)
    with _lock:
        _sessions[cuid] = s
    return s


def execute(slug: str, arguments: dict | None) -> dict:
    """Run one session meta tool for the current user. Returns
    ``{"data": ..., "error": ...}``. A stale session is recreated once."""
    for attempt in (0, 1):
        s = session(fresh=bool(attempt))
        try:
            r = s.execute(slug, arguments=arguments or {})
        except Exception as exc:  # network, expired session, bad args
            msg = str(exc)
            if attempt == 0 and "session" in msg.lower():
                continue
            return {"data": None, "error": msg}
        return {"data": getattr(r, "data", None), "error": getattr(r, "error", None)}
    return {"data": None, "error": "could not open a Composio session"}


def connected_accounts(uid=None) -> list[dict]:
    """[{toolkit, status, id}] for the user's connected apps (for listings)."""
    if not configured():
        return []
    try:
        res = client().connected_accounts.list(user_ids=[composio_user_id(uid)])
    except Exception:
        return []
    out = []
    for it in getattr(res, "items", None) or []:
        tk = getattr(it, "toolkit", None)
        out.append({
            "toolkit": getattr(tk, "slug", None) or str(tk or ""),
            "status": str(getattr(it, "status", "") or ""),
            "id": getattr(it, "id", None),
        })
    return out


def reset_cache() -> None:
    with _lock:
        _sessions.clear()
