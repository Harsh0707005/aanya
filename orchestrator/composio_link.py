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
import re
import sys
import threading
import time

from . import user_scope

_lock = threading.Lock()
_client = None
_sessions: dict[str, object] = {}  # composio user id -> session (per process)


# A person may connect several accounts of one app ("work" and "personal"
# Gmail). With more than one, every app action must name the account, so aanya
# never acts on the wrong one by default.
MAX_ACCOUNTS_PER_APP = 10
MULTI_ACCOUNT = {"enable": True, "max_accounts_per_toolkit": MAX_ACCOUNTS_PER_APP,
                 "require_explicit_selection": True}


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


# ------------------------------------------------- our own OAuth apps
# A few apps (Google Chat, X, ...) are in Composio's catalogue but Composio
# has no sign-in of its own for them: the company requires each product to
# register its OWN OAuth app. For those the operator sets
#   AANYA_OAUTH_<APP>_CLIENT_ID / AANYA_OAUTH_<APP>_CLIENT_SECRET
# (optionally AANYA_OAUTH_<APP>_SCOPES, comma separated) and aanya registers
# them with Composio once as an "auth config". From then on the app connects
# like any other: it is listed in Connectors, and its actions run through the
# same Composio tools. AANYA_* names are platform names (credentials.py), so
# these never reach a user's own environment.
#
# The redirect address to register with the company is Composio's:
OAUTH_REDIRECT_URI = "https://backend.composio.dev/api/v1/auth-apps/add"

# What aanya asks for when the operator did not choose scopes. Read access
# first: connecting should not ask a person for more than the feature needs.
_DEFAULT_SCOPES = {
    "google_chat": (
        "https://www.googleapis.com/auth/chat.spaces.readonly,"
        "https://www.googleapis.com/auth/chat.messages.readonly,"
        "https://www.googleapis.com/auth/chat.memberships.readonly,"
        "https://www.googleapis.com/auth/userinfo.email"
    ),
}
_AUTH_CONFIG_NAME = "aanya-{slug}"
_auth_config_ids: dict[str, str | None] = {}


