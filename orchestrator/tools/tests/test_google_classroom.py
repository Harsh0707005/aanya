"""Hermetic tests for google_classroom (HTTP/browser mocked; no live network)."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
from io import BytesIO
from pathlib import Path
from typing import Any, Callable
from unittest.mock import MagicMock, patch

import pytest

from orchestrator.tools import google_classroom as gc
from orchestrator.tools.google_classroom import (
    _clear_token_cache,
    _google_classroom,
    _persist_tokens,
)
from orchestrator.tools.registry import registered_names

_SHARED_ENV = {
    "GOOGLE_CLIENT_ID": "client.apps.googleusercontent.com",
    "GOOGLE_CLIENT_SECRET": "secret-shared",
}


def _clear_google_env() -> dict[str, str]:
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
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        resp = MagicMock()
        resp.read.return_value = body
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    return _urlopen


def _http_error(url: str, code: int, body: str = "") -> urllib.error.HTTPError:
    fp = BytesIO(body.encode("utf-8"))
    return urllib.error.HTTPError(url, code, "error", {}, fp)


def _ok(result: str) -> dict[str, Any]:
    assert not result.startswith("error:"), result
    wrapped = json.loads(result)
    assert wrapped["success"] is True
    return wrapped["data"]


@pytest.fixture(autouse=True)
def _reset_tokens(tmp_path: Path):
    _clear_token_cache()
    with patch.object(gc, "_TOKEN_DIR", tmp_path / "google_classroom_tokens"):
        yield
    _clear_token_cache()


def test_tool_registered():
    assert "google_classroom" in registered_names()


# --- Concrete request 1: link google classroom / add google classroom integration ---


def test_link_google_classroom_login_flow_can_be_triggered():
    """login opens the OAuth flow, caches per-account Classroom tokens."""
    captured: dict[str, Any] = {}

    def fake_auth(creds, cancel_event=None):
        captured["client_id"] = creds["client_id"]
        captured["redirect"] = creds["redirect_uri"]
        assert "classroom.courses" in gc._SCOPES
        assert "classroom.coursework.students" in gc._SCOPES
        assert "classroom.rosters" in gc._SCOPES
        assert "classroom.announcements" in gc._SCOPES
        assert "classroom.profile.emails" in gc._SCOPES
        return {
            "access_token": "live-access",
            "refresh_token": "live-refresh",
            "expires_in": 3600,
            "scope": gc._SCOPES,
        }

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch.object(
        gc, "_run_auth_code_flow", side_effect=fake_auth
    ):
        result = _google_classroom(action="login", account_name="school")

    data = _ok(result)
    assert data["account"] == "school"
    assert data["status"] == "authenticated"
    assert data["has_refresh_token"] is True
    assert captured["client_id"] == _SHARED_ENV["GOOGLE_CLIENT_ID"]
    cached = gc._load_cached_tokens("school")
    assert cached is not None
    assert cached["access_token"] == "live-access"
    assert gc._token_path("school").is_file()


def test_list_accounts_empty_with_zero_accounts_never_errors():
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False):
        result = _google_classroom(action="list_accounts")
    data = _ok(result)
    assert data["accounts"] == []
    assert data["count"] == 0
    assert data["oauth_client_configured"] is True


def test_list_accounts_empty_when_credentials_missing():
    with patch.dict("os.environ", _clear_google_env(), clear=False):
        result = _google_classroom(action="list_accounts")
    data = _ok(result)
    assert data["accounts"] == []
    assert data["count"] == 0
    assert data["oauth_client_configured"] is False


# --- Concrete request 2: show me my Google Classroom courses and what's due ---


def test_show_courses_and_whats_due():
    _seed_tokens("school")

    def route(method, url, req):
        if "/v1/courses?" in url or url.endswith("/v1/courses"):
            decoded = urllib.parse.unquote(url)
            assert "courseStates=ACTIVE" in decoded or "courseStates=ACTIVE" in url
            return {
                "courses": [
                    {
                        "id": "c-hist",
                        "name": "US History",
                        "section": "Period 3",
                        "courseState": "ACTIVE",
                    },
                    {
                        "id": "c-math",
                        "name": "Algebra II",
                        "courseState": "ACTIVE",
                    },
                ]
            }
        if "/courses/c-hist/courseWork" in url:
            return {
                "courseWork": [
                    {
                        "id": "cw-essay",
                        "courseId": "c-hist",
                        "title": "Civil War essay",
                        "workType": "ASSIGNMENT",
                        "state": "PUBLISHED",
                        "maxPoints": 100,
                        "dueDate": {"year": 2026, "month": 9, "day": 1},
                        "dueTime": {"hours": 23, "minutes": 59},
                    },
                    {
                        "id": "cw-reading",
                        "courseId": "c-hist",
                        "title": "Chapter 4 reading",
                        "workType": "ASSIGNMENT",
                        "state": "PUBLISHED",
                    },
                ]
            }
        if "/courses/c-math/courseWork" in url:
            return {
                "courseWork": [
                    {
                        "id": "cw-quiz",
                        "courseId": "c-math",
                        "title": "Quadratic quiz",
                        "workType": "ASSIGNMENT",
                        "dueDate": {"year": 2026, "month": 8, "day": 25},
                        "dueTime": {"hours": 15, "minutes": 0},
                    }
                ]
            }
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _google_classroom(
            action="list_due_coursework", account_name="school"
        )

    data = _ok(result)
    assert data["course_count"] == 2
    names = {c["name"] for c in data["courses"]}
    assert "US History" in names
    assert "Algebra II" in names
    titles = [item["title"] for item in data["due_coursework"]]
    assert "Quadratic quiz" in titles
    assert "Civil War essay" in titles
    assert "Chapter 4 reading" not in titles
    quiz = next(i for i in data["due_coursework"] if i["title"] == "Quadratic quiz")
    assert quiz["due"].startswith("2026-08-25")
    assert quiz["course_name"] == "Algebra II"


def test_list_courses_and_list_coursework_separately():
    _seed_tokens("school")

    def route(method, url, req):
        path = url.split("?")[0].rstrip("/")
        if path.endswith("/courses"):
            return {
                "courses": [{"id": "c1", "name": "Biology", "courseState": "ACTIVE"}]
            }
        if path.endswith("/courses/c1/courseWork"):
            return {
                "courseWork": [
                    {
                        "id": "lab",
                        "courseId": "c1",
                        "title": "Lab report",
                        "dueDate": {"year": 2026, "month": 10, "day": 2},
                        "dueTime": {"hours": 17, "minutes": 0},
                    }
                ]
            }
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        courses = _ok(_google_classroom(action="list_courses", account_name="school"))
        work = _ok(
            _google_classroom(
                action="list_coursework",
                account_name="school",
                course_id="c1",
            )
        )

    assert courses["courses"][0]["name"] == "Biology"
    assert work["coursework"][0]["title"] == "Lab report"
    assert work["with_due_date"][0]["due"].startswith("2026-10-02")


# --- Concrete request 3: who hasn't submitted the essay in my history class ---


def test_who_hasnt_submitted_essay_in_history_class():
    _seed_tokens("school")

    def route(method, url, req):
        path = url.split("?")[0]
        if path.rstrip("/").endswith("/courses"):
            return {
                "courses": [
                    {
                        "id": "c-hist",
                        "name": "World History",
                        "section": "Period 1",
                        "courseState": "ACTIVE",
                    },
                    {
                        "id": "c-chem",
                        "name": "Chemistry",
                        "courseState": "ACTIVE",
                    },
                ]
            }
        if "/courses/c-hist/courseWork" in url and "/studentSubmissions" not in url:
            if path.rstrip("/").endswith("/courseWork"):
                return {
                    "courseWork": [
                        {
                            "id": "cw-essay",
                            "courseId": "c-hist",
                            "title": "Industrial Revolution essay",
                            "workType": "ASSIGNMENT",
                            "state": "PUBLISHED",
                        }
                    ]
                }
        if "/studentSubmissions" in url:
            return {
                "studentSubmissions": [
                    {
                        "id": "sub-ada",
                        "courseId": "c-hist",
                        "courseWorkId": "cw-essay",
                        "userId": "u-ada",
                        "state": "TURNED_IN",
                        "assignedGrade": 92,
                        "draftGrade": 92,
                    },
                    {
                        "id": "sub-leo",
                        "courseId": "c-hist",
                        "courseWorkId": "cw-essay",
                        "userId": "u-leo",
                        "state": "CREATED",
                    },
                    {
                        "id": "sub-cam",
                        "courseId": "c-hist",
                        "courseWorkId": "cw-essay",
                        "userId": "u-cam",
                        "state": "NEW",
                    },
                ]
            }
        if path.rstrip("/").endswith("/students"):
            return {
                "students": [
                    {
                        "courseId": "c-hist",
                        "userId": "u-ada",
                        "profile": {
                            "id": "u-ada",
                            "name": {"fullName": "Ada Lovelace"},
                            "emailAddress": "ada@school.edu",
                        },
                    },
                    {
                        "courseId": "c-hist",
                        "userId": "u-leo",
                        "profile": {
                            "id": "u-leo",
                            "name": {"fullName": "Leo Franklin"},
                            "emailAddress": "leo@school.edu",
                        },
                    },
                    {
                        "courseId": "c-hist",
                        "userId": "u-cam",
                        "profile": {
                            "id": "u-cam",
                            "name": {"fullName": "Cam Newton"},
                            "emailAddress": "cam@school.edu",
                        },
                    },
                ]
            }
        raise AssertionError(f"unexpected request: {method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        courses = _ok(
            _google_classroom(
                action="list_courses",
                account_name="school",
                name_contains="history",
            )
        )
        assert courses["count"] == 1
        assert courses["courses"][0]["id"] == "c-hist"

        work = _ok(
            _google_classroom(
                action="list_coursework",
                account_name="school",
                course_id="c-hist",
            )
        )
        essay = next(i for i in work["coursework"] if "essay" in i["title"].lower())

        subs = _ok(
            _google_classroom(
                action="list_submissions",
                account_name="school",
                course_id="c-hist",
                coursework_id=essay["id"],
            )
        )

    missing_names = {s["student_name"] for s in subs["not_submitted"]}
    assert "Leo Franklin" in missing_names
    assert "Cam Newton" in missing_names
    assert "Ada Lovelace" not in missing_names
    assert subs["not_submitted_count"] == 2
    assert subs["submitted_count"] == 1
    by_id = {s["student_user_id"]: s for s in subs["submissions"]}
    assert by_id["u-ada"]["state"] == "TURNED_IN"
    assert by_id["u-ada"]["assigned_grade"] == 92
    assert by_id["u-leo"]["state"] == "CREATED"
    assert by_id["u-cam"]["state"] == "NEW"


# --- Auth / inventory extras ---


def test_logout_clears_tokens():
    _seed_tokens("school")
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False):
        data = _ok(_google_classroom(action="logout", account_name="school"))
    assert data["status"] == "logged_out"
    assert gc._load_cached_tokens("school") is None


def test_delink_account_requires_account_name():
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False):
        result = _google_classroom(action="delink_account")
    assert result.startswith("error:")
    assert "account_name is required" in result


def test_delink_account_removes_tokens():
    _seed_tokens("school")
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False):
        data = _ok(
            _google_classroom(action="delink_account", account_name="school")
        )
    assert data["status"] == "delinked"
    assert gc._load_cached_tokens("school") is None
    assert not gc._token_path("school").is_file()


def test_get_profile_via_classroom_user_profiles():
    _seed_tokens("school")

    def route(method, url, req):
        if "/userProfiles/me" in url:
            return {
                "id": "u-me",
                "name": {"fullName": "Ada Lovelace", "givenName": "Ada"},
                "emailAddress": "ada@school.edu",
                "photoUrl": "https://example.com/ada.jpg",
                "verifiedTeacher": True,
            }
        raise AssertionError(f"unexpected {method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        data = _ok(_google_classroom(action="get_profile", account_name="school"))
    assert data["profile"]["id"] == "u-me"
    assert data["profile"]["name"] == "Ada Lovelace"
    assert data["profile"]["email"] == "ada@school.edu"


def test_missing_credentials_other_actions_not_authenticated():
    with patch.dict("os.environ", _clear_google_env(), clear=False):
        result = _google_classroom(action="list_courses")
    assert result.startswith("error:")
    assert "not_authenticated" in result


def test_unsigned_in_account_needs_login():
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False):
        result = _google_classroom(action="list_courses", account_name="missing")
    assert result.startswith("error:")
    assert "not_authenticated" in result
    assert "login" in result


# --- Course CRUD ---


def test_get_course():
    _seed_tokens("school")

    def route(method, url, req):
        if method == "GET" and "/courses/c1" in url:
            return {
                "id": "c1",
                "name": "Biology",
                "section": "P2",
                "courseState": "ACTIVE",
                "enrollmentCode": "abcde",
            }
        raise AssertionError(url)

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        data = _ok(
            _google_classroom(action="get_course", account_name="school", course_id="c1")
        )
    assert data["course"]["name"] == "Biology"
    assert data["course"]["enrollment_code"] == "abcde"


def test_create_course():
    _seed_tokens("school")
    captured: dict[str, Any] = {}

    def route(method, url, req):
        if method == "POST" and url.rstrip("/").endswith("/courses"):
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return {
                "id": "c-new",
                "name": captured["body"]["name"],
                "section": captured["body"].get("section"),
                "courseState": "PROVISIONED",
                "ownerId": "me",
            }
        raise AssertionError(url)

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        data = _ok(
            _google_classroom(
                action="create_course",
                account_name="school",
                name="AP Physics",
                section="P4",
            )
        )
    assert captured["body"]["ownerId"] == "me"
    assert data["course"]["id"] == "c-new"
    assert data["status"] == "created"


def test_update_and_archive_and_delete_course():
    _seed_tokens("school")
    seen: list[str] = []

    def route(method, url, req):
        seen.append(f"{method} {url}")
        if method == "PATCH":
            body = json.loads(req.data.decode("utf-8"))
            return {
                "id": "c1",
                "name": body.get("name", "Biology"),
                "courseState": body.get("courseState", "ACTIVE"),
            }
        if method == "DELETE":
            return {}
        raise AssertionError(url)

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        updated = _ok(
            _google_classroom(
                action="update_course",
                account_name="school",
                course_id="c1",
                name="Biology Honors",
            )
        )
        archived = _ok(
            _google_classroom(
                action="archive_course", account_name="school", course_id="c1"
            )
        )
        deleted = _ok(
            _google_classroom(
                action="delete_course", account_name="school", course_id="c1"
            )
        )
    assert updated["course"]["name"] == "Biology Honors"
    assert archived["course"]["course_state"] == "ARCHIVED"
    assert deleted["status"] == "deleted"


# --- Coursework extras ---


def test_get_create_update_delete_coursework():
    _seed_tokens("school")
    created_body: dict[str, Any] = {}

    def route(method, url, req):
        if method == "GET" and "/courseWork/cw1" in url:
            return {
                "id": "cw1",
                "courseId": "c1",
                "title": "Essay",
                "description": "Write 800 words",
                "workType": "ASSIGNMENT",
                "maxPoints": 100,
                "dueDate": {"year": 2026, "month": 9, "day": 15},
                "dueTime": {"hours": 23, "minutes": 59},
            }
        if method == "POST" and url.rstrip("/").endswith("/courseWork"):
            created_body.update(json.loads(req.data.decode("utf-8")))
            return {
                "id": "cw-new",
                "courseId": "c1",
                **created_body,
            }
        if method == "PATCH" and "/courseWork/cw1" in url:
            body = json.loads(req.data.decode("utf-8"))
            return {"id": "cw1", "courseId": "c1", "title": body.get("title", "Essay")}
        if method == "DELETE" and "/courseWork/cw1" in url:
            return {}
        raise AssertionError(f"{method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        got = _ok(
            _google_classroom(
                action="get_coursework",
                account_name="school",
                course_id="c1",
                coursework_id="cw1",
            )
        )
        created = _ok(
            _google_classroom(
                action="create_coursework",
                account_name="school",
                course_id="c1",
                title="New lab",
                description="Due next week",
                due_date="2026-09-20",
                due_time="17:30",
                max_points=50,
                work_type="ASSIGNMENT",
            )
        )
        updated = _ok(
            _google_classroom(
                action="update_coursework",
                account_name="school",
                course_id="c1",
                coursework_id="cw1",
                title="Essay revised",
            )
        )
        deleted = _ok(
            _google_classroom(
                action="delete_coursework",
                account_name="school",
                course_id="c1",
                coursework_id="cw1",
            )
        )

    assert got["coursework"]["title"] == "Essay"
    assert got["coursework"]["due"].startswith("2026-09-15")
    assert created_body["workType"] == "ASSIGNMENT"
    assert created_body["assignment"] == {}
    assert created_body["dueDate"] == {"year": 2026, "month": 9, "day": 20}
    assert created_body["dueTime"] == {"hours": 17, "minutes": 30}
    assert created_body["maxPoints"] == 50.0
    assert created["status"] == "created"
    assert updated["coursework"]["title"] == "Essay revised"
    assert deleted["status"] == "deleted"


# --- Submissions extras ---


def test_get_grade_return_turn_in_submission():
    _seed_tokens("school")

    def route(method, url, req):
        if "/students" in url:
            return {"students": []}
        if method == "GET" and "/studentSubmissions/s1" in url:
            return {
                "id": "s1",
                "courseId": "c1",
                "courseWorkId": "cw1",
                "userId": "u1",
                "state": "TURNED_IN",
                "draftGrade": 80,
            }
        if method == "PATCH" and "/studentSubmissions/s1" in url:
            body = json.loads(req.data.decode("utf-8"))
            decoded = urllib.parse.unquote(url)
            assert "assignedGrade" in decoded
            return {
                "id": "s1",
                "userId": "u1",
                "state": "TURNED_IN",
                "assignedGrade": body["assignedGrade"],
                "draftGrade": body["draftGrade"],
            }
        if method == "POST" and url.endswith(":return"):
            return {"id": "s1", "userId": "u1", "state": "RETURNED"}
        if method == "POST" and url.endswith(":turnIn"):
            return {"id": "s1", "userId": "u1", "state": "TURNED_IN"}
        raise AssertionError(f"{method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        got = _ok(
            _google_classroom(
                action="get_submission",
                account_name="school",
                course_id="c1",
                coursework_id="cw1",
                submission_id="s1",
            )
        )
        graded = _ok(
            _google_classroom(
                action="grade_submission",
                account_name="school",
                course_id="c1",
                coursework_id="cw1",
                submission_id="s1",
                grade=95,
            )
        )
        returned = _ok(
            _google_classroom(
                action="return_submission",
                account_name="school",
                course_id="c1",
                coursework_id="cw1",
                submission_id="s1",
            )
        )
        turned = _ok(
            _google_classroom(
                action="turn_in_submission",
                account_name="school",
                course_id="c1",
                coursework_id="cw1",
                submission_id="s1",
            )
        )
    assert got["submission"]["state"] == "TURNED_IN"
    assert graded["submission"]["assigned_grade"] == 95
    assert returned["status"] == "returned"
    assert turned["status"] == "turned_in"


def test_list_submissions_states_filter():
    _seed_tokens("school")

    def route(method, url, req):
        if "/students" in url:
            return {"students": []}
        decoded = urllib.parse.unquote(url)
        assert "states=CREATED" in decoded
        return {
            "studentSubmissions": [
                {"id": "a", "userId": "u1", "state": "CREATED"},
                {"id": "b", "userId": "u2", "state": "NEW"},
            ]
        }

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        data = _ok(
            _google_classroom(
                action="list_submissions",
                account_name="school",
                course_id="c1",
                coursework_id="cw1",
                states="CREATED,NEW",
            )
        )
    assert {s["state"] for s in data["submissions"]} == {"CREATED", "NEW"}


# --- Roster ---


def test_list_students_and_teachers():
    _seed_tokens("school")

    def route(method, url, req):
        if url.split("?")[0].rstrip("/").endswith("/students"):
            return {
                "students": [
                    {
                        "userId": "s1",
                        "profile": {
                            "id": "s1",
                            "name": {"fullName": "Student One"},
                            "emailAddress": "s1@school.edu",
                        },
                    }
                ]
            }
        if url.split("?")[0].rstrip("/").endswith("/teachers"):
            return {
                "teachers": [
                    {
                        "userId": "t1",
                        "profile": {
                            "id": "t1",
                            "name": {"fullName": "Teacher One"},
                            "emailAddress": "t1@school.edu",
                        },
                    }
                ]
            }
        raise AssertionError(url)

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        students = _ok(
            _google_classroom(
                action="list_students", account_name="school", course_id="c1"
            )
        )
        teachers = _ok(
            _google_classroom(
                action="list_teachers", account_name="school", course_id="c1"
            )
        )
    assert students["students"][0]["name"] == "Student One"
    assert students["students"][0]["email"] == "s1@school.edu"
    assert teachers["teachers"][0]["name"] == "Teacher One"


# --- Announcements ---


def test_announcements_list_get_create_update_delete():
    _seed_tokens("school")

    def route(method, url, req):
        if method == "GET" and url.split("?")[0].rstrip("/").endswith("/announcements"):
            return {
                "announcements": [
                    {
                        "id": "a1",
                        "courseId": "c1",
                        "text": "Quiz tomorrow",
                        "state": "PUBLISHED",
                    }
                ]
            }
        if method == "GET" and "/announcements/a1" in url:
            return {
                "id": "a1",
                "courseId": "c1",
                "text": "Quiz tomorrow",
                "state": "PUBLISHED",
            }
        if method == "POST" and url.rstrip("/").endswith("/announcements"):
            body = json.loads(req.data.decode("utf-8"))
            return {
                "id": "a-new",
                "courseId": "c1",
                "text": body["text"],
                "state": body["state"],
            }
        if method == "PATCH" and "/announcements/a1" in url:
            body = json.loads(req.data.decode("utf-8"))
            return {"id": "a1", "courseId": "c1", "text": body["text"]}
        if method == "DELETE" and "/announcements/a1" in url:
            return {}
        raise AssertionError(f"{method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        listed = _ok(
            _google_classroom(
                action="list_announcements", account_name="school", course_id="c1"
            )
        )
        got = _ok(
            _google_classroom(
                action="get_announcement",
                account_name="school",
                course_id="c1",
                announcement_id="a1",
            )
        )
        created = _ok(
            _google_classroom(
                action="create_announcement",
                account_name="school",
                course_id="c1",
                text="Field trip Friday",
            )
        )
        updated = _ok(
            _google_classroom(
                action="update_announcement",
                account_name="school",
                course_id="c1",
                announcement_id="a1",
                text="Quiz moved to Wednesday",
            )
        )
        deleted = _ok(
            _google_classroom(
                action="delete_announcement",
                account_name="school",
                course_id="c1",
                announcement_id="a1",
            )
        )
    assert listed["announcements"][0]["text"] == "Quiz tomorrow"
    assert got["announcement"]["id"] == "a1"
    assert created["announcement"]["text"] == "Field trip Friday"
    assert updated["announcement"]["text"] == "Quiz moved to Wednesday"
    assert deleted["status"] == "deleted"


# --- Materials & topics ---


def test_materials_and_topics():
    _seed_tokens("school")

    def route(method, url, req):
        path = url.split("?")[0]
        if method == "GET" and path.rstrip("/").endswith("/courseWorkMaterials"):
            return {
                "courseWorkMaterial": [
                    {"id": "m1", "courseId": "c1", "title": "Syllabus"}
                ]
            }
        if method == "GET" and "/courseWorkMaterials/m1" in url:
            return {"id": "m1", "courseId": "c1", "title": "Syllabus"}
        if method == "POST" and path.rstrip("/").endswith("/courseWorkMaterials"):
            body = json.loads(req.data.decode("utf-8"))
            return {"id": "m-new", "courseId": "c1", "title": body["title"]}
        if method == "DELETE" and "/courseWorkMaterials/m1" in url:
            return {}
        if method == "GET" and path.rstrip("/").endswith("/topics"):
            return {"topic": [{"topicId": "t1", "name": "Unit 1", "courseId": "c1"}]}
        if method == "POST" and path.rstrip("/").endswith("/topics"):
            body = json.loads(req.data.decode("utf-8"))
            return {"topicId": "t-new", "name": body["name"], "courseId": "c1"}
        if method == "DELETE" and "/topics/t1" in url:
            return {}
        raise AssertionError(f"{method} {url}")

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        mats = _ok(
            _google_classroom(
                action="list_materials", account_name="school", course_id="c1"
            )
        )
        got_m = _ok(
            _google_classroom(
                action="get_material",
                account_name="school",
                course_id="c1",
                material_id="m1",
            )
        )
        created_m = _ok(
            _google_classroom(
                action="create_material",
                account_name="school",
                course_id="c1",
                title="Week 2 slides",
            )
        )
        deleted_m = _ok(
            _google_classroom(
                action="delete_material",
                account_name="school",
                course_id="c1",
                material_id="m1",
            )
        )
        topics = _ok(
            _google_classroom(
                action="list_topics", account_name="school", course_id="c1"
            )
        )
        created_t = _ok(
            _google_classroom(
                action="create_topic",
                account_name="school",
                course_id="c1",
                name="Unit 2",
            )
        )
        deleted_t = _ok(
            _google_classroom(
                action="delete_topic",
                account_name="school",
                course_id="c1",
                topic_id="t1",
            )
        )
    assert mats["materials"][0]["title"] == "Syllabus"
    assert got_m["material"]["id"] == "m1"
    assert created_m["material"]["title"] == "Week 2 slides"
    assert deleted_m["status"] == "deleted"
    assert topics["topics"][0]["name"] == "Unit 1"
    assert created_t["topic"]["name"] == "Unit 2"
    assert deleted_t["status"] == "deleted"


def test_pagination_follows_next_page_token():
    _seed_tokens("school")
    pages: list[str] = []

    def route(method, url, req):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        pages.append(qs.get("pageToken", ["first"])[0])
        if "pageToken" not in qs:
            return {
                "courses": [{"id": "c1", "name": "One", "courseState": "ACTIVE"}],
                "nextPageToken": "p2",
            }
        return {
            "courses": [{"id": "c2", "name": "Two", "courseState": "ACTIVE"}],
        }

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        data = _ok(
            _google_classroom(
                action="list_courses",
                account_name="school",
                course_state="ALL",
                limit=10,
            )
        )
    assert [c["name"] for c in data["courses"]] == ["One", "Two"]
    assert "p2" in pages


def test_http_401_returns_login_message():
    _seed_tokens("school")

    def route(method, url, req):
        raise _http_error(url, 401, '{"error":"invalid_token"}')

    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False), patch(
        "urllib.request.urlopen", _mock_urlopen(route)
    ):
        result = _google_classroom(action="list_courses", account_name="school")
    assert result.startswith("error:")
    assert "not_authenticated" in result
    assert "login" in result


def test_invalid_action():
    result = _google_classroom(action="explode")
    assert result.startswith("error:")
    assert "invalid action" in result


def test_create_coursework_requires_title():
    _seed_tokens("school")
    with patch.dict("os.environ", {**_clear_google_env(), **_SHARED_ENV}, clear=False):
        result = _google_classroom(
            action="create_coursework", account_name="school", course_id="c1"
        )
    assert result.startswith("error:")
    assert "title is required" in result


def test_login_authorize_url_includes_classroom_scopes():
    verifier, challenge = gc._pkce_pair()
    url = gc._build_authorize_url(
        {
            "client_id": "cid",
            "client_secret": "sec",
            "redirect_uri": "http://localhost:8080/callback",
        },
        state="abc",
        code_challenge=challenge,
    )
    parsed = urllib.parse.urlparse(url)
    qs = urllib.parse.parse_qs(parsed.query)
    assert parsed.path.endswith("/auth")
    scopes = qs["scope"][0]
    assert "classroom.courses" in scopes
    assert "classroom.coursework.students" in scopes
    assert qs["access_type"] == ["offline"]
    assert verifier  # pair produced a verifier
