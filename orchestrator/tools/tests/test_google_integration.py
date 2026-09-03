"""Hermetic tests for google_integration (HTTP/browser mocked; no live network)."""

from __future__ import annotations

import http.client
import json
import os
import socket
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable
from unittest.mock import MagicMock, patch

import pytest

from orchestrator.tools import google_integration as gi
from orchestrator.tools.google_integration import (
    _clear_token_cache,
    _google_integration,
    _persist_tokens,
)
from orchestrator.tools.registry import registered_names

_SHARED_ENV = {
    "GOOGLE_CLIENT_ID": "client.apps.googleusercontent.com",
    "GOOGLE_CLIENT_SECRET": "secret-shared",
}


def _clear_google_env() -> dict[str, str]:
    """Blank any GOOGLE_* credential vars so tests see a clean slate."""
    return {
        k: ""
        for k in list(os.environ)
        if k.startswith("GOOGLE_")
        and (
            k.endswith("_CLIENT_ID")
            or k.endswith("_CLIENT_SECRET")
            or k.endswith("_REDIRECT_URI")
            or k
            in (
                "GOOGLE_CLIENT_ID",
                "GOOGLE_CLIENT_SECRET",
                "GOOGLE_REDIRECT_URI",
            )
        )
    }


def _seed_tokens(account: str, **extra: Any) -> None:
    entry = {
        "access_token": f"token-{account}",
        "refresh_token": f"refresh-{account}",
        "expires_at": time.time() + 3600,
    }
    entry.update(extra)
    _persist_tokens(account, entry)


def _mock_urlopen(route: Callable[..., Any]):
    def _urlopen(req, timeout=30):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        method = getattr(req, "get_method", lambda: "GET")()
        payload = route(method, url, req)
        if isinstance(payload, Exception):
            raise payload
        body = json.dumps(payload).encode("utf-8")
        resp = MagicMock()
        resp.read.return_value = body
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    return _urlopen


def _msg_detail(
    mid: str,
    *,
    subject: str,
    sender: str,
    date: str,
    snippet: str,
    label_ids: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": mid,
        "threadId": f"thread-{mid}",
        "snippet": snippet,
        "labelIds": label_ids or ["INBOX"],
        "payload": {
            "headers": [
                {"name": "From", "value": sender},
                {"name": "Subject", "value": subject},
                {"name": "Date", "value": date},
            ]
        },
    }


def _is_message_list(url: str) -> bool:
    """True for .../users/me/messages or .../messages?..., not .../messages/{id}."""
    if "/users/me/messages/" in url:
        return False
    return "/users/me/messages" in url


def _message_id_from_url(url: str) -> str:
    return url.split("/messages/")[1].split("?")[0]


@pytest.fixture(autouse=True)
def _reset_tokens(tmp_path: Path):
    _clear_token_cache()
    with patch.object(gi, "_TOKEN_DIR", tmp_path / "google_tokens"):
        yield
    _clear_token_cache()


def test_tool_registered():
    assert "google_integration" in registered_names()


# --- Concrete request 1: list my Google accounts and show which ones are logged in ---


def test_list_google_accounts_and_auth_status():
    """list_accounts shows signed-in accounts and which are authenticated."""
    _seed_tokens("work")
    # personal has a token file but no usable tokens → listed, not authenticated
    _persist_tokens(
        "personal",
        {
            "access_token": "expired",
            "expires_at": time.time() - 100,
        },
    )
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False):
        result = _google_integration(action="list_accounts")

    assert not result.startswith("error:"), result
    wrapped = json.loads(result)
    assert wrapped["success"] is True
    data = wrapped["data"]
    assert data["oauth_client_configured"] is True
    by_name = {a["account_name"]: a for a in data["accounts"]}
    assert "personal" in by_name
    assert "work" in by_name
    assert by_name["work"]["authenticated"] is True
    assert by_name["personal"]["authenticated"] is False
    assert data["count"] >= 2


# --- Concrete request 2: get my last 15 emails from my work Google account ---


