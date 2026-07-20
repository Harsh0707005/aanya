"""Fetch board/list/card data from the Trello REST API."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .base import Tool
from .registry import register

_API_BASE = "https://api.trello.com/1"
_VALID_ACTIONS = frozenset(
    {"get_board", "get_board_cards", "get_board_lists", "search_board"}
)
_VALID_QUERY_TYPES = frozenset({"open", "closed", "all"})


def _credentials() -> tuple[str, str] | str:
    key = os.environ.get("TRELLO_API_KEY", "").strip()
    token = os.environ.get("TRELLO_API_TOKEN", "").strip()
    if not key or not token:
        return (
            "error: Trello API credentials missing. "
            "Set TRELLO_API_KEY and TRELLO_API_TOKEN environment variables."
        )
    return key, token


def _api_get(path: str, params: dict[str, str]) -> Any:
    query = urllib.parse.urlencode(params)
    url = f"{_API_BASE}{path}?{query}"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Trello API HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Trello API request failed: {exc.reason}") from exc
    return json.loads(body)


def _auth_params(key: str, token: str) -> dict[str, str]:
    return {"key": key, "token": token}


def _find_board_by_name(
    key: str, token: str, board_name: str
) -> dict[str, Any] | None:
    boards = _api_get(
        "/members/me/boards",
        {
            **_auth_params(key, token),
            "fields": "id,name,desc,closed,url,shortUrl",
        },
    )
    needle = board_name.strip().lower()
    for board in boards:
        if str(board.get("name", "")).strip().lower() == needle:
            return board
    return None


def _board_summary(board: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": board.get("id"),
        "name": board.get("name"),
        "desc": board.get("desc", ""),
        "closed": board.get("closed", False),
        "url": board.get("url") or board.get("shortUrl"),
    }


def _trello_integration(
    action: str,
    board_name: str = "",
    query_type: str = "open",
) -> str:
    try:
        if action not in _VALID_ACTIONS:
            return (
                "error: invalid action. Must be one of: "
                + ", ".join(sorted(_VALID_ACTIONS))
            )

        qt = (query_type or "open").strip().lower()
        if qt not in _VALID_QUERY_TYPES:
            return (
                "error: invalid query_type. Must be one of: "
                + ", ".join(sorted(_VALID_QUERY_TYPES))
            )

        creds = _credentials()
        if isinstance(creds, str):
            return creds
        key, token = creds

        needs_board = action in {
            "get_board",
            "get_board_cards",
            "get_board_lists",
            "search_board",
        }
        if needs_board and not (board_name or "").strip():
            return "error: board_name is required for this action"

        board = _find_board_by_name(key, token, board_name)
        if board is None:
            return f"error: board not found: {board_name}"

        if action in {"get_board", "search_board"}:
            return json.dumps(_board_summary(board), indent=2)

        board_id = board["id"]

        if action == "get_board_lists":
            lists = _api_get(
                f"/boards/{board_id}/lists",
                {
                    **_auth_params(key, token),
                    "filter": qt,
                    "fields": "id,name,closed,pos",
                },
            )
            payload = {
                "board": _board_summary(board),
                "lists": lists,
                "count": len(lists),
            }
            return json.dumps(payload, indent=2)

        # get_board_cards
        cards = _api_get(
            f"/boards/{board_id}/cards",
            {
                **_auth_params(key, token),
                "filter": qt,
                "fields": "id,name,desc,closed,idList,url,due,labels",
            },
        )
        payload = {
            "board": _board_summary(board),
            "cards": cards,
            "total_cards": len(cards),
            "total_tasks": len(cards),
            "query_type": qt,
        }
        return json.dumps(payload, indent=2)
    except Exception as exc:
        return f"error: {exc}"


register(
    Tool(
        name="trello_integration",
        description=(
            "Fetch data from Trello boards using the Trello API. Use this to get "
            "board information, list cards, count tasks, or retrieve other board "
            "details. Requires Trello API key and token stored in environment "
            "variables (TRELLO_API_KEY and TRELLO_API_TOKEN)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": (
                        "One of: 'get_board', 'get_board_cards', "
                        "'get_board_lists', 'search_board'."
                    ),
                },
                "board_name": {
                    "type": "string",
                    "description": "Name of the Trello board to interact with.",
                },
                "query_type": {
                    "type": "string",
                    "description": (
                        "Filter for cards/lists: 'open', 'closed', or 'all'. "
                        "Defaults to 'open'."
                    ),
                },
            },
            "required": ["action"],
        },
        handler=_trello_integration,
    )
)
