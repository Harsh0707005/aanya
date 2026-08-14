"""Comprehensive Trello board/card/list management via the Trello REST API."""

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
    {
        "list_boards",
        "get_board",
        "create_board",
        "update_board",
        "delete_board",
        "close_board",
        "get_board_cards",
        "get_card",
        "get_card_comments",
        "create_card",
        "update_card",
        "delete_card",
        "get_board_lists",
        "create_list",
        "search_boards",
        "search_cards",
    }
)

_VALID_FILTERS = frozenset({"open", "closed", "all"})

_BOARD_FIELDS = "id,name,desc,closed,url,shortUrl"
_CARD_FIELDS = "id,name,desc,closed,idList,url,due,labels"
_LIST_FIELDS = "id,name,closed,pos"


def _credentials() -> tuple[str, str] | str:
    key = os.environ.get("TRELLO_API_KEY", "").strip()
    token = os.environ.get("TRELLO_API_TOKEN", "").strip()
    if not key or not token:
        return (
            "error: Trello API credentials missing. "
            "Set TRELLO_API_KEY and TRELLO_API_TOKEN environment variables."
        )
    return key, token


def _auth_params(key: str, token: str) -> dict[str, str]:
    return {"key": key, "token": token}


def _api_request(
    method: str,
    path: str,
    params: dict[str, str],
    data: dict[str, Any] | None = None,
) -> Any:
    query = urllib.parse.urlencode(params)
    url = f"{_API_BASE}{path}?{query}"
    body: bytes | None = None
    headers: dict[str, str] = {}
    if data is not None:
        body = urllib.parse.urlencode(
            {k: v for k, v in data.items() if v is not None}
        ).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"

    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Trello API HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Trello API request failed: {exc.reason}") from exc

    if not raw.strip():
        return {"ok": True}
    return json.loads(raw)


def _api_get(path: str, params: dict[str, str]) -> Any:
    return _api_request("GET", path, params)


def _api_post(path: str, params: dict[str, str], data: dict[str, Any] | None = None) -> Any:
    return _api_request("POST", path, params, data or {})


def _api_put(path: str, params: dict[str, str], data: dict[str, Any] | None = None) -> Any:
    return _api_request("PUT", path, params, data or {})


def _api_delete(path: str, params: dict[str, str]) -> Any:
    return _api_request("DELETE", path, params)


def _board_summary(board: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": board.get("id"),
        "name": board.get("name"),
        "desc": board.get("desc", ""),
        "closed": board.get("closed", False),
        "url": board.get("url") or board.get("shortUrl"),
    }


def _list_member_boards(
    key: str, token: str, board_filter: str = "open"
) -> list[dict[str, Any]]:
    return _api_get(
        "/members/me/boards",
        {
            **_auth_params(key, token),
            "filter": board_filter,
            "fields": _BOARD_FIELDS,
        },
    )


def _resolve_board_id(
    key: str,
    token: str,
    board_id: str = "",
    board_name: str = "",
) -> str | dict[str, Any]:
    """Return board id string.

    Prefer board_id when both are provided. board_name uses case-insensitive
    substring match on the first matching open/closed board.
    """
    bid = (board_id or "").strip()
    if bid:
        return bid

    name = (board_name or "").strip()
    if not name:
        return ""

    boards = _list_member_boards(key, token, board_filter="all")
    needle = name.lower()
    for board in boards:
        if needle in str(board.get("name", "")).lower():
            return str(board["id"])
    raise RuntimeError(f"board not found: {board_name}")


def _normalize_filter(value: str | None, default: str = "open") -> str:
    filt = (value or default).strip().lower()
    if filt not in _VALID_FILTERS:
        return (
            "error: invalid filter. Must be one of: "
            + ", ".join(sorted(_VALID_FILTERS))
        )
    return filt


def _ok(payload: Any) -> str:
    return json.dumps(payload, indent=2)