def test_get_last_15_emails_from_work_account():
    """get_emails with account_name=work and limit=15 returns 15 messages."""
    _seed_tokens("work")

    def route(method, url, req):
        if "oauth2.googleapis.com/token" in url:
            raise AssertionError("should use cached access token")
        if _is_message_list(url):
            assert "maxResults=15" in url or "maxResults%3D15" in url
            decoded = urllib.parse.unquote(url)
            assert "labelIds=INBOX" in decoded
            return {
                "messages": [
                    {"id": f"w{i}", "threadId": f"tw{i}"} for i in range(1, 16)
                ]
            }
        if "/users/me/messages/" in url:
            mid = _message_id_from_url(url)
            n = int(mid[1:])
            return _msg_detail(
                mid,
                subject=f"Work email {n}",
                sender=f"colleague{n}@work.example",
                date="Mon, 21 Jul 2026 10:00:00 +0000",
                snippet=f"Snippet for work email {n}",
            )
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _google_integration(
            action="get_emails",
            account_name="work",
            limit=15,
        )

    assert not result.startswith("error:"), result
    wrapped = json.loads(result)
    assert wrapped["success"] is True
    data = wrapped["data"]
    assert data["account"] == "work"
    assert data["folder"] == "INBOX"
    assert data["count"] == 15
    assert len(data["emails"]) == 15
    assert data["emails"][0]["subject"] == "Work email 1"
    assert "from" in data["emails"][0]
    assert "snippet" in data["emails"][0]
    assert "date" in data["emails"][0]


# --- Concrete request 3: search my Gmail for emails about the project deadline ---


def test_search_gmail_for_project_deadline():
    """search_emails with a project-deadline query returns matching messages."""
    _seed_tokens("personal")

    subjects = {
        "d1": "Project deadline approaching",
        "d2": "Re: project deadline reminder",
    }

    def route(method, url, req):
        if _is_message_list(url):
            decoded = urllib.parse.unquote(url).lower()
            assert "q=" in decoded
            assert "project" in decoded
            assert "deadline" in decoded
            return {
                "messages": [
                    {"id": "d1", "threadId": "td1"},
                    {"id": "d2", "threadId": "td2"},
                ]
            }
        if "/users/me/messages/" in url:
            mid = _message_id_from_url(url)
            return _msg_detail(
                mid,
                subject=subjects.get(mid, "deadline"),
                sender="pm@example.com",
                date="Sun, 20 Jul 2026 09:00:00 +0000",
                snippet="Please review the project deadline by Friday",
            )
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _google_integration(
            action="search_emails",
            account_name="personal",
            query="project deadline",
        )

    assert not result.startswith("error:"), result
    wrapped = json.loads(result)
    assert wrapped["success"] is True
    data = wrapped["data"]
    assert data["query"] == "project deadline"
    assert data["count"] == 2
    assert "deadline" in data["emails"][0]["subject"].lower()
    assert data["emails"][0]["snippet"]


def test_search_requires_query():
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False):
        result = _google_integration(action="search_emails", account_name="work")
    assert result.startswith("error:")
    assert "query is required" in result


def test_get_calendar_includes_attendees():
    _seed_tokens("work")

    def route(method, url, req):
        if "calendar/v3/calendars/primary/events" in url:
            return {
                "items": [
                    {
                        "id": "evt1",
                        "summary": "Sprint planning",
                        "start": {"dateTime": "2026-07-22T10:00:00Z"},
                        "end": {"dateTime": "2026-07-22T11:00:00Z"},
                        "attendees": [
                            {"email": "alice@work.example"},
                            {"email": "bob@work.example"},
                        ],
                        "hangoutLink": "https://meet.google.com/abc-defg-hij",
                        "htmlLink": "https://calendar.google.com/event?eid=evt1",
                    }
                ]
            }
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _google_integration(action="get_calendar", account_name="work")

    wrapped = json.loads(result)
    assert wrapped["success"] is True
    ev = wrapped["data"]["events"][0]
    assert ev["title"] == "Sprint planning"
    assert ev["attendees"] == ["alice@work.example", "bob@work.example"]
    assert "meet.google.com" in (ev["meet_link"] or "")