def _env_key(slug: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", (slug or "").upper()).strip("_")


def operator_oauth(slug: str) -> dict | None:
    """The operator's own OAuth app for this toolkit, from the environment."""
    key = _env_key(slug)
    cid = (os.environ.get(f"AANYA_OAUTH_{key}_CLIENT_ID") or "").strip()
    secret = (os.environ.get(f"AANYA_OAUTH_{key}_CLIENT_SECRET") or "").strip()
    if not cid or not secret:
        return None
    scopes = (os.environ.get(f"AANYA_OAUTH_{key}_SCOPES") or _DEFAULT_SCOPES.get(slug) or "").strip()
    return {"client_id": cid, "client_secret": secret, "scopes": scopes}


def operator_oauth_slugs() -> list[str]:
    """Toolkits the operator has registered an OAuth app for."""
    out = []
    for name in os.environ:
        m = re.match(r"^AANYA_OAUTH_([A-Z0-9_]+)_CLIENT_ID$", name)
        if m and operator_oauth(m.group(1).lower()):
            out.append(m.group(1).lower())
    return sorted(out)


def _auth_config_id(slug: str) -> str | None:
    """Composio's id for our OAuth app on this toolkit, created on first use."""
    app_ = operator_oauth(slug)
    if not app_:
        return None
    with _lock:
        if _auth_config_ids.get(slug):
            return _auth_config_ids[slug]
    name = _AUTH_CONFIG_NAME.format(slug=slug)
    found = None
    try:
        res = client().auth_configs.list(toolkit_slug=slug)
        for row in getattr(res, "items", None) or []:
            if getattr(row, "name", None) == name and not getattr(row, "is_composio_managed", False):
                found = getattr(row, "id", None)
                break
    except Exception as exc:
        print(f"[composio] auth config lookup for {slug} failed: {exc}", file=sys.stderr)
    if not found:
        creds = {"client_id": app_["client_id"], "client_secret": app_["client_secret"]}
        if app_["scopes"]:
            creds["scopes"] = app_["scopes"]
        try:
            made = client().auth_configs.create(slug, {
                "type": "use_custom_auth", "auth_scheme": "OAUTH2", "name": name, "credentials": creds,
            })
            found = getattr(made, "id", None) or getattr(getattr(made, "auth_config", None), "id", None)
        except Exception as exc:
            print(f"[composio] could not register our OAuth app for {slug}: {exc}", file=sys.stderr)
            return None
    with _lock:
        _auth_config_ids[slug] = found
    return found


def _operator_auth_configs() -> dict[str, str]:
    out = {}
    for slug in operator_oauth_slugs():
        acid = _auth_config_id(slug)
        if acid:
            out[slug] = acid
    return out


def session(uid=None, *, fresh: bool = False):
    """The current user's Composio session, created once per process."""
    cuid = composio_user_id(uid)
    with _lock:
        s = None if fresh else _sessions.get(cuid)
    if s is not None:
        return s
    kw = {}
    ours = _operator_auth_configs()
    if ours:
        kw["auth_configs"] = ours          # these apps sign in through our own OAuth app
    s = client().sessions.create(user_id=cuid, multi_account=MULTI_ACCOUNT, **kw)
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
        _auth_config_ids.clear()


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


_RANK = {"connected": 4, "pending": 3, "expired": 2, "failed": 1, "disconnected": 0}


def _accounts(uid=None) -> dict[str, list[dict]]:
    """{toolkit_slug: [{id, name, status}]} for the user's accounts, oldest
    first. ``name`` is the alias the user chose (or was given by default)."""
    out: dict[str, list[dict]] = {}
    try:
        res = client().connected_accounts.list(user_ids=[composio_user_id(uid)], limit=200,
                                               order_by="created_at", order_direction="asc")
    except Exception:
        return out
    for it in getattr(res, "items", None) or []:
        tk = getattr(getattr(it, "toolkit", None), "slug", None)
        if not tk:
            continue
        status = _STATUS_MAP.get(str(getattr(it, "status", "") or "").upper(), "disconnected")
        if status == "disconnected":
            continue
        rows = out.setdefault(tk, [])
        rows.append({"id": getattr(it, "id", None), "name": getattr(it, "alias", None) or f"Account {len(rows) + 1}",
                     "status": status})
    return out


def _best(rows: list[dict]) -> str:
    best = "disconnected"
    for r in rows:
        if _RANK.get(r["status"], 0) > _RANK[best]:
            best = r["status"]
    return best


def _account_states(uid=None) -> dict[str, str]:
    """{toolkit_slug: best status} for the user's accounts (connected wins)."""
    return {tk: _best(rows) for tk, rows in _accounts(uid).items()}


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
    # OAuth that Composio does not run itself (Google Chat): offered once the
    # operator has registered aanya's own OAuth app for it (operator_oauth).
    if operator_oauth(str(getattr(item, "slug", "") or "")):
        return "sign_in"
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


def _app_view(item, states: dict[str, str], accounts: dict[str, list[dict]] | None = None) -> dict:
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
        # Every account connected for this app, oldest first: [{id, name, status}].
        "accounts": list((accounts or {}).get(slug, [])),
        "max_accounts": MAX_ACCOUNTS_PER_APP,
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
    accounts = _accounts()
    states = {tk: _best(rows) for tk, rows in accounts.items()}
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
    return {"configured": True, "apps": [_app_view(i, states, accounts) for i in page], "next_cursor": nxt,
            "total": len(rows)}


def app(slug: str) -> dict:
    if not configured():
        raise AppsError(503, "App connections aren't set up on this server yet.")
    slug = (slug or "").strip().lower()
    item = next((i for i in catalog() if getattr(i, "slug", None) == slug), None)
    if item is None:
        raise AppsError(404, "That app wasn't found.")
    accounts = _accounts()
    return _app_view(item, {tk: _best(r) for tk, r in accounts.items()}, accounts)


_ALIAS_RE = re.compile(r"^[\w .@'&+-]{1,40}$", re.UNICODE)


def clean_name(name) -> str:
    """A person's own name for an account ("Work", "personal gmail"). Plain
    words only, up to 40 characters."""
    text = " ".join(str(name or "").split())
    if not text:
        raise AppsError(400, "Give the account a name.")
    if not _ALIAS_RE.match(text):
        raise AppsError(400, "Use up to 40 letters, numbers or spaces for the name.")
    return text


def _require_configured() -> None:
    if not configured():
        raise AppsError(503, "App connections aren't set up on this server yet.")


def _own_account(slug: str, account_id: str) -> dict:
    """The caller's own account of this app, or a 404. Account ids are checked
    against the caller's own Composio user, never trusted from the request."""
    for row in _accounts().get(slug, []):
        if row["id"] == account_id:
            return row
    raise AppsError(404, "That account wasn't found.")


def _default_name(rows: list[dict]) -> str:
    taken = {r["name"].lower() for r in rows}
    n = len(rows) + 1
    while f"account {n}" in taken:
        n += 1
    return f"Account {n}"


def connect(slug: str, name: str | None = None, account_id: str | None = None) -> dict:
    """A sign-in link for one more account of this app, under the name the
    person chose. With ``account_id`` it reconnects that account (an expired
    or unfinished one) under its existing name."""
    _require_configured()
    slug = (slug or "").strip().lower()
    rows = _accounts().get(slug, [])
    c = client()
    if account_id:
        old = _own_account(slug, account_id)
        alias = old["name"]
        if old["status"] == "connected":
            raise AppsError(409, f"{alias} is already connected.")
        try:
            c.connected_accounts.delete(account_id)
        except Exception as exc:
            print(f"[composio] reconnect cleanup {slug} failed: {exc}", file=sys.stderr)
    else:
        alias = clean_name(name) if name not in (None, "") else _default_name(rows)
        clash = next((r for r in rows if r["name"].lower() == alias.lower()), None)
        if clash and clash["status"] == "connected":
            raise AppsError(409, f"You already have an account named {alias}. Pick another name.")
        live = [r for r in rows if r["status"] in ("connected", "pending")]
        if not clash and len(live) >= MAX_ACCOUNTS_PER_APP:
            raise AppsError(409, f"You can connect up to {MAX_ACCOUNTS_PER_APP} accounts of one app.")
        if clash:                      # an unfinished or expired one with this name: start it again
            try:
                c.connected_accounts.delete(clash["id"])
            except Exception as exc:
                print(f"[composio] replace {slug} failed: {exc}", file=sys.stderr)
    try:
        req = session().authorize(slug, alias=alias)
    except Exception as exc:
        print(f"[composio] connect {slug} failed: {exc}", file=sys.stderr)
        raise AppsError(502, "Couldn't start connecting that app. Try again in a moment.")
    url = getattr(req, "redirect_url", None)
    if not isinstance(url, str) or not url.startswith("http"):
        raise AppsError(502, "The app didn't return a sign-in link.")
    return {"slug": slug, "redirect_url": url, "name": alias, "account_id": getattr(req, "id", None)}


def disconnect(slug: str, account_id: str | None = None) -> dict:
    """Remove one account (``account_id``) or every account of this app."""
    _require_configured()
    slug = (slug or "").strip().lower()
    c = client()
    targets = [_own_account(slug, account_id)] if account_id else _accounts().get(slug, [])
    removed = 0
    try:
        for row in targets:
            c.connected_accounts.delete(row["id"])
            removed += 1
    except Exception as exc:
        print(f"[composio] disconnect {slug} failed: {exc}", file=sys.stderr)
        raise AppsError(502, "Couldn't disconnect that app. Try again in a moment.")
    return {"slug": slug, "removed": removed}


def rename(slug: str, account_id: str, name) -> dict:
    """Give one of the person's accounts a new name."""
    _require_configured()
    slug = (slug or "").strip().lower()
    row = _own_account(slug, account_id)
    alias = clean_name(name)
    if any(r["name"].lower() == alias.lower() and r["id"] != account_id for r in _accounts().get(slug, [])):
        raise AppsError(409, f"You already have an account named {alias}. Pick another name.")
    try:
        client().connected_accounts.update(account_id, alias=alias)
    except Exception as exc:
        print(f"[composio] rename {slug} failed: {exc}", file=sys.stderr)
        raise AppsError(502, "Couldn't rename that account. Try again in a moment.")
    return {"slug": slug, "account_id": row["id"], "name": alias}


# --------------------------------------------- showing app work in the chat
# Two activity lines the desktop chat renders as more than text (they reach
# every client as plain lines, and are saved with the message, so a reopened
# conversation shows them too):
#   "using app gmail: Gmail · Send email · Work"  → a step with the app's logo
#   "connect app gmail: Gmail · Work"             → a Connect card under the reply
# The word after "app" is the app's id; the rest is for people.

def app_name(slug: str) -> str:
    slug = (slug or "").strip().lower()
    try:
        for item in catalog():
            if getattr(item, "slug", None) == slug:
                return getattr(item, "name", None) or slug
    except Exception:
        pass
    return slug.replace("_", " ").title()


def describe_action(tool_slug: str) -> tuple[str, str, str]:
    """(app id, app name, action in words) for a Composio action id such as
    GOOGLECALENDAR_CREATE_EVENT → ("googlecalendar", "Google Calendar",
    "Create event"). The app is the longest catalog id the action starts
    with, since app ids can contain underscores (microsoft_teams)."""
    upper = (tool_slug or "").strip().upper()
    best = ""
    try:
        for item in catalog():
            slug = str(getattr(item, "slug", "") or "")
            if slug and upper.startswith(slug.upper() + "_") and len(slug) > len(best):
                best = slug
    except Exception:
        pass
    if not best:
        best = upper.split("_", 1)[0].lower()
    rest = upper[len(best) + 1:] if upper.lower().startswith(best + "_") else upper
    words = rest.replace("_", " ").strip().lower()
    action = words[:1].upper() + words[1:] if words else "Action"
    return best.lower(), app_name(best), action


def _announce(text: str) -> None:
    try:
        from . import ui

        ui.write_line(ui.sub_status_line(ui.current_label(), text))
    except Exception:
        pass


def announce_action(tool_slug: str, account: str | None = None) -> None:
    slug, name, action = describe_action(tool_slug)
    tail = f" · {account}" if account else ""
    _announce(f"using app {slug}: {name} · {action}{tail}")


# ── sign-in links that keep not completing ──────────────────────────────
# A person on WhatsApp asked to link their email and was sent five fresh links
# in a row, none of which worked, without once being asked what they saw. The
# tools that hand out a link count the links given per person and app; from
# the third one in half an hour the result tells aanya to stop and ask.
_LINK_WINDOW_S = 30 * 60
_LINKS_BEFORE_ASKING = 2
_link_times: dict[tuple[str, str], list[float]] = {}
_link_lock = threading.Lock()

STUCK_NOTE = (
    "This is sign-in link number {n} for {app} in the last half hour and none of them was completed. "
    "Do NOT just send it. First tell the person plainly that the earlier links did not go through and "
    "ask what they saw when they opened one: a blank page, an error message (which words), a page saying "
    "the link expired, the wrong Google account, or nothing at all. Give this link only alongside that "
    "question, on its own line, and say it stops working after about 10 minutes. If they have already "
    "told you what went wrong and a fresh link did not fix it, stop sending links and offer another way: "
    "opening it in a laptop browser instead of the phone, or connecting from the Connectors screen of "
    "the aanya desktop app."
)


def note_link_given(slug: str, uid=None) -> int:
    """Record that a sign-in link for `slug` was just handed out; returns how
    many were handed out for this person and app within the window."""
    key = (composio_user_id(uid), (slug or "").strip().lower())
    now = time.time()
    with _link_lock:
        times = [t for t in _link_times.get(key, []) if now - t < _LINK_WINDOW_S]
        times.append(now)
        _link_times[key] = times
        return len(times)


def links_settled(slug: str, uid=None) -> None:
    """The app got connected: forget the failed attempts."""
    with _link_lock:
        _link_times.pop((composio_user_id(uid), (slug or "").strip().lower()), None)


def stuck_note(slug: str, uid=None) -> str:
    """Call when a link is handed out. Empty until the links keep failing."""
    n = note_link_given(slug, uid)
    return STUCK_NOTE.format(n=n, app=app_name(slug)) if n > _LINKS_BEFORE_ASKING else ""


def announce_connect(slug: str, name: str | None = None) -> None:
    slug = (slug or "").strip().lower()
    tail = f" · {name}" if name else ""
    _announce(f"connect app {slug}: {app_name(slug)}{tail}")