def _trello_integration(
    action: str,
    board_id: str = "",
    board_name: str = "",
    name: str = "",
    description: str = "",
    list_id: str = "",
    card_id: str = "",
    filter: str = "open",
    query: str = "",
    closed: bool | None = None,
    due_date: str = "",
    due_complete: bool | None = None,
) -> str:
    try:
        if action not in _VALID_ACTIONS:
            return (
                "error: invalid action. Must be one of: "
                + ", ".join(sorted(_VALID_ACTIONS))
            )

        creds = _credentials()
        if isinstance(creds, str):
            return creds
        key, token = creds
        auth = _auth_params(key, token)

        # --- Board operations ---
        if action == "list_boards":
            filt = _normalize_filter(filter, default="open")
            if isinstance(filt, str) and filt.startswith("error:"):
                return filt
            boards = _list_member_boards(key, token, board_filter=filt)
            summaries = [_board_summary(b) for b in boards]
            return _ok(
                {
                    "boards": summaries,
                    "count": len(summaries),
                    "filter": filt,
                }
            )

        if action == "get_board":
            resolved = _resolve_board_id(key, token, board_id, board_name)
            if not resolved:
                return "error: board_id or board_name is required for get_board"
            board = _api_get(
                f"/boards/{resolved}",
                {**auth, "fields": _BOARD_FIELDS},
            )
            return _ok(_board_summary(board))

        if action == "create_board":
            if not (name or "").strip():
                return "error: name is required for create_board"
            data: dict[str, Any] = {"name": name.strip()}
            if (description or "").strip():
                data["desc"] = description.strip()
            board = _api_post("/boards", auth, data)
            return _ok(
                {
                    "created": True,
                    "board": _board_summary(board),
                }
            )

        if action == "update_board":
            resolved = _resolve_board_id(key, token, board_id, board_name)
            if not resolved:
                return "error: board_id or board_name is required for update_board"
            data = {}
            if (name or "").strip():
                data["name"] = name.strip()
            if description is not None and description != "":
                data["desc"] = description
            if closed is not None:
                data["closed"] = "true" if closed else "false"
            if not data:
                return (
                    "error: update_board requires at least one of: "
                    "name, description, closed"
                )
            board = _api_put(f"/boards/{resolved}", auth, data)
            return _ok(
                {
                    "updated": True,
                    "board": _board_summary(board),
                }
            )

        if action == "delete_board":
            resolved = _resolve_board_id(key, token, board_id, board_name)
            if not resolved:
                return "error: board_id or board_name is required for delete_board"
            result = _api_delete(f"/boards/{resolved}", auth)
            return _ok(
                {
                    "deleted": True,
                    "board_id": resolved,
                    "result": result,
                }
            )

        if action == "close_board":
            resolved = _resolve_board_id(key, token, board_id, board_name)
            if not resolved:
                return "error: board_id or board_name is required for close_board"
            board = _api_put(
                f"/boards/{resolved}",
                auth,
                {"closed": "true"},
            )
            return _ok(
                {
                    "closed": True,
                    "board": _board_summary(board),
                }
            )

        # --- Card operations ---
        if action == "get_board_cards":
            resolved = _resolve_board_id(key, token, board_id, board_name)
            if not resolved:
                return "error: board_id or board_name is required for get_board_cards"
            filt = _normalize_filter(filter, default="open")
            if isinstance(filt, str) and filt.startswith("error:"):
                return filt
            cards = _api_get(
                f"/boards/{resolved}/cards",
                {**auth, "filter": filt, "fields": _CARD_FIELDS},
            )
            return _ok(
                {
                    "board_id": resolved,
                    "cards": cards,
                    "count": len(cards),
                    "filter": filt,
                }
            )

        if action == "get_card_comments":
            cid = (card_id or "").strip()
            if not cid:
                return "error: card_id is required for get_card_comments"
            actions = _api_get(
                f"/cards/{cid}/actions",
                {**auth, "filter": "commentCard"},
            )
            comments = []
            for item in actions or []:
                if not isinstance(item, dict):
                    continue
                creator = item.get("memberCreator") or {}
                author = (
                    creator.get("username")
                    or creator.get("fullName")
                    or ""
                )
                data_block = item.get("data") or {}
                comments.append(
                    {
                        "author": author,
                        "date": item.get("date"),
                        "text": data_block.get("text", ""),
                    }
                )
            return _ok(
                {
                    "card_id": cid,
                    "comments": comments,
                    "count": len(comments),
                }
            )

        if action == "get_card":
            cid = (card_id or "").strip()
            if not cid:
                return "error: card_id is required for get_card"
            card = _api_get(
                f"/cards/{cid}",
                {
                    **auth,
                    "fields": "name,desc,url,due,closed,idList,labels,badges",
                    "members": "true",
                    "member_fields": "username,fullName",
                    "list": "true",
                    "list_fields": "name",
                },
            )
            attachments_raw = _api_get(f"/cards/{cid}/attachments", auth)
            checklists_raw = _api_get(f"/cards/{cid}/checklists", auth)

            labels = [
                {
                    "name": lbl.get("name", ""),
                    "color": lbl.get("color"),
                }
                for lbl in (card.get("labels") or [])
                if isinstance(lbl, dict)
            ]
            members = []
            for m in card.get("members") or []:
                if not isinstance(m, dict):
                    continue
                members.append(
                    m.get("username") or m.get("fullName") or m.get("id", "")
                )
            attachments = [
                {
                    "name": att.get("name", ""),
                    "url": att.get("url"),
                    "mimeType": att.get("mimeType"),
                    "date": att.get("date"),
                }
                for att in (attachments_raw or [])
                if isinstance(att, dict)
            ]
            checklists = []
            for cl in checklists_raw or []:
                if not isinstance(cl, dict):
                    continue
                items = [
                    {
                        "name": item.get("name", ""),
                        "state": item.get("state", "incomplete"),
                    }
                    for item in (cl.get("checkItems") or [])
                    if isinstance(item, dict)
                ]
                checklists.append(
                    {
                        "name": cl.get("name", ""),
                        "checkItems": items,
                    }
                )

            list_info = card.get("list") or {}
            list_name = (
                list_info.get("name") if isinstance(list_info, dict) else None
            )
            result_card: dict[str, Any] = {
                "id": card.get("id", cid),
                "name": card.get("name"),
                "desc": card.get("desc", ""),
                "url": card.get("url"),
                "due": card.get("due"),
                "closed": card.get("closed", False),
                "idList": card.get("idList"),
                "labels": labels,
                "members": members,
                "badges": card.get("badges") or {},
                "attachments": attachments,
                "checklists": checklists,
            }
            if list_name:
                result_card["listName"] = list_name
            return _ok(result_card)

        if action == "create_card":
            if not (list_id or "").strip():
                return "error: list_id is required for create_card"
            if not (name or "").strip():
                return "error: name is required for create_card"
            data = {"idList": list_id.strip(), "name": name.strip()}
            if (description or "").strip():
                data["desc"] = description.strip()
            if (due_date or "").strip():
                data["due"] = due_date.strip()
            card = _api_post("/cards", auth, data)
            return _ok({"created": True, "card": card})

        if action == "update_card":
            if not (card_id or "").strip():
                return "error: card_id is required for update_card"
            data = {}
            if (name or "").strip():
                data["name"] = name.strip()
            if description is not None and description != "":
                data["desc"] = description
            if closed is not None:
                data["closed"] = "true" if closed else "false"
            if (list_id or "").strip():
                data["idList"] = list_id.strip()
            if due_complete is not None:
                data["dueComplete"] = "true" if due_complete else "false"
            if not data:
                return (
                    "error: update_card requires at least one of: "
                    "name, description, closed, list_id (move), or due_complete"
                )
            card = _api_put(f"/cards/{card_id.strip()}", auth, data)
            return _ok({"updated": True, "card": card})

        if action == "delete_card":
            if not (card_id or "").strip():
                return "error: card_id is required for delete_card"
            result = _api_delete(f"/cards/{card_id.strip()}", auth)
            return _ok(
                {
                    "deleted": True,
                    "card_id": card_id.strip(),
                    "result": result,
                }
            )

        # --- List operations ---
        if action == "get_board_lists":
            resolved = _resolve_board_id(key, token, board_id, board_name)
            if not resolved:
                return "error: board_id or board_name is required for get_board_lists"
            lists = _api_get(
                f"/boards/{resolved}/lists",
                {**auth, "fields": _LIST_FIELDS},
            )
            return _ok(
                {
                    "board_id": resolved,
                    "lists": lists,
                    "count": len(lists),
                }
            )

        if action == "create_list":
            resolved = _resolve_board_id(key, token, board_id, board_name)
            if not resolved:
                return "error: board_id or board_name is required for create_list"
            if not (name or "").strip():
                return "error: name is required for create_list"
            lst = _api_post(
                "/lists",
                auth,
                {"idBoard": resolved, "name": name.strip()},
            )
            return _ok({"created": True, "list": lst})

        # --- Search ---
        if action == "search_boards":
            if not (query or "").strip() and not (board_name or "").strip():
                return "error: query (or board_name) is required for search_boards"
            needle = (query or board_name).strip().lower()
            boards = _list_member_boards(key, token, board_filter="all")
            matches = [
                _board_summary(b)
                for b in boards
                if needle in str(b.get("name", "")).lower()
            ]
            return _ok(
                {
                    "query": query or board_name,
                    "boards": matches,
                    "count": len(matches),
                }
            )

        if action == "search_cards":
            if not (query or "").strip():
                return "error: query is required for search_cards"
            result = _api_get(
                "/search",
                {
                    **auth,
                    "query": query.strip(),
                    "modelTypes": "cards",
                    "card_fields": _CARD_FIELDS,
                },
            )
            cards = result.get("cards", result) if isinstance(result, dict) else result
            return _ok(
                {
                    "query": query.strip(),
                    "cards": cards,
                    "count": len(cards) if isinstance(cards, list) else 0,
                }
            )

        return f"error: unhandled action: {action}"
    except Exception as exc:
        return f"error: {exc}"