def test_get_profile():
    _seed_tokens("personal")

    def route(method, url, req):
        if "oauth2/v2/userinfo" in url:
            return {
                "id": "123",
                "name": "Ada Lovelace",
                "email": "ada@personal.example",
                "picture": "https://example.com/ada.jpg",
            }
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _google_integration(action="get_profile", account_name="personal")

    wrapped = json.loads(result)
    assert wrapped["success"] is True
    profile = wrapped["data"]["profile"]
    assert profile["name"] == "Ada Lovelace"
    assert profile["email"] == "ada@personal.example"
    assert profile["picture"]


def test_logout_clears_tokens():
    _seed_tokens("work")
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False):
        result = _google_integration(action="logout", account_name="work")
    wrapped = json.loads(result)
    assert wrapped["success"] is True
    assert wrapped["data"]["status"] == "logged_out"
    assert gi._load_cached_tokens("work") is None


def test_delink_account_removes_tokens():
    _seed_tokens("default")
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False):
        result = _google_integration(
            action="delink_account", account_name="default"
        )
    wrapped = json.loads(result)
    assert wrapped["success"] is True
    assert wrapped["data"]["status"] == "delinked"
    assert wrapped["data"]["account"] == "default"
    assert "delinked" in wrapped["data"]["message"].lower()
    assert gi._load_cached_tokens("default") is None
    assert not gi._token_path("default").is_file()


def test_delink_account_requires_account_name():
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False):
        result = _google_integration(action="delink_account")
    assert result.startswith("error:")
    assert "account_name is required" in result


def test_unsigned_in_account_needs_login():
    """Any account_name is valid; without tokens, reads return not_authenticated."""
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False):
        result = _google_integration(action="get_emails", account_name="missing")
    assert result.startswith("error:")
    assert "not_authenticated" in result
    assert "missing" in result


def test_missing_shared_credentials():
    """Without GOOGLE_CLIENT_ID/SECRET, actions that need auth fail clearly."""
    with patch.dict("os.environ", _clear_google_env(), clear=False):
        result = _google_integration(action="get_emails")
    assert result.startswith("error:")
    assert "GOOGLE_CLIENT_ID" in result
    assert "GOOGLE_CLIENT_SECRET" in result


def test_default_account_name_when_omitted():
    """Omitting account_name with no sign-ins falls back to 'default'."""
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False):
        result = _google_integration(action="get_emails")
    assert result.startswith("error:")
    assert "not_authenticated" in result
    assert "default" in result


def test_invalid_action():
    result = _google_integration(action="not_a_real_action")
    assert result.startswith("error:")
    assert "invalid action" in result


def test_create_calendar_event_with_meet_and_attendees():
    _seed_tokens("work")
    captured: dict[str, Any] = {}

    def route(method, url, req):
        if method == "POST" and "calendar/v3/calendars/primary/events" in url:
            assert "conferenceDataVersion=1" in url
            raw = req.data.decode("utf-8") if req.data else "{}"
            body = json.loads(raw)
            captured["body"] = body
            assert body["summary"] == "Design sync"
            assert body["start"]["dateTime"].endswith("Z")
            assert body["end"]["dateTime"].endswith("Z")
            assert body["attendees"] == [
                {"email": "alice@work.example"},
                {"email": "bob@work.example"},
            ]
            assert body["conferenceData"]["createRequest"]["conferenceSolutionKey"][
                "type"
            ] == "hangoutsMeet"
            return {
                "id": "evt-new",
                "summary": body["summary"],
                "description": body.get("description", ""),
                "start": body["start"],
                "end": body["end"],
                "attendees": body["attendees"],
                "hangoutLink": "https://meet.google.com/xyz-abcd-efg",
                "htmlLink": "https://calendar.google.com/event?eid=evt-new",
                "conferenceData": {
                    "entryPoints": [
                        {
                            "entryPointType": "video",
                            "uri": "https://meet.google.com/xyz-abcd-efg",
                        }
                    ]
                },
            }
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _google_integration(
            action="create_calendar_event",
            account_name="work",
            title="Design sync",
            description="Weekly design review",
            start_time="2026-07-25T10:00:00",
            end_time="2026-07-25T11:00:00",
            attendees="alice@work.example, bob@work.example",
        )

    assert not result.startswith("error:"), result
    wrapped = json.loads(result)
    assert wrapped["success"] is True
    data = wrapped["data"]
    assert data["status"] == "created"
    ev = data["event"]
    assert ev["title"] == "Design sync"
    assert "meet.google.com" in (ev["meet_link"] or "")
    assert ev["attendees"] == ["alice@work.example", "bob@work.example"]
    assert captured["body"]["description"] == "Weekly design review"


