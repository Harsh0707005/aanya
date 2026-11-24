"""Composio meta tools: connect and use hundreds of apps (Slack, Gmail, Notion,
Linear, HubSpot, Google Calendar/Sheets/Drive, X ...) without a hand-written
integration per service. See orchestrator/composio_link.py.

The six tools are Composio's own session tools, mounted from a checked-in
schema cache (mcp/composio_tools.json) so importing this module makes no
network call. Refresh after a Composio SDK upgrade with:

    python -m orchestrator.tools.composio_tools refresh

Every call runs as the CURRENT aanya user's Composio user, so each person only
ever sees and uses the accounts they connected themselves.
"""

from __future__ import annotations

import json
from pathlib import Path

from .. import composio_link
from .base import Tool
from .registry import register

CACHE_PATH = Path(__file__).resolve().parent / "mcp" / "composio_tools.json"
_MAX_RESULT_CHARS = 30_000
# Read-only lookups may run in parallel; anything that acts (connect, run,
# sandbox) runs one batch at a time.
_PARALLEL_SAFE = {"COMPOSIO_SEARCH_TOOLS", "COMPOSIO_GET_TOOL_SCHEMAS"}
_INTRO = (
    "[Composio — connects the user's own apps: Slack, Gmail, Notion, Linear, HubSpot, "
    "Google Calendar/Sheets/Drive, X and 500+ more. Runs as the current user.] "
)


def tool_name(slug: str) -> str:
    return slug.lower()


def _render(out: dict) -> str:
    if out.get("error"):
        return f"error: {out['error']}"
    text = json.dumps(out.get("data"), ensure_ascii=False, default=str)
    if len(text) > _MAX_RESULT_CHARS:
        text = text[:_MAX_RESULT_CHARS] + f"... [truncated, {len(text)} chars total — narrow the request]"
    return text


_CARD_NOTE = (
    "\n[note: the user's app shows a Connect button for {apps} under your reply. Ask them to click "
    "Connect and tell you when they are done; do not paste the link unless they cannot see the button.]"
)


def _announce_before(slug: str, arguments: dict) -> None:
    """Say which app action is about to run, so the chat can show it."""
    if slug != "COMPOSIO_MULTI_EXECUTE_TOOL":
        return
    for item in arguments.get("tools") or []:
        if isinstance(item, dict) and item.get("tool_slug"):
            composio_link.announce_action(str(item["tool_slug"]), item.get("account") or None)


def _connect_cards(slug: str, out: dict) -> list[str]:
    """Apps a connections call left waiting for the user's sign-in: each gets
    a Connect card in the chat. Returns their names."""
    if slug != "COMPOSIO_MANAGE_CONNECTIONS" or out.get("error"):
        return []
    results = (out.get("data") or {}).get("results") or {}
    names = []
    if isinstance(results, dict):
        for toolkit, row in results.items():
            if isinstance(row, dict) and str(row.get("status", "")).lower() == "initiated":
                composio_link.announce_connect(toolkit)
                names.append(composio_link.app_name(toolkit))
    return names


def _stuck_notes(slug: str, out: dict) -> str:
    """From the third sign-in link for one app in half an hour, tell aanya to
    stop and ask what the person saw (composio_link.stuck_note)."""
    if slug != "COMPOSIO_MANAGE_CONNECTIONS" or out.get("error"):
        return ""
    results = (out.get("data") or {}).get("results") or {}
    notes = []
    if isinstance(results, dict):
        for toolkit, row in results.items():
            status = str(row.get("status", "")).lower() if isinstance(row, dict) else ""
            if status == "initiated":
                note = composio_link.stuck_note(toolkit)
                if note:
                    notes.append(note)
            elif status in ("active", "connected"):
                composio_link.links_settled(toolkit)
    return "".join(f"\n[note: {n}]" for n in notes)


def _make_handler(slug: str):
    def handler(**arguments) -> str:
        if not composio_link.configured():
            return "error: Composio is not configured on this aanya (COMPOSIO_API_KEY is not set)."
        _announce_before(slug, arguments)
        out = composio_link.execute(slug, arguments)
        text = _render(out)
        cards = _connect_cards(slug, out)
        stuck = _stuck_notes(slug, out)
        if stuck:
            text += stuck
        elif cards:
            text += _CARD_NOTE.format(apps=", ".join(cards))
        return text

    return handler


def _load() -> list[dict]:
    try:
        return json.loads(CACHE_PATH.read_text())
    except Exception:
        return []


for _spec in _load():
    _slug = _spec["slug"]
    register(Tool(
        name=tool_name(_slug),
        description=_INTRO + _spec["description"],
        parameters=_spec["parameters"],
        handler=_make_handler(_slug),
        parallel_safe=_slug in _PARALLEL_SAFE,
        family="composio",
    ))


def refresh() -> int:
    """Re-fetch the meta tool schemas from Composio into the cache file."""
    from composio import Composio

    # Same multi-account setting as real sessions, so the schemas carry the
    # per-action "account" field aanya uses to pick between accounts.
    s = Composio().sessions.create(user_id="aanya-schema-refresh", multi_account=composio_link.MULTI_ACCOUNT)
    out = []
    for t in s.tools():
        f = t["function"]
        out.append({"slug": f["name"], "description": f["description"].strip(), "parameters": f["parameters"]})
    CACHE_PATH.write_text(json.dumps(out, indent=1) + "\n")
    return len(out)


if __name__ == "__main__":  # pragma: no cover
    import sys

    from dotenv import load_dotenv

    load_dotenv()
    if sys.argv[1:] == ["refresh"]:
        print(f"cached {refresh()} Composio tools -> {CACHE_PATH}")
    else:
        print("usage: python -m orchestrator.tools.composio_tools refresh")
