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
import sys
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


# ------------------------------------------------- Connectors tab (desktop app)
_STATUS_MAP = {
    "ACTIVE": "connected", "INITIATED": "pending", "INITIALIZING": "pending",
    "EXPIRED": "expired", "FAILED": "failed", "INACTIVE": "disconnected", "REVOKED": "disconnected",
}


class AppsError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _account_states(uid=None) -> dict[str, str]:
    """{toolkit_slug: best status} for the user's accounts (ACTIVE wins)."""
    rank = {"connected": 4, "pending": 3, "expired": 2, "failed": 1, "disconnected": 0}
    out: dict[str, str] = {}
    try:
        res = client().connected_accounts.list(user_ids=[composio_user_id(uid)], limit=200)
    except Exception:
        return out
    for it in getattr(res, "items", None) or []:
        tk = getattr(getattr(it, "toolkit", None), "slug", None)
        if not tk:
            continue
        st = _STATUS_MAP.get(str(getattr(it, "status", "") or "").upper(), "disconnected")
        if rank[st] > rank.get(out.get(tk, "disconnected"), 0) or tk not in out:
            out[tk] = st
    return out


_CATALOG_TTL_S = 6 * 3600
_catalog_cache: dict = {"at": 0.0, "items": []}


def connect_kind(item) -> str | None:
    """How a person connects this app from the Connectors tab.

    ``"sign_in"``: Composio runs the sign-in (its own OAuth app, or the app's
    dynamic registration), so the person clicks Connect and approves.
    ``"api_key"``: Composio's connect page asks for a key, token or login from
    that platform. The person types it there; aanya never sees it.
    ``None``: nothing to connect (no-auth helpers), or only possible after the
    operator registers their own OAuth app with that company, so not offered.
    """
    schemes = [str(x).upper() for x in (getattr(item, "auth_schemes", None) or [])]
    managed = [str(x).upper() for x in (getattr(item, "composio_managed_auth_schemes", None) or [])]
    if getattr(item, "no_auth", False) or schemes in ([], ["NO_AUTH"]):
        return None
    if any(x.startswith("OAUTH") for x in managed) or "DCR_OAUTH" in schemes:
        return "sign_in"
    if any(x not in ("OAUTH1", "OAUTH2", "NO_AUTH") for x in schemes):
        return "api_key"
    return None


def catalog(force: bool = False) -> list:
    """Every Composio toolkit, most used first. The catalog is the same for
    every user, so it is fetched once and cached for a few hours."""
    import time

    with _lock:
        fresh = time.time() - _catalog_cache["at"] < _CATALOG_TTL_S and _catalog_cache["items"]
        if fresh and not force:
            return _catalog_cache["items"]
    items, cursor = [], None
    for _ in range(20):
        kw = {"limit": 1000, "sort_by": "usage"}
        if cursor:
            kw["cursor"] = cursor
        res = client().toolkits.list(**kw)
        page = list(getattr(res, "items", None) or [])
        items += page
        cursor = getattr(res, "next_cursor", None)
        if not cursor or not page:
            break
    with _lock:
        _catalog_cache.update(at=time.time(), items=items)
    return items


def _app_view(item, states: dict[str, str]) -> dict:
    meta = getattr(item, "meta", None)
    cats = [getattr(c, "name", None) for c in (getattr(meta, "categories", None) or [])]
    slug = getattr(item, "slug", None) or ""
    name = getattr(item, "name", None) or slug
    kind = connect_kind(item)
    return {
        "slug": slug,
        "name": name,
        "logo": getattr(meta, "logo", None),
        "description": (getattr(meta, "description", None) or "")[:200],
        "category": next((c for c in cats if c), None),
        "status": states.get(slug, "disconnected"),
        "no_auth": bool(getattr(item, "no_auth", False)),
        # "sign_in" (click and approve) or "api_key" (enter a key from that
        # platform on Composio's page); the tab says which before connecting.
        "connect": kind,
        "connect_hint": (
            f"You'll need an API key from {name}. You enter it on the connect page; aanya never sees it."
            if kind == "api_key" else None
        ),
        "key_help_url": getattr(item, "auth_guide_url", None) if kind == "api_key" else None,
    }


def list_apps(search: str | None = None, cursor: str | None = None, limit: int = 50,
              kind: str | None = None) -> dict:
    """Every app a person can connect, most popular first, paged by ``cursor``.

    Page one of the unsearched list starts with the apps the user has already
    connected (or started connecting), so they never scroll for them; later
    pages leave those out. ``search`` matches the name, id or description;
    ``kind`` ("sign_in" or "api_key") narrows to one way of connecting.
    """
    if not configured():
        return {"configured": False, "apps": [], "next_cursor": None}
    limit = max(1, min(int(limit or 50), 100))
    states = _account_states()
    items = catalog()
    by_slug = {getattr(i, "slug", None): i for i in items}
    mine = [k for k, v in states.items()
            if v != "disconnected" and k in by_slug and (not kind or connect_kind(by_slug[k]) == kind)]
    q = (search or "").strip().lower()
    pool = [i for i in items if connect_kind(i) and (not kind or connect_kind(i) == kind)]
    if q:
        def hit(i):
            m = getattr(i, "meta", None)
            text = f"{getattr(i, 'name', '')} {getattr(i, 'slug', '')} {getattr(m, 'description', '') or ''}"
            return q in text.lower()
        rows = [i for i in pool if hit(i)]
    else:
        rows = [by_slug[k] for k in mine] + [i for i in pool if getattr(i, "slug", None) not in mine]
    try:
        start = max(0, int(cursor or 0))
    except ValueError:
        start = 0
    page = rows[start:start + limit]
    nxt = str(start + limit) if start + limit < len(rows) else None
    return {"configured": True, "apps": [_app_view(i, states) for i in page], "next_cursor": nxt,
            "total": len(rows)}


def app(slug: str) -> dict:
    if not configured():
        raise AppsError(503, "App connections aren't set up on this server yet.")
    slug = (slug or "").strip().lower()
    item = next((i for i in catalog() if getattr(i, "slug", None) == slug), None)
    if item is None:
        raise AppsError(404, "That app wasn't found.")
    return _app_view(item, _account_states())


def connect(slug: str) -> dict:
    if not configured():
        raise AppsError(503, "App connections aren't set up on this server yet.")
    slug = (slug or "").strip().lower()
    try:
        req = session().authorize(slug)
    except Exception as exc:
        print(f"[composio] connect {slug} failed: {exc}", file=sys.stderr)
        raise AppsError(502, "Couldn't start connecting that app. Try again in a moment.")
    url = getattr(req, "redirect_url", None)
    if not isinstance(url, str) or not url.startswith("http"):
        raise AppsError(502, "The app didn't return a sign-in link.")
    return {"slug": slug, "redirect_url": url}


def disconnect(slug: str) -> dict:
    if not configured():
        raise AppsError(503, "App connections aren't set up on this server yet.")
    slug = (slug or "").strip().lower()
    c = client()
    removed = 0
    try:
        res = c.connected_accounts.list(user_ids=[composio_user_id()], toolkit_slugs=[slug], limit=50)
        for it in getattr(res, "items", None) or []:
            c.connected_accounts.delete(it.id)
            removed += 1
    except Exception as exc:
        print(f"[composio] disconnect {slug} failed: {exc}", file=sys.stderr)
        raise AppsError(502, "Couldn't disconnect that app. Try again in a moment.")
    return {"slug": slug, "removed": removed}