def test_create_calendar_event_requires_fields():
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False):
        missing_title = _google_integration(
            action="create_calendar_event",
            start_time="2026-07-25T10:00:00",
            end_time="2026-07-25T11:00:00",
        )
        missing_start = _google_integration(
            action="create_calendar_event",
            title="Sync",
            end_time="2026-07-25T11:00:00",
        )
        missing_end = _google_integration(
            action="create_calendar_event",
            title="Sync",
            start_time="2026-07-25T10:00:00",
        )
    assert "title is required" in missing_title
    assert "start_time is required" in missing_start
    assert "end_time is required" in missing_end


def test_list_meetings_by_day():
    _seed_tokens("personal")

    def route(method, url, req):
        if "calendar/v3/calendars/primary/events" in url:
            decoded = urllib.parse.unquote(url)
            assert "timeMin=2026-07-22T00:00:00Z" in decoded
            assert "timeMax=2026-07-23T00:00:00Z" in decoded
            return {
                "items": [
                    {
                        "id": "m1",
                        "summary": "Standup",
                        "start": {"dateTime": "2026-07-22T09:00:00Z"},
                        "end": {"dateTime": "2026-07-22T09:30:00Z"},
                        "hangoutLink": "https://meet.google.com/aaa-bbbb-ccc",
                    },
                    {
                        "id": "m2",
                        "summary": "1:1",
                        "start": {"dateTime": "2026-07-22T15:00:00Z"},
                        "end": {"dateTime": "2026-07-22T15:30:00Z"},
                    },
                ]
            }
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _google_integration(
            action="list_meetings_by_day",
            account_name="personal",
            date="2026-07-22",
            limit=20,
        )

    wrapped = json.loads(result)
    assert wrapped["success"] is True
    data = wrapped["data"]
    assert data["date"] == "2026-07-22"
    assert data["count"] == 2
    assert data["events"][0]["title"] == "Standup"
    assert "meet.google.com" in (data["events"][0]["meet_link"] or "")


def test_list_meetings_by_day_requires_date():
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False):
        result = _google_integration(action="list_meetings_by_day")
    assert result.startswith("error:")
    assert "date is required" in result


def test_list_all_meetings():
    _seed_tokens("work")

    def route(method, url, req):
        if "calendar/v3/calendars/primary/events" in url:
            assert "timeMin=" in url
            assert "orderBy=startTime" in urllib.parse.unquote(url)
            return {
                "items": [
                    {
                        "id": "u1",
                        "summary": "All-hands",
                        "start": {"dateTime": "2026-07-30T17:00:00Z"},
                        "end": {"dateTime": "2026-07-30T18:00:00Z"},
                        "attendees": [{"email": "team@work.example"}],
                    }
                ]
            }
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _google_integration(
            action="list_all_meetings",
            account_name="work",
            limit=5,
        )

    wrapped = json.loads(result)
    assert wrapped["success"] is True
    data = wrapped["data"]
    assert data["count"] == 1
    assert data["events"][0]["title"] == "All-hands"
    assert data["events"][0]["attendees"] == ["team@work.example"]


