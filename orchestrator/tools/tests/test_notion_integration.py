"""Hermetic tests for notion_integration (HTTP mocked; no live Notion calls)."""

from __future__ import annotations

import io
import json
import os
from unittest.mock import MagicMock, patch

import pytest

from orchestrator.tools.notion_integration import (
    _VALID_ACTIONS,
    _clear_token_cache,
    _notion_integration,
    _persist_tokens,
)
from orchestrator.tools.registry import get_schemas, registered_names


_ORDERLY_DB_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
_PAGE_ID = "11111111-2222-3333-4444-555555555555"
_BLOCK_ID = "99999999-8888-7777-6666-555555555555"
_USER_ID = "user-bot-1"

_ME = {
    "object": "user",
    "id": _USER_ID,
    "name": "Orderly Bot",
    "type": "bot",
    "bot": {},
}

_WORK_BOARD = {
    "object": "database",
    "id": _ORDERLY_DB_ID,
    "title": [{"type": "text", "plain_text": "Orderly Work Board", "text": {"content": "Orderly Work Board"}}],
    "url": "https://notion.so/orderly-board",
    "archived": False,
    "properties": {
        "Name": {"id": "title", "type": "title", "title": {}},
        "Status": {
            "id": "status",
            "type": "status",
            "status": {
                "options": [
                    {"name": "Open"},
                    {"name": "In Progress"},
                    {"name": "Done"},
                ]
            },
        },
    },
}

_DOC_PAGE = {
    "object": "page",
    "id": _PAGE_ID,
    "url": "https://notion.so/doc",
    "archived": False,
    "parent": {"type": "workspace", "workspace": True},
    "properties": {
        "title": {
            "id": "title",
            "type": "title",
            "title": [{"type": "text", "plain_text": "Spec", "text": {"content": "Spec"}}],
        }
    },
}

_OPEN_TASK = {
    "object": "page",
    "id": "task-open-1",
    "archived": False,
    "url": "https://notion.so/open-task",
    "properties": {
        "Name": {
            "type": "title",
            "title": [{"plain_text": "Ship API", "text": {"content": "Ship API"}}],
        },
        "Status": {"type": "status", "status": {"name": "Open"}},
    },
}

_DONE_TASK = {
    "object": "page",
    "id": "task-done-1",
    "archived": False,
    "url": "https://notion.so/done-task",
    "properties": {
        "Name": {
            "type": "title",
            "title": [{"plain_text": "Old bug", "text": {"content": "Old bug"}}],
        },
        "Status": {"type": "status", "status": {"name": "Done"}},
    },
}

_PARAGRAPH = {
    "object": "block",
    "id": _BLOCK_ID,
    "type": "paragraph",
    "has_children": False,
    "paragraph": {
        "rich_text": [{"type": "text", "plain_text": "Hello board", "text": {"content": "Hello board"}}]
    },
}


def _json_resp(payload: object, status: int = 200):
    body = json.dumps(payload).encode("utf-8")
    resp = MagicMock()
    resp.read.return_value = body
    resp.status = status
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


def _mock_urlopen(routes: dict[tuple[str, str], object]):
    """routes: (METHOD, path-substring) -> payload dict or ('http_error', code, payload)."""

    def _urlopen(req, timeout=30):
        import urllib.error

        url = req.full_url if hasattr(req, "full_url") else str(req)
        method = getattr(req, "get_method", lambda: "GET")()
        for (m, needle), payload in routes.items():
            if m != method:
                continue
            if needle not in url:
                continue
            if isinstance(payload, tuple) and payload and payload[0] == "http_error":
                _, code, body = payload
                raise urllib.error.HTTPError(
                    url,
                    code,
                    "error",
                    hdrs={},
                    fp=io.BytesIO(json.dumps(body).encode("utf-8")),
                )
            return _json_resp(payload)
        raise AssertionError(f"unexpected {method} {url}")

    return _urlopen


