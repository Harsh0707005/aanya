"""Hermetic tests for trello_integration (HTTP mocked; no live network)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from orchestrator.tools.trello_integration import _trello_integration


_FAKE_BOARDS = [
    {
        "id": "board-old",
        "name": "Old Project",
        "desc": "legacy",
        "closed": False,
        "url": "https://trello.com/b/board-old",
        "shortUrl": "https://trello.com/b/board-old",
    },
    {
        "id": "board-work",
        "name": "Work",
        "desc": "",
        "closed": False,
        "url": "https://trello.com/b/board-work",
        "shortUrl": "https://trello.com/b/board-work",
    },
    {
        "id": "board-inbox",
        "name": "Inbox",
        "desc": "incoming",
        "closed": False,
        "url": "https://trello.com/b/board-inbox",
        "shortUrl": "https://trello.com/b/board-inbox",
    },
]

_FAKE_INBOX_CARDS = [
    {
        "id": "card1",
        "name": "Triage email",
        "desc": "",
        "closed": False,
        "idList": "list1",
        "url": "https://trello.com/c/card1",
        "due": None,
        "labels": [],
    },
    {
        "id": "card2",
        "name": "Buy groceries",
        "desc": "",
        "closed": False,
        "idList": "list1",
        "url": "https://trello.com/c/card2",
        "due": None,
        "labels": [],
    },
]

_FAKE_LISTS = [
    {"id": "list1", "name": "To Do", "closed": False, "pos": 1},
    {"id": "list2", "name": "Done", "closed": False, "pos": 2},
]


def _mock_urlopen_factory(responses: dict[str, object], methods: dict[str, str] | None = None):
    """Return a urlopen stand-in keyed by path substring (and optional HTTP method)."""

    methods = methods or {}

    def _urlopen(req, timeout=30):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        method = getattr(req, "get_method", lambda: "GET")()
        for needle, payload in responses.items():
            if needle not in url:
                continue
            expected_method = methods.get(needle)
            if expected_method and expected_method != method:
                continue
            body = json.dumps(payload).encode("utf-8")
            resp = MagicMock()
            resp.read.return_value = body
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp
        raise AssertionError(f"unexpected {method} URL in test: {url}")

    return _urlopen


@pytest.fixture
def trello_env(monkeypatch):
    monkeypatch.setenv("TRELLO_API_KEY", "test-key")
    monkeypatch.setenv("TRELLO_API_TOKEN", "test-token")


def test_missing_credentials(monkeypatch):
    monkeypatch.delenv("TRELLO_API_KEY", raising=False)
    monkeypatch.delenv("TRELLO_API_TOKEN", raising=False)
    result = _trello_integration(action="list_boards")
    assert result.startswith("error:")
    assert "TRELLO_API_KEY" in result and "TRELLO_API_TOKEN" in result


def test_invalid_action(trello_env):
    result = _trello_integration(action="explode_board")
    assert result.startswith("error:")
    assert "invalid action" in result


def test_list_all_boards(trello_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_factory({"/members/me/boards": _FAKE_BOARDS}),
    ):
        result = _trello_integration(action="list_boards")
    assert not result.startswith("error:")
    data = json.loads(result)
    assert data["count"] == 3
    names = {b["name"] for b in data["boards"]}
    assert names == {"Old Project", "Work", "Inbox"}


def test_delete_board_by_name_old_project(trello_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_factory(
            {
                "/members/me/boards": _FAKE_BOARDS,
                "/boards/board-old": {"_value": None},
            },
            methods={
                "/members/me/boards": "GET",
                "/boards/board-old": "DELETE",
            },
        ),
    ):
        result = _trello_integration(action="delete_board", board_name="Old Project")
    assert not result.startswith("error:")
    data = json.loads(result)
    assert data["deleted"] is True
    assert data["board_id"] == "board-old"


def test_update_board_work_description(trello_env):
    updated = {
        "id": "board-work",
        "name": "Work",
        "desc": "Current tasks",
        "closed": False,
        "url": "https://trello.com/b/board-work",
        "shortUrl": "https://trello.com/b/board-work",
    }

    def _urlopen(req, timeout=30):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        method = getattr(req, "get_method", lambda: "GET")()
        if "/members/me/boards" in url and method == "GET":
            payload = _FAKE_BOARDS
        elif "/boards/board-work" in url and method == "PUT":
            payload = updated
        else:
            raise AssertionError(f"unexpected {method} URL: {url}")
        resp = MagicMock()
        resp.read.return_value = json.dumps(payload).encode("utf-8")
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    with patch("urllib.request.urlopen", side_effect=_urlopen):
        result = _trello_integration(
            action="update_board",
            board_name="Work",
            description="Current tasks",
        )
    assert not result.startswith("error:")
    data = json.loads(result)
    assert data["updated"] is True
    assert data["board"]["name"] == "Work"
    assert data["board"]["desc"] == "Current tasks"


def test_get_all_cards_in_inbox(trello_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_factory(
            {
                "/members/me/boards": _FAKE_BOARDS,
                "/boards/board-inbox/cards": _FAKE_INBOX_CARDS,
            }
        ),
    ):
        result = _trello_integration(action="get_board_cards", board_name="Inbox")
    assert not result.startswith("error:")
    data = json.loads(result)
    assert data["board_id"] == "board-inbox"
    assert data["count"] == 2
    assert {c["name"] for c in data["cards"]} == {"Triage email", "Buy groceries"}


def test_create_board_q1_planning(trello_env):
    created = {
        "id": "board-q1",
        "name": "Q1 Planning",
        "desc": "",
        "closed": False,
        "url": "https://trello.com/b/board-q1",
        "shortUrl": "https://trello.com/b/board-q1",
    }
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_factory(
            {"/boards": created},
            methods={"/boards": "POST"},
        ),
    ):
        result = _trello_integration(action="create_board", name="Q1 Planning")
    assert not result.startswith("error:")
    data = json.loads(result)
    assert data["created"] is True
    assert data["board"]["name"] == "Q1 Planning"
    assert data["board"]["id"] == "board-q1"


def test_create_board_requires_name(trello_env):
    result = _trello_integration(action="create_board")
    assert result.startswith("error:")
    assert "name is required" in result


def test_board_id_takes_precedence_over_board_name(trello_env):
    board = {
        "id": "board-work",
        "name": "Work",
        "desc": "",
        "closed": False,
        "url": "https://trello.com/b/board-work",
    }
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_factory({"/boards/board-work": board}),
    ):
        result = _trello_integration(
            action="get_board",
            board_id="board-work",
            board_name="Inbox",
        )
    data = json.loads(result)
    assert data["id"] == "board-work"
    assert data["name"] == "Work"


def test_board_not_found(trello_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_factory({"/members/me/boards": _FAKE_BOARDS}),
    ):
        result = _trello_integration(action="get_board", board_name="Nonexistent")
    assert result.startswith("error:")
    assert "board not found" in result


def test_get_board_lists(trello_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_factory(
            {
                "/members/me/boards": _FAKE_BOARDS,
                "/boards/board-inbox/lists": _FAKE_LISTS,
            }
        ),
    ):
        result = _trello_integration(action="get_board_lists", board_name="Inbox")
    data = json.loads(result)
    assert data["count"] == 2
    assert data["lists"][0]["name"] == "To Do"


def test_missing_board_name(trello_env):
    result = _trello_integration(action="get_board", board_name="")
    assert result.startswith("error:")
    assert "board_id or board_name" in result


def test_search_boards(trello_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_factory({"/members/me/boards": _FAKE_BOARDS}),
    ):
        result = _trello_integration(action="search_boards", query="work")
    data = json.loads(result)
    assert data["count"] == 1
    assert data["boards"][0]["name"] == "Work"


def test_close_board(trello_env):
    closed = {
        "id": "board-work",
        "name": "Work",
        "desc": "",
        "closed": True,
        "url": "https://trello.com/b/board-work",
    }

    def _urlopen(req, timeout=30):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        method = getattr(req, "get_method", lambda: "GET")()
        if "/members/me/boards" in url and method == "GET":
            payload = _FAKE_BOARDS
        elif "/boards/board-work" in url and method == "PUT":
            payload = closed
        else:
            raise AssertionError(f"unexpected {method} URL: {url}")
        resp = MagicMock()
        resp.read.return_value = json.dumps(payload).encode("utf-8")
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    with patch("urllib.request.urlopen", side_effect=_urlopen):
        result = _trello_integration(action="close_board", board_name="Work")
    data = json.loads(result)
    assert data["closed"] is True
    assert data["board"]["closed"] is True


def test_get_card_comments(trello_env):
    actions = [
        {
            "type": "commentCard",
            "date": "2026-08-01T12:00:00.000Z",
            "data": {"text": "Looks good"},
            "memberCreator": {"username": "alice", "fullName": "Alice A"},
        },
        {
            "type": "commentCard",
            "date": "2026-08-02T09:30:00.000Z",
            "data": {"text": "Ship it"},
            "memberCreator": {"fullName": "Bob B"},
        },
    ]
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_factory(
            {"/cards/card1/actions": actions},
            methods={"/cards/card1/actions": "GET"},
        ),
    ):
        result = _trello_integration(action="get_card_comments", card_id="card1")
    assert not result.startswith("error:")
    data = json.loads(result)
    assert data["card_id"] == "card1"
    assert data["count"] == 2
    assert data["comments"][0] == {
        "author": "alice",
        "date": "2026-08-01T12:00:00.000Z",
        "text": "Looks good",
    }
    assert data["comments"][1]["author"] == "Bob B"
    assert data["comments"][1]["text"] == "Ship it"


def test_get_card_comments_empty(trello_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_factory(
            {"/cards/card1/actions": []},
            methods={"/cards/card1/actions": "GET"},
        ),
    ):
        result = _trello_integration(action="get_card_comments", card_id="card1")
    data = json.loads(result)
    assert data["comments"] == []
    assert data["count"] == 0


def test_get_card_comments_requires_card_id(trello_env):
    result = _trello_integration(action="get_card_comments")
    assert result.startswith("error:")
    assert "card_id is required" in result


def test_get_card(trello_env):
    card = {
        "id": "card1",
        "name": "Triage email",
        "desc": "Sort inbox",
        "url": "https://trello.com/c/card1",
        "due": "2026-08-15T00:00:00.000Z",
        "closed": False,
        "idList": "list1",
        "labels": [{"name": "urgent", "color": "red"}],
        "members": [{"username": "alice", "fullName": "Alice A"}],
        "badges": {"dueComplete": False, "attachments": 1},
        "list": {"name": "To Do"},
    }
    attachments = [
        {
            "name": "notes.pdf",
            "url": "https://trello.com/1/cards/card1/attachments/att1/download/notes.pdf",
            "mimeType": "application/pdf",
            "date": "2026-08-01T10:00:00.000Z",
        }
    ]
    checklists = [
        {
            "name": "Steps",
            "checkItems": [
                {"name": "Open inbox", "state": "complete"},
                {"name": "Archive spam", "state": "incomplete"},
            ],
        }
    ]

    def _urlopen(req, timeout=30):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        method = getattr(req, "get_method", lambda: "GET")()
        if method != "GET":
            raise AssertionError(f"unexpected {method} URL: {url}")
        if "/cards/card1/attachments" in url:
            payload = attachments
        elif "/cards/card1/checklists" in url:
            payload = checklists
        elif "/cards/card1" in url:
            payload = card
        else:
            raise AssertionError(f"unexpected {method} URL: {url}")
        resp = MagicMock()
        resp.read.return_value = json.dumps(payload).encode("utf-8")
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    with patch("urllib.request.urlopen", side_effect=_urlopen):
        result = _trello_integration(action="get_card", card_id="card1")
    assert not result.startswith("error:")
    data = json.loads(result)
    assert data["name"] == "Triage email"
    assert data["desc"] == "Sort inbox"
    assert data["idList"] == "list1"
    assert data["listName"] == "To Do"
    assert data["labels"] == [{"name": "urgent", "color": "red"}]
    assert data["members"] == ["alice"]
    assert data["badges"]["attachments"] == 1
    assert data["attachments"][0]["name"] == "notes.pdf"
    assert data["attachments"][0]["mimeType"] == "application/pdf"
    assert data["checklists"][0]["name"] == "Steps"
    assert data["checklists"][0]["checkItems"][0]["state"] == "complete"
    assert data["checklists"][0]["checkItems"][1]["state"] == "incomplete"


def test_get_card_requires_card_id(trello_env):
    result = _trello_integration(action="get_card")
    assert result.startswith("error:")
    assert "card_id is required" in result


def test_actions_registered_in_schema():
    from orchestrator.tools.registry import get_schemas

    schemas = get_schemas(["trello_integration"])
    assert len(schemas) == 1
    action_desc = schemas[0]["parameters"]["properties"]["action"]["description"]
    assert "get_card" in action_desc
    assert "get_card_comments" in action_desc