def test_calendar_write_scope_present():
    assert "https://www.googleapis.com/auth/calendar" in gi._SCOPES
    assert "calendar.readonly" not in gi._SCOPES
    assert "create_calendar_event" in gi._VALID_ACTIONS
    assert "list_meetings_by_day" in gi._VALID_ACTIONS
    assert "list_all_meetings" in gi._VALID_ACTIONS
    assert "delink_account" in gi._VALID_ACTIONS


def test_send_email_scope_and_action_registered():
    assert "send_email" in gi._VALID_ACTIONS
    assert "https://www.googleapis.com/auth/gmail.send" in gi._SCOPES


def test_send_email_minimal():
    """Minimal send (no attachments) builds a correct MIME raw payload."""
    import base64
    import email
    from email import policy

    _seed_tokens("work")
    captured: dict[str, Any] = {}

    def route(method, url, req):
        if method == "POST" and url.rstrip("/").endswith("/users/me/messages/send"):
            raw_body = req.data.decode("utf-8") if req.data else "{}"
            payload = json.loads(raw_body)
            captured["payload"] = payload
            mime_bytes = base64.urlsafe_b64decode(payload["raw"])
            captured["mime_bytes"] = mime_bytes
            parsed = email.message_from_bytes(mime_bytes, policy=policy.default)
            assert "alice@example.com" in (parsed["To"] or "")
            assert "Hello there" in str(parsed["Subject"] or "")
            # Walk for the plain-text body part.
            body_text = None
            if parsed.is_multipart():
                for part in parsed.walk():
                    if part.get_content_type() == "text/plain":
                        body_text = part.get_content()
                        break
            else:
                body_text = parsed.get_content()
            assert body_text is not None
            assert "This is the body." in body_text
            return {
                "id": "test-msg-1",
                "threadId": "t1",
                "labelIds": ["SENT"],
            }
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _google_integration(
            action="send_email",
            account_name="work",
            to="alice@example.com",
            subject="Hello there",
            body="This is the body.",
        )

    assert not result.startswith("error:"), result
    wrapped = json.loads(result)
    assert wrapped["success"] is True
    data = wrapped["data"]
    assert data["message_id"] == "test-msg-1"
    assert "alice@example.com" in data["to"]
    parsed = email.message_from_bytes(captured["mime_bytes"], policy=policy.default)
    assert "alice@example.com" in (parsed["To"] or "")
    assert "Hello there" in str(parsed["Subject"] or "")

def test_send_email_with_attachments(tmp_path: Path):
    """PDF + docx attachments are MIME-encoded with correct filenames/types."""
    import base64
    import email
    from email import policy

    _seed_tokens("work")
    pdf_path = tmp_path / "cv.pdf"
    docx_path = tmp_path / "letter.docx"
    pdf_bytes = b"%PDF-1.4 fake pdf content"
    docx_bytes = b"PK\x03\x04 fake docx bytes"
    pdf_path.write_bytes(pdf_bytes)
    docx_path.write_bytes(docx_bytes)

    captured: dict[str, Any] = {}

    def route(method, url, req):
        if method == "POST" and url.rstrip("/").endswith("/users/me/messages/send"):
            raw_body = req.data.decode("utf-8") if req.data else "{}"
            payload = json.loads(raw_body)
            mime_bytes = base64.urlsafe_b64decode(payload["raw"])
            captured["mime_bytes"] = mime_bytes
            return {
                "id": "test-msg-2",
                "threadId": "t2",
                "labelIds": ["SENT"],
            }
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _google_integration(
            action="send_email",
            account_name="work",
            to=["bob@example.com"],
            subject="Resume packet",
            body="Please find attached.",
            attachments=[str(pdf_path), str(docx_path)],
        )

    assert not result.startswith("error:"), result
    wrapped = json.loads(result)
    assert wrapped["success"] is True
    assert wrapped["data"]["message_id"] == "test-msg-2"

    parsed = email.message_from_bytes(captured["mime_bytes"], policy=policy.default)
    attach_parts = [
        p
        for p in parsed.walk()
        if p.get_content_disposition() == "attachment"
    ]
    assert len(attach_parts) == 2
    by_name = {p.get_filename(): p for p in attach_parts}
    assert set(by_name) == {"cv.pdf", "letter.docx"}

    pdf_part = by_name["cv.pdf"]
    assert pdf_part.get_content_type() == "application/pdf"
    assert pdf_part.get_payload(decode=True) == pdf_bytes

    docx_part = by_name["letter.docx"]
    docx_types = {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/octet-stream",
    }
    assert docx_part.get_content_type() in docx_types
    assert docx_part.get_payload(decode=True) == docx_bytes


