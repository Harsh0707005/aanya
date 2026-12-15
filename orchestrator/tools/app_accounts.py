"""app_accounts: the person's connected app accounts, by the names they chose.

Composio's own connect tool cannot name an account, so "connect my work
Gmail" goes through here: the same code the desktop Connectors tab uses
(orchestrator/composio_link.py), returning a sign-in link for an account
called "work". Also lists, renames and disconnects accounts.
"""

from __future__ import annotations

import json

from .. import composio_link
from .base import Tool
from .registry import register

_ACTIONS = ("list", "connect", "rename", "disconnect")


def _find(app: str, account: str) -> dict | None:
    """One of the caller's accounts of ``app`` by name (case-insensitive) or id."""
    want = (account or "").strip().lower()
    for row in composio_link._accounts().get(app, []):
        if row["id"] == account or row["name"].lower() == want:
            return row
    return None


def _app_accounts(action: str, app: str | None = None, name: str | None = None,
                  account: str | None = None) -> str:
    if not composio_link.configured():
        return "error: app connections are not set up on this aanya (COMPOSIO_API_KEY is not set)."
    action = (action or "").strip().lower()
    if action not in _ACTIONS:
        return f"error: action must be one of {', '.join(_ACTIONS)}."
    slug = (app or "").strip().lower()
    try:
        if action == "list":
            accounts = composio_link._accounts()
            if slug:
                accounts = {slug: accounts.get(slug, [])}
            rows = {k: [{"name": r["name"], "status": r["status"]} for r in v] for k, v in accounts.items() if v}
            for k, v in rows.items():
                if any(str(r["status"]).lower() in ("active", "connected") for r in v):
                    composio_link.links_settled(k)
            if slug and not rows:
                return json.dumps({"note": f"{slug} is not connected. Call this again with action='connect', app='{slug}' to put a "
                                           "Connect button under your reply, then say in one line that it is there."})
            return json.dumps(rows or {"note": "No apps connected yet."})
        if not slug:
            return "error: app is required (the app's id from composio_search_tools, e.g. gmail)."
        if action == "connect":
            row = _find(slug, account) if account else None
            out = composio_link.connect(slug, name=None if row else name, account_id=row["id"] if row else None)
            composio_link.announce_connect(slug, out["name"])
            stuck = composio_link.stuck_note(slug)
            return json.dumps({"app": slug, "name": out["name"], "link": out["redirect_url"],
                               "next": stuck or
                                       "The user's app shows a Connect button for this account under your "
                                       "reply: ask them to click it and tell you when they are done (only give "
                                       "the link if they cannot see the button). Then check with action='list'."})
        row = _find(slug, account or "")
        if row is None:
            return f"error: no {slug} account called '{account}'. Use action='list' to see the names."
        if action == "rename":
            out = composio_link.rename(slug, row["id"], name)
            return json.dumps({"app": slug, "renamed": row["name"], "to": out["name"]})
        out = composio_link.disconnect(slug, row["id"])
        return json.dumps({"app": slug, "disconnected": row["name"], "removed": out["removed"]})
    except composio_link.AppsError as exc:
        return f"error: {exc.message}"


register(Tool(
    name="app_accounts",
    description=(
        "The user's connected app accounts (Gmail, Slack, Notion, GitHub ... through Composio), by the names "
        "they chose. A person can connect several accounts of one app, e.g. a 'Work' and a 'Personal' Gmail. "
        "action='list' shows them; 'connect' gives a sign-in link for one more account under the name the user "
        "asked for (or, with account=, reconnects an expired one); 'rename' and 'disconnect' act on one account "
        "named by account=. When an app has several accounts, pass that account's name as `account` on every "
        "action in composio_multi_execute_tool."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(_ACTIONS)},
            "app": {"type": "string", "description": "The app's id, e.g. gmail, slack, googlecalendar. Not needed for list."},
            "name": {"type": "string", "description": "connect: the name for the new account ('Work'). rename: the new name."},
            "account": {"type": "string", "description": "rename / disconnect / reconnect: the account's current name."},
        },
        "required": ["action"],
    },
    handler=_app_accounts,
    parallel_safe=False,
    family="composio",
))
