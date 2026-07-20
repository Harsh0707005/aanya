"""Hermetic tests for trello_integration (HTTP mocked; no live network)."""

from __future__ import annotations

import json
from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest

from orchestrator.tools.trello_integration import _trello_integration


_FAKE_BOARDS = [
    {
        "id": "board1",
        "name": "Personal Tasks",
        "desc": "My stuff",
        "closed": False,
        "url": "https://trello.com/b/board1",
        "shortUrl": "https://trello.com/b/board1",
    },
    {
        "id": "board2",
        "name": "Work",
        "desc": "",
        "closed": False,
        "url": "https://trello.com/b/board2",
        "shortUrl": "https://trello.com/b/board2",
    },
]

_FAKE_LISTS = [
    {"id": "list1", "name": "To Do", "closed": False, "pos": 1},
    {"id": "list2", "name": "Done", "closed": False, "pos": 2},
]

_FAKE_CARDS = [
    {
        "id": "card1",
        "name": "Buy milk",
        "desc": "",
        "closed": False,
        "idList": "list1",
        "url": "https://trello.com/c/card1",
        "due": None,
        "labels": [],
    },
    {
        "id": "card2",
        "name": "Write report",
        "desc": "Q3",
        "closed": False,
        "idList": "list1",
        "url": "https://trello.com/c/card2",
        "due": None,
        "labels": [],
    },
]


def _mock_urlopen_factory(responses: dict[str, object]):
    """Return a urlopen stand-in keyed by path substring in the request URL."""

    def _urlopen(req, timeout=30):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        for needle, payload in responses.items():
            if needle in url:
                body = json.dumps(payload).encode("utf-8")
                resp = MagicMock()
                resp.read.return_value = body
                resp.__enter__.return_value = resp
                resp.__exit__.return_value = False
                return resp
        raise AssertionError(f"unexpected URL in test: {url}")

    return _urlopen


@pytest.fixture
def trello_env(monkeypatch):
    monkeypatch.setenv("TRELLO_API_KEY", "test-key")
    monkeypatch.setenv("TRELLO_API_TOKEN", "test-token")


def test_missing_credentials(monkeypatch):
    monkeypatch.delenv("TRELLO_API_KEY", raising=False)
    monkeypatch.delenv("TRELLO_API_TOKEN", raising=False)
    result = _trello_integration(action="get_board", board_name="Personal Tasks")
    assert result.startswith("error:")
    assert "TRELLO_API_KEY" in result and "TRELLO_API_TOKEN" in result


def test_invalid_action(trello_env):
    result = _trello_integration(action="delete_board", board_name="Work")
    assert result.startswith("error:")
    assert "invalid action" in result


def test_board_not_found(trello_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_factory({"/members/me/boards": _FAKE_BOARDS}),
    ):
        result = _trello_integration(action="get_board", board_name="Nonexistent")
    assert result.startswith("error:")
    assert "board not found" in result


def test_get_board(trello_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_factory({"/members/me/boards": _FAKE_BOARDS}),
    ):
        result = _trello_integration(action="get_board", board_name="Personal Tasks")
    assert not result.startswith("error:")
    data = json.loads(result)
    assert data["id"] == "board1"
    assert data["name"] == "Personal Tasks"


def test_search_board(trello_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_factory({"/members/me/boards": _FAKE_BOARDS}),
    ):
        result = _trello_integration(action="search_board", board_name="work")
    data = json.loads(result)
    assert data["id"] == "board2"
    assert data["name"] == "Work"


def test_get_board_lists(trello_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_factory(
            {
                "/members/me/boards": _FAKE_BOARDS,
                "/boards/board1/lists": _FAKE_LISTS,
            }
        ),
    ):
        result = _trello_integration(
            action="get_board_lists", board_name="Personal Tasks"
        )
    data = json.loads(result)
    assert data["count"] == 2
    assert data["lists"][0]["name"] == "To Do"


def test_get_board_cards_with_count(trello_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_factory(
            {
                "/members/me/boards": _FAKE_BOARDS,
                "/boards/board1/cards": _FAKE_CARDS,
            }
        ),
    ):
        result = _trello_integration(
            action="get_board_cards",
            board_name="Personal Tasks",
            query_type="open",
        )
    data = json.loads(result)
    assert data["total_cards"] == 2
    assert data["total_tasks"] == 2
    assert data["query_type"] == "open"
    assert len(data["cards"]) == 2


def test_empty_cards(trello_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen_factory(
            {
                "/members/me/boards": _FAKE_BOARDS,
                "/boards/board2/cards": [],
            }
        ),
    ):
        result = _trello_integration(action="get_board_cards", board_name="Work")
    data = json.loads(result)
    assert data["cards"] == []
    assert data["total_tasks"] == 0


def test_missing_board_name(trello_env):
    result = _trello_integration(action="get_board", board_name="")
    assert result.startswith("error:")
    assert "board_name" in result