def test_send_email_missing_attachment():
    """Nonexistent attachment path fails before any HTTP call."""
    _seed_tokens("work")
    missing = "/tmp/aanya_definitely_missing_attachment_xyz.pdf"

    def route(method, url, req):
        raise AssertionError(f"HTTP should not be called: {method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _google_integration(
            action="send_email",
            account_name="work",
            to="alice@example.com",
            subject="Hi",
            body="Body",
            attachments=[missing],
        )

    assert result.startswith("error:")
    assert missing in result or "attachment not found" in result


def test_send_email_requires_fields():
    """to / subject / body are required for send_email."""
    _seed_tokens("work")
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False):
        missing_to = _google_integration(
            action="send_email",
            account_name="work",
            subject="Hi",
            body="Body",
        )
        empty_to = _google_integration(
            action="send_email",
            account_name="work",
            to="  ",
            subject="Hi",
            body="Body",
        )
        missing_subject = _google_integration(
            action="send_email",
            account_name="work",
            to="alice@example.com",
            body="Body",
        )
        missing_body = _google_integration(
            action="send_email",
            account_name="work",
            to="alice@example.com",
            subject="Hi",
        )

    assert missing_to.startswith("error:")
    assert "to is required" in missing_to
    assert empty_to.startswith("error:")
    assert "to is required" in empty_to
    assert missing_subject.startswith("error:")
    assert "subject is required" in missing_subject
    assert missing_body.startswith("error:")
    assert "body is required" in missing_body


# --------------------------------------------------------------------- browser selection (login)


def test_named_browser_argv_builds_open_a():
    argv = gi._named_browser_argv(
        "https://accounts.google.com/o/oauth2/v2/auth?x=1",
        "Google Chrome",
    )
    assert argv == [
        "open",
        "-a",
        "Google Chrome",
        "https://accounts.google.com/o/oauth2/v2/auth?x=1",
    ]


def test_named_browser_argv_strips_whitespace():
    argv = gi._named_browser_argv("https://example.com/auth", "  Safari  ")
    assert argv == ["open", "-a", "Safari", "https://example.com/auth"]


def test_mac_app_exists_for_installed_browsers():
    """Real filesystem check — no browser window, just .app presence."""
    assert gi._mac_app_exists("Safari") is True
    assert gi._mac_app_exists("Google Chrome") is True
    assert gi._mac_app_exists("BogusBrowserXYZ999") is False
    assert gi._mac_app_exists("") is False
    assert gi._mac_app_exists("   ") is False