@pytest.fixture(autouse=True)
def _clear_notion_env(monkeypatch):
    for key in list(os.environ):
        ku = key.upper()
        if ku.startswith("NOTION_") and (
            ku.endswith("_TOKEN")
            or ku.endswith("_CLIENT_ID")
            or ku.endswith("_CLIENT_SECRET")
            or ku.endswith("_REDIRECT_URI")
        ):
            monkeypatch.delenv(key, raising=False)
    _clear_token_cache()
    yield
    _clear_token_cache()


@pytest.fixture
def orderly_env(monkeypatch):
    monkeypatch.setenv("NOTION_ORDERLY_TOKEN", "secret-orderly-token")


def test_tool_is_registered():
    assert "notion_integration" in registered_names()
    schema = get_schemas(["notion_integration"])[0]
    assert schema["parameters"]["required"] == ["action"]
    enum = schema["parameters"]["properties"]["action"]["enum"]
    for action in _VALID_ACTIONS:
        assert action in enum


# --- Concrete request 1: do you have a notion integration / link account / show the board ---


def test_list_accounts_empty_never_errors():
    result = _notion_integration(action="list_accounts")
    assert not result.startswith("error:")
    assert "0 configured" in result


def test_list_accounts_verifies_orderly_token(orderly_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen({("GET", "/v1/users/me"): _ME}),
    ):
        result = _notion_integration(action="list_accounts")
    assert not result.startswith("error:")
    assert "orderly" in result
    assert "NOTION_ORDERLY_TOKEN" in result
    assert "type=internal" in result
    assert "status=ok" in result
    assert "Orderly Bot" in result
    assert "secret-orderly-token" not in result


def test_show_everything_on_the_board_via_query(orderly_env):
    """Request 1: after linking, show everything on the work board."""
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen(
            {
                (
                    "POST",
                    "/v1/search",
                ): {"object": "list", "results": [_WORK_BOARD], "has_more": False},
                (
                    "POST",
                    f"/v1/databases/{_ORDERLY_DB_ID}/query",
                ): {
                    "object": "list",
                    "results": [_OPEN_TASK, _DONE_TASK],
                    "has_more": False,
                },
            }
        ),
    ):
        result = _notion_integration(
            action="query_database",
            account_name="orderly",
            database_name="Orderly Work Board",
        )
    assert not result.startswith("error:")
    assert "Ship API" in result
    assert "Old bug" in result
    assert _ORDERLY_DB_ID in result


# --- Concrete request 2: list all pages and databases ---


def test_search_lists_all_pages_and_databases(orderly_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen(
            {
                ("POST", "/v1/search"): {
                    "object": "list",
                    "results": [_WORK_BOARD, _DOC_PAGE],
                    "has_more": False,
                }
            }
        ),
    ):
        result = _notion_integration(action="search", account_name="orderly", query="")
    assert not result.startswith("error:")
    assert "1 pages" in result and "1 databases" in result
    assert "Orderly Work Board" in result
    assert "Spec" in result
    assert "[database]" in result
    assert "[page]" in result


# --- Concrete request 3: query Orderly work board open tasks ---


def test_query_orderly_work_board_open_tasks(orderly_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen(
            {
                ("POST", "/v1/search"): {
                    "object": "list",
                    "results": [_WORK_BOARD],
                    "has_more": False,
                },
                (
                    "POST",
                    f"/v1/databases/{_ORDERLY_DB_ID}/query",
                ): {
                    "object": "list",
                    "results": [_OPEN_TASK, _DONE_TASK],
                    "has_more": False,
                },
            }
        ),
    ):
        result = _notion_integration(
            action="query_database",
            account_name="orderly",
            database_name="work board",
            open_only=True,
        )
    assert not result.startswith("error:")
    assert "open tasks" in result
    assert "Ship API" in result
    assert "Old bug" not in result


# --- Additional actions (comprehensive coverage) ---