register(
    Tool(
        name="trello_integration",
        description=(
            "Comprehensive Trello integration for managing boards and cards. "
            "ALWAYS call action='list_boards' first when the user asks which "
            "boards exist or are available — never answer from memory. "
            "List all boards, get board details, create/update/delete boards, "
            "manage cards and lists (including full card detail with comments, "
            "checklists, and attachments), and search across boards. Requires "
            "TRELLO_API_KEY and TRELLO_API_TOKEN environment variables."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": (
                        "One of: list_boards, get_board, create_board, "
                        "update_board, delete_board, close_board, "
                        "get_board_cards, get_card, get_card_comments, "
                        "create_card, update_card, delete_card, "
                        "get_board_lists, create_list, search_boards, search_cards."
                    ),
                },
                "board_id": {
                    "type": "string",
                    "description": (
                        "Trello board id. Takes precedence over board_name when both "
                        "are provided."
                    ),
                },
                "board_name": {
                    "type": "string",
                    "description": (
                        "Board name (case-insensitive substring match). Used when "
                        "board_id is omitted for board-scoped actions."
                    ),
                },
                "name": {
                    "type": "string",
                    "description": "Name for create/update board, card, or list.",
                },
                "description": {
                    "type": "string",
                    "description": "Optional description for boards or cards.",
                },
                "list_id": {
                    "type": "string",
                    "description": (
                        "Trello list id. For create_card it is required; "
                        "for update_card it moves the card into that list."
                    ),
                },
                "card_id": {
                    "type": "string",
                    "description": (
                        "Trello card id (required for get_card, "
                        "get_card_comments, update_card, delete_card)."
                    ),
                },
                "filter": {
                    "type": "string",
                    "description": (
                        "Filter for list_boards / get_board_cards: "
                        "'open' (default), 'closed', or 'all'."
                    ),
                },
                "query": {
                    "type": "string",
                    "description": "Search string for search_boards / search_cards.",
                },
                "closed": {
                    "type": "boolean",
                    "description": (
                        "Set closed/archived state when updating a board or card."
                    ),
                },
                "due_date": {
                    "type": "string",
                    "description": "ISO due date for create_card.",
                },
                "due_complete": {
                    "type": "boolean",
                    "description": (
                        "For update_card: mark the card's due date complete "
                        "(true) or not (false), i.e. the Trello 'done' "
                        "green-tick state."
                    ),
                },
            },
            "required": ["action"],
        },
        handler=_trello_integration,
    )
)