def test_open_authorize_url_named_when_installed():
    url = "https://accounts.google.com/o/oauth2/v2/auth?test=1"
    with (
        patch.object(gi, "_mac_app_exists", return_value=True),
        patch.object(gi.subprocess, "run") as run_mock,
        patch.object(gi.webbrowser, "open") as wb_mock,
    ):
        run_mock.return_value = MagicMock(returncode=0, stderr="")
        path = gi._open_authorize_url(url, browser="Opera GX")
    assert path == "named"
    run_mock.assert_called_once_with(
        ["open", "-a", "Opera GX", url],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    wb_mock.assert_not_called()


def test_open_authorize_url_falls_back_when_missing():
    url = "https://accounts.google.com/o/oauth2/v2/auth?test=1"
    with (
        patch.object(gi, "_mac_app_exists", return_value=False),
        patch.object(gi.subprocess, "run") as run_mock,
        patch.object(gi.webbrowser, "open") as wb_mock,
    ):
        path = gi._open_authorize_url(url, browser="NotARealBrowser")
    assert path == "default"
    run_mock.assert_not_called()  # never tried open -a for a missing app
    wb_mock.assert_called_once_with(url)


def test_open_authorize_url_default_when_browser_omitted():
    url = "https://accounts.google.com/o/oauth2/v2/auth?test=1"
    with (
        patch.object(gi.subprocess, "run") as run_mock,
        patch.object(gi.webbrowser, "open") as wb_mock,
    ):
        path = gi._open_authorize_url(url, browser=None)
    assert path == "default"
    run_mock.assert_not_called()
    wb_mock.assert_called_once_with(url)


def test_login_schema_documents_browser_param():
    from orchestrator.tools.registry import get_schemas

    schemas = {s["name"]: s for s in get_schemas(["google_integration"])}
    props = schemas["google_integration"]["parameters"]["properties"]
    assert "browser" in props
    assert props["browser"]["type"] == "string"
    assert "login" in props["browser"]["description"].lower()
    assert "open -a" in props["browser"]["description"]
    # browser is optional — not in required
    assert "browser" not in schemas["google_integration"]["parameters"].get(
        "required", []
    )


# ---------------------------------------------------------- link login (open_browser=False)


def _free_port() -> int:
    """Pick a currently-free localhost TCP port."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_login_open_browser_false_returns_url_and_auto_completes():
    """open_browser=False returns the auth URL (no browser opened) and the flow
    completes by itself when the callback hits the background listener."""
    port = _free_port()
    env = {
        **_clear_google_env(),
        **_SHARED_ENV,
        "GOOGLE_REDIRECT_URI": f"http://localhost:{port}/callback",
    }

    def route(method, url, req):
        assert method == "POST"
        assert "oauth2.googleapis.com/token" in url
        return {
            "access_token": "at-link",
            "refresh_token": "rt-link",
            "expires_in": 3600,
            "scope": "openid email",
        }

    # Keep urlopen mocked until after the background thread exchanges the code
    # (the handler returns the auth URL before that POST happens).
    with patch.dict("os.environ", env, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        with patch.object(gi, "_open_authorize_url") as open_spy, patch.object(
            gi.webbrowser, "open"
        ) as wb_spy:
            result = _google_integration(
                action="login", account_name="linked", open_browser=False
            )

        assert not result.startswith("error:"), result
        wrapped = json.loads(result)
        assert wrapped["success"] is True
        data = wrapped["data"]
        assert data["status"] == "awaiting_authorization"
        assert data["mode"] == "link_auto"
        assert data["account_name"] == "linked"
        assert data["listener"] == "listening"
        assert "accounts.google.com/o/oauth2/v2/auth" in data["auth_url"]
        assert "state=" in data["auth_url"]
        # No browser was opened by the tool.
        open_spy.assert_not_called()
        wb_spy.assert_not_called()

        # Simulate the manager opening the URL and the user authorizing: Google
        # redirects the browser to the localhost callback the tool left listening.
        state = urllib.parse.parse_qs(
            urllib.parse.urlparse(data["auth_url"]).query
        )["state"][0]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(
            "GET", f"/callback?code=fake-link-code&state={state}"
        )
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        conn.close()
        assert resp.status == 200
        assert "Login successful" in body

        # Flow completed by itself: token cached, pending record cleared.
        deadline = time.time() + 8
        cached = None
        pending_gone = False
        while time.time() < deadline:
            cached = gi._load_cached_tokens("linked")
            pending_gone = not gi._pending_auth_path(gi._TOKEN_DIR, "linked").is_file()
            if cached and pending_gone:
                break
            time.sleep(0.05)
        assert cached is not None
        assert cached["refresh_token"] == "rt-link"
        assert pending_gone

        listing = json.loads(_google_integration(action="list_accounts"))
    names = {a["account_name"] for a in listing["data"]["accounts"]}
    assert "linked" in names


def test_login_open_browser_false_does_not_touch_headless_or_browser_params():
    """open_browser=False wins over headless/browser: no browser, link flow."""
    port = _free_port()
    env = {
        **_clear_google_env(),
        **_SHARED_ENV,
        "GOOGLE_REDIRECT_URI": f"http://localhost:{port}/callback",
    }
    with patch.dict("os.environ", env, clear=False), patch.object(
        gi, "_login"
    ) as interactive_spy, patch.object(
        gi, "_start_headless_login"
    ) as headless_spy, patch.object(
        gi.webbrowser, "open"
    ) as wb_spy, patch.object(
        gi, "_auto_headless", return_value=True
    ):
        result = _google_integration(
            action="login",
            account_name="linked2",
            open_browser=False,
            headless=True,
            browser="Safari",
        )
    interactive_spy.assert_not_called()
    headless_spy.assert_not_called()
    wb_spy.assert_not_called()
    wrapped = json.loads(result)
    assert wrapped["success"] is True
    assert "accounts.google.com" in wrapped["data"]["auth_url"]


def test_login_open_browser_true_forces_interactive():
    """open_browser=True always opens the browser, even if auto-headless."""
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch.object(
        gi, "_auto_headless", return_value=True
    ), patch.object(gi, "_start_headless_login") as headless_spy, patch.object(
        gi, "_login", return_value={"status": "authenticated"}
    ) as interactive_spy:
        result = _google_integration(
            action="login",
            account_name="forced",
            open_browser=True,
            browser="Safari",
        )
    headless_spy.assert_not_called()
    interactive_spy.assert_called_once()
    kwargs = interactive_spy.call_args.kwargs
    assert kwargs.get("browser") == "Safari"
    assert json.loads(result)["data"]["status"] == "authenticated"


def test_login_default_behavior_unchanged():
    """No open_browser → today's behavior (headless paste-back when auto)."""
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch.object(
        gi, "_auto_headless", return_value=True
    ), patch.object(
        gi, "_start_headless_login", return_value={"status": "awaiting_authorization"}
    ) as headless_spy, patch.object(
        gi, "_login"
    ) as interactive_spy:
        result = _google_integration(action="login", account_name="authed")
    interactive_spy.assert_not_called()
    assert headless_spy.call_count == 1
    assert not result.startswith("error:"), result
    # and with auto-headless False it must go interactive
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch.object(
        gi, "_auto_headless", return_value=False
    ), patch.object(gi, "_start_headless_login") as headless_spy2, patch.object(
        gi, "_login", return_value={"status": "authenticated"}
    ) as interactive_spy2:
        result2 = _google_integration(action="login", account_name="authed2")
    headless_spy2.assert_not_called()
    interactive_spy2.assert_called_once()
    assert json.loads(result2)["data"]["status"] == "authenticated"


def test_link_listener_self_cleans_on_timeout():
    """A link login nobody completes closes its listener after wait_seconds."""
    port = _free_port()
    env = {
        **_clear_google_env(),
        **_SHARED_ENV,
        "GOOGLE_REDIRECT_URI": f"http://localhost:{port}/callback",
    }

    def route(method, url, req):
        raise AssertionError("no HTTP expected")

    with patch.dict("os.environ", env, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        creds = gi._load_credentials()
        assert isinstance(creds, dict)
        out = gi._start_link_login(
            creds, "never", gi._TOKEN_DIR, wait_seconds=1
        )
    assert out["status"] == "awaiting_authorization"
    deadline = time.time() + 6
    while time.time() < deadline:
        if gi._listening_pids(port) == []:
            break
        time.sleep(0.1)
    assert gi._listening_pids(port) == [], "listener should have self-closed"


def test_link_login_schema_documents_open_browser_param():
    from orchestrator.tools.registry import get_schemas

    schemas = {s["name"]: s for s in get_schemas(["google_integration"])}
    props = schemas["google_integration"]["parameters"]["properties"]
    assert "open_browser" in props
    assert props["open_browser"]["type"] == "boolean"
    assert "login" in props["open_browser"]["description"].lower()
    assert "no browser" in props["open_browser"]["description"].lower()
    assert "open_browser" not in schemas["google_integration"]["parameters"].get(
        "required", []
    )