def test_get_page(orderly_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen({("GET", f"/v1/pages/{_PAGE_ID}"): _DOC_PAGE}),
    ):
        result = _notion_integration(action="get_page", account_name="orderly", page_id=_PAGE_ID)
    assert result.startswith("Page:")
    assert "Spec" in result
    assert _PAGE_ID in result


def test_get_page_blocks_recursive(orderly_env):
    child = dict(_PARAGRAPH)
    parent = {
        "object": "block",
        "id": "parent-block",
        "type": "bulleted_list_item",
        "has_children": True,
        "bulleted_list_item": {
            "rich_text": [{"plain_text": "Item", "text": {"content": "Item"}}]
        },
    }
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen(
            {
                ("GET", f"/v1/blocks/{_PAGE_ID}/children"): {
                    "object": "list",
                    "results": [parent],
                    "has_more": False,
                },
                ("GET", "/v1/blocks/parent-block/children"): {
                    "object": "list",
                    "results": [child],
                    "has_more": False,
                },
            }
        ),
    ):
        result = _notion_integration(
            action="get_page_blocks", account_name="orderly", page_id=_PAGE_ID
        )
    assert "Item" in result
    assert "Hello board" in result


def test_get_database_schema(orderly_env):
    undashed = _ORDERLY_DB_ID.replace("-", "")
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen({("GET", f"/v1/databases/{undashed}"): _WORK_BOARD}),
    ):
        result = _notion_integration(
            action="get_database",
            account_name="orderly",
            database_id=undashed,
        )
    assert "Database:" in result
    assert "Status: status" in result
    assert "Open" in result


def test_create_page(orderly_env):
    created = dict(_OPEN_TASK, id="new-page")
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen({("POST", "/v1/pages"): created}),
    ):
        result = _notion_integration(
            action="create_page",
            account_name="orderly",
            parent_database_id=_ORDERLY_DB_ID,
            title="Ship API",
        )
    assert result.startswith("Created ")
    assert "Ship API" in result


def test_update_page(orderly_env):
    updated = json.loads(json.dumps(_DOC_PAGE))
    updated["properties"]["title"]["title"][0]["plain_text"] = "Renamed"
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen({("PATCH", f"/v1/pages/{_PAGE_ID}"): updated}),
    ):
        result = _notion_integration(
            action="update_page",
            account_name="orderly",
            page_id=_PAGE_ID,
            title="Renamed",
        )
    assert result.startswith("Updated ")
    assert "Renamed" in result


def test_archive_page(orderly_env):
    archived = dict(_DOC_PAGE, archived=True)
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen({("PATCH", f"/v1/pages/{_PAGE_ID}"): archived}),
    ):
        result = _notion_integration(
            action="archive_page", account_name="orderly", page_id=_PAGE_ID
        )
    assert "Archived page" in result
    assert "archived=True" in result


def test_append_block_children(orderly_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen(
            {
                ("POST", f"/v1/blocks/{_PAGE_ID}/children"): {
                    "object": "list",
                    "results": [_PARAGRAPH],
                }
            }
        ),
    ):
        children = json.dumps(
            [
                {
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {"rich_text": [{"type": "text", "text": {"content": "Hello board"}}]},
                }
            ]
        )
        result = _notion_integration(
            action="append_block_children",
            account_name="orderly",
            page_id=_PAGE_ID,
            children=children,
        )
    assert "Appended 1 block" in result


def test_get_block_update_block_delete_block(orderly_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen({("GET", f"/v1/blocks/{_BLOCK_ID}"): _PARAGRAPH}),
    ):
        got = _notion_integration(action="get_block", account_name="orderly", block_id=_BLOCK_ID)
    assert "Hello board" in got

    updated = dict(_PARAGRAPH)
    updated["paragraph"]["rich_text"][0]["plain_text"] = "Edited"
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen({("PATCH", f"/v1/blocks/{_BLOCK_ID}"): updated}),
    ):
        result = _notion_integration(
            action="update_block",
            account_name="orderly",
            block_id=_BLOCK_ID,
            properties=json.dumps(
                {"paragraph": {"rich_text": [{"type": "text", "text": {"content": "Edited"}}]}}
            ),
        )
    assert "Updated block" in result
    assert "Edited" in result

    deleted = dict(_PARAGRAPH, archived=True)
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen({("DELETE", f"/v1/blocks/{_BLOCK_ID}"): deleted}),
    ):
        result = _notion_integration(
            action="delete_block", account_name="orderly", block_id=_BLOCK_ID
        )
    assert "Deleted" in result
    assert "archived=True" in result


