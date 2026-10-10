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


def _make_handler(slug: str):
    def handler(**arguments) -> str:
        if not composio_link.configured():
            return "error: Composio is not configured on this aanya (COMPOSIO_API_KEY is not set)."
        return _render(composio_link.execute(slug, arguments))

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

    s = Composio().sessions.create(user_id="aanya-schema-refresh")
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