def test_update_database(orderly_env):
    updated = dict(_WORK_BOARD)
    updated["title"] = [{"type": "text", "plain_text": "Renamed Board", "text": {"content": "Renamed Board"}}]
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen({("PATCH", f"/v1/databases/{_ORDERLY_DB_ID}"): updated}),
    ):
        result = _notion_integration(
            action="update_database",
            account_name="orderly",
            database_id=_ORDERLY_DB_ID,
            title="Renamed Board",
        )
    assert "Updated " in result
    assert "Renamed Board" in result


def test_list_users_and_get_user(orderly_env):
    person = {
        "object": "user",
        "id": "user-human",
        "name": "Harsh",
        "type": "person",
        "person": {"email": "h@example.com"},
    }
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen(
            {
                ("GET", "/v1/users?"): {
                    "object": "list",
                    "results": [_ME, person],
                    "has_more": False,
                }
            }
        ),
    ):
        listed = _notion_integration(action="list_users", account_name="orderly")
    assert "Orderly Bot" in listed
    assert "Harsh" in listed
    assert "h@example.com" in listed

    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen({("GET", "/v1/users/me"): _ME}),
    ):
        me = _notion_integration(action="get_user", account_name="orderly", user_id="me")
    assert "Orderly Bot" in me


def test_list_comments_and_create_comment(orderly_env):
    comment = {
        "object": "comment",
        "id": "c1",
        "rich_text": [{"plain_text": "Looks good", "text": {"content": "Looks good"}}],
        "created_by": {"id": _USER_ID},
        "created_time": "2026-01-01T00:00:00.000Z",
    }
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen(
            {
                ("GET", "/v1/comments?"): {
                    "object": "list",
                    "results": [comment],
                    "has_more": False,
                }
            }
        ),
    ):
        listed = _notion_integration(
            action="list_comments", account_name="orderly", page_id=_PAGE_ID
        )
    assert "Looks good" in listed

    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen({("POST", "/v1/comments"): comment}),
    ):
        created = _notion_integration(
            action="create_comment",
            account_name="orderly",
            page_id=_PAGE_ID,
            comment="Looks good",
        )
    assert created.startswith("Created ")
    assert "Looks good" in created


def test_404_hints_to_share_with_integration(orderly_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen(
            {
                ("GET", f"/v1/pages/{_PAGE_ID}"): (
                    "http_error",
                    404,
                    {"object": "error", "status": 404, "message": "Could not find page"},
                )
            }
        ),
    ):
        result = _notion_integration(action="get_page", account_name="orderly", page_id=_PAGE_ID)
    assert result.startswith("error:")
    assert "404" in result
    assert "shared with the integration" in result


def test_401_invalid_token(orderly_env):
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen(
            {
                ("GET", "/v1/users/me"): (
                    "http_error",
                    401,
                    {"object": "error", "status": 401, "message": "API token is invalid"},
                )
            }
        ),
    ):
        result = _notion_integration(action="get_user", account_name="orderly", user_id="me")
    assert result.startswith("error:")
    assert "401" in result
    assert "token invalid" in result.lower() or "invalid" in result.lower()


def test_invalid_action(orderly_env):
    result = _notion_integration(action="explode")
    assert result.startswith("error:")
    assert "invalid action" in result


def test_pagination_on_search(orderly_env):
    calls = {"n": 0}

    def _urlopen(req, timeout=30):
        calls["n"] += 1
        if calls["n"] == 1:
            return _json_resp(
                {
                    "object": "list",
                    "results": [_WORK_BOARD],
                    "has_more": True,
                    "next_cursor": "cur-2",
                }
            )
        return _json_resp(
            {"object": "list", "results": [_DOC_PAGE], "has_more": False}
        )

    with patch("urllib.request.urlopen", side_effect=_urlopen):
        result = _notion_integration(action="search", account_name="orderly")
    assert calls["n"] == 2
    assert "Orderly Work Board" in result
    assert "Spec" in result


# --- OAuth accounts ---


@pytest.fixture
def oauth_env(monkeypatch):
    monkeypatch.setenv("NOTION_PERSONAL_CLIENT_ID", "oauth-client-id")
    monkeypatch.setenv("NOTION_PERSONAL_CLIENT_SECRET", "oauth-client-secret")


def test_list_accounts_oauth_not_authenticated(oauth_env):
    result = _notion_integration(action="list_accounts")
    assert not result.startswith("error:")
    assert "personal" in result
    assert "type=oauth" in result
    assert "auth=not authenticated" in result
    assert "NOTION_PERSONAL_CLIENT_ID" in result


def test_list_accounts_oauth_authenticated(oauth_env):
    _persist_tokens(
        "personal",
        {
            "access_token": "oauth-access-token",
            "workspace_name": "My Workspace",
        },
    )
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen({("GET", "/v1/users/me"): _ME}),
    ):
        result = _notion_integration(action="list_accounts")
    assert "auth=authenticated" in result
    assert "workspace=My Workspace" in result
    assert "oauth-access-token" not in result


def test_oauth_cached_token_preferred_over_env_token(oauth_env, monkeypatch):
    monkeypatch.setenv("NOTION_PERSONAL_TOKEN", "internal-fallback-token")
    _persist_tokens("personal", {"access_token": "cached-oauth-token"})
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen({("GET", "/v1/users/me"): _ME}),
    ) as mock_open:
        result = _notion_integration(action="get_user", account_name="personal", user_id="me")
    assert not result.startswith("error:")
    assert "Orderly Bot" in result
    req = mock_open.call_args[0][0]
    assert req.get_header("Authorization") == "Bearer cached-oauth-token"


def test_oauth_unauthenticated_data_action_prompts_login(oauth_env):
    result = _notion_integration(action="search", account_name="personal", query="")
    assert result.startswith("error:")
    assert "not authenticated" in result.lower()
    assert "login" in result.lower()


def test_logout_clears_cached_oauth_token(oauth_env):
    _persist_tokens("personal", {"access_token": "cached-oauth-token"})
    result = _notion_integration(action="logout", account_name="personal")
    assert not result.startswith("error:")
    assert "Cleared cached OAuth token" in result
    listed = _notion_integration(action="list_accounts")
    assert "auth=not authenticated" in listed


def test_login_mocked_oauth_flow(oauth_env, monkeypatch):
    from orchestrator.tools import notion_integration as ni

    monkeypatch.setattr(
        ni,
        "_run_auth_code_flow",
        lambda creds: {
            "access_token": "fresh-oauth-token",
            "workspace_name": "Signed In WS",
        },
    )
    result = _notion_integration(action="login", account_name="personal")
    assert not result.startswith("error:")
    assert "Signed in" in result
    listed = _notion_integration(action="list_accounts")
    assert "auth=authenticated" in listed


def test_oauth_401_suggests_relogin(oauth_env):
    _persist_tokens("personal", {"access_token": "stale-oauth-token"})
    with patch(
        "urllib.request.urlopen",
        side_effect=_mock_urlopen(
            {
                ("GET", "/v1/users/me"): (
                    "http_error",
                    401,
                    {"object": "error", "status": 401, "message": "API token is invalid"},
                )
            }
        ),
    ):
        result = _notion_integration(action="get_user", account_name="personal", user_id="me")
    assert result.startswith("error:")
    assert "401" in result
    assert "login" in result.lower()
    assert "not authenticated" in result.lower()
