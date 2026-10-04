"""Multi-account Google Classroom via OAuth 2.0 delegated auth.

Uses the same OAuth client as google_integration (GOOGLE_CLIENT_ID /
GOOGLE_CLIENT_SECRET), with a separate token cache so Classroom scopes do
not clash with Gmail/Calendar tokens:

    ~/.aanya/google_classroom_tokens/<account>.json
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import mimetypes
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .base import Tool
from .. import credentials
from .registry import register
from .google_integration import (
    _auto_headless,
    _complete_headless_login,
    _delete_pending_auth,
    _ensure_port_free,
    _list_pending_auth_accounts,
    _open_authorize_url,
    _start_headless_login,
)

_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_CLASSROOM_BASE = "https://classroom.googleapis.com/v1"

_SCOPES = " ".join(
    [
        "https://www.googleapis.com/auth/classroom.courses",
        "https://www.googleapis.com/auth/classroom.coursework.me",
        "https://www.googleapis.com/auth/classroom.coursework.students",
        "https://www.googleapis.com/auth/classroom.rosters",
        "https://www.googleapis.com/auth/classroom.announcements",
        "https://www.googleapis.com/auth/classroom.profile.emails",
        "https://www.googleapis.com/auth/classroom.courseworkmaterials",
        "https://www.googleapis.com/auth/classroom.topics",
        "https://www.googleapis.com/auth/drive.file",
    ]
)

_DEFAULT_REDIRECT_URI = "http://localhost:8080/callback"
_AUTH_TIMEOUT_SECONDS = 300
_TOKEN_DIR = credentials.UserDataDir("google_classroom_tokens")  # ~/.aanya/google_classroom_tokens for the owner; per-user in production

_VALID_ACTIONS = frozenset(
    {
        "list_accounts",
        "login",
        "logout",
        "delink_account",
        "start_headless_login",
        "complete_headless_login",
        "get_profile",
        "list_courses",
        "get_course",
        "create_course",
        "update_course",
        "delete_course",
        "archive_course",
        "list_coursework",
        "get_coursework",
        "create_coursework",
        "update_coursework",
        "delete_coursework",
        "list_due_coursework",
        "list_submissions",
        "get_submission",
        "grade_submission",
        "return_submission",
        "turn_in_submission",
        "attach_submission_file",
        "list_students",
        "list_teachers",
        "list_announcements",
        "get_announcement",
        "create_announcement",
        "update_announcement",
        "delete_announcement",
        "list_materials",
        "get_material",
        "create_material",
        "delete_material",
        "list_topics",
        "create_topic",
        "delete_topic",
    }
)

_NOT_SUBMITTED_STATES = frozenset({"NEW", "CREATED"})
_SUBMITTED_STATES = frozenset({"TURNED_IN", "RETURNED"})

_token_cache: dict[str, dict[str, Any]] = credentials.UserScopedCache()  # per-user in production


def _clear_token_cache() -> None:
    """Test helper — wipe in-memory tokens between cases."""
    _token_cache.clear()


def _load_credentials() -> dict[str, str] | str:
    client_id = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
    if not (client_id and client_secret):
        return (
            "error: not_authenticated: Google Classroom OAuth client is not "
            "configured. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in the "
            "environment, then call action='login'."
        )
    redirect = (
        os.environ.get("GOOGLE_REDIRECT_URI", "").strip() or _DEFAULT_REDIRECT_URI
    )
    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect,
    }


def _discover_logged_in_accounts() -> list[str]:
    names: set[str] = set(_token_cache.keys())
    try:
        if _TOKEN_DIR.is_dir():
            for path in _TOKEN_DIR.glob("*.json"):
                if path.name.startswith("pending_"):
                    continue
                names.add(path.stem.lower())
    except OSError:
        pass
    return sorted(names)


def _resolve_account_name(account_name: str | None) -> str:
    if account_name is not None and str(account_name).strip():
        return str(account_name).strip().lower()
    logged_in = _discover_logged_in_accounts()
    return logged_in[0] if logged_in else "default"


def _token_path(account_name: str) -> Path:
    return _TOKEN_DIR / f"{account_name.lower()}.json"


def _load_cached_tokens(account_name: str) -> dict[str, Any] | None:
    if account_name in _token_cache:
        return _token_cache[account_name]
    path = _token_path(account_name)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not data.get("access_token"):
        return None
    _token_cache[account_name] = data
    return data


def _persist_tokens(account_name: str, entry: dict[str, Any]) -> None:
    _token_cache[account_name] = entry
    path = _token_path(account_name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entry, indent=2), encoding="utf-8")
        os.chmod(path, 0o600)
    except OSError:
        pass


def _delete_cached_tokens(account_name: str) -> None:
    _token_cache.pop(account_name, None)
    path = _token_path(account_name)
    try:
        if path.is_file():
            path.unlink()
    except OSError:
        pass


def _http_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    form: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    raw_body: bytes | None = None,
    raw_content_type: str | None = None,
    timeout: float = 30,
) -> Any:
    body: bytes | None = None
    req_headers = dict(headers or {})
    if json_body is not None:
        body = json.dumps(json_body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    elif form is not None:
        body = urllib.parse.urlencode(form).encode("utf-8")
        req_headers.setdefault(
            "Content-Type", "application/x-www-form-urlencoded"
        )
    elif raw_body is not None:
        body = raw_body
        if raw_content_type:
            req_headers["Content-Type"] = raw_content_type

    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"HTTP {exc.code}: {detail or exc.reason}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"request failed: {exc.reason}") from exc

    if not raw.strip():
        return {}
    return json.loads(raw)


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _build_authorize_url(
    creds: dict[str, str], *, state: str, code_challenge: str
) -> str:
    params = {
        "client_id": creds["client_id"],
        "response_type": "code",
        "redirect_uri": creds["redirect_uri"],
        "scope": _SCOPES,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "consent select_account",
        "include_granted_scopes": "true",
    }
    return _AUTHORIZE_URL + "?" + urllib.parse.urlencode(params)


def _exchange_code(
    creds: dict[str, str], *, code: str, code_verifier: str
) -> dict[str, Any]:
    form: dict[str, str] = {
        "grant_type": "authorization_code",
        "client_id": creds["client_id"],
        "client_secret": creds["client_secret"],
        "code": code,
        "redirect_uri": creds["redirect_uri"],
        "code_verifier": code_verifier,
    }
    data = _http_json("POST", _TOKEN_URL, form=form)
    if "access_token" not in data:
        raise RuntimeError(
            f"authentication error: token response missing access_token: {data}"
        )
    return data


def _request_refresh_token(
    creds: dict[str, str], refresh_token: str
) -> dict[str, Any]:
    form: dict[str, str] = {
        "grant_type": "refresh_token",
        "client_id": creds["client_id"],
        "client_secret": creds["client_secret"],
        "refresh_token": refresh_token,
    }
    data = _http_json("POST", _TOKEN_URL, form=form)
    if "access_token" not in data:
        raise RuntimeError(
            f"authentication error: refresh response missing access_token: {data}"
        )
    return data


def _store_token(account_name: str, token_payload: dict[str, Any]) -> str:
    expires_in = int(token_payload.get("expires_in", 3600))
    entry: dict[str, Any] = {
        "access_token": token_payload["access_token"],
        "expires_at": time.time() + max(expires_in - 60, 0),
    }
    if token_payload.get("refresh_token"):
        entry["refresh_token"] = token_payload["refresh_token"]
    else:
        prior = _load_cached_tokens(account_name) or {}
        if prior.get("refresh_token"):
            entry["refresh_token"] = prior["refresh_token"]
    if token_payload.get("scope"):
        entry["scope"] = token_payload["scope"]
    email = token_payload.get("email")
    if not (isinstance(email, str) and email.strip()):
        email = (_load_cached_tokens(account_name) or {}).get("email")
    if isinstance(email, str) and email.strip():
        entry["email"] = email.strip()
    _persist_tokens(account_name, entry)
    return entry["access_token"]


def _parse_redirect_uri(redirect_uri: str) -> tuple[str, int, str]:
    parsed = urlparse(redirect_uri)
    host = parsed.hostname or "localhost"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    return host, port, path


class _AuthCallbackHandler(http.server.BaseHTTPRequestHandler):
    expected_path: str = "/callback"
    expected_state: str = ""
    result: dict[str, str] | None = None
    done_event: threading.Event | None = None

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        return

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path != self.expected_path:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Not found")
            return

        qs = urllib.parse.parse_qs(parsed.query)
        state = (qs.get("state") or [""])[0]
        if self.expected_state and state != self.expected_state:
            self._respond_html(
                400,
                "Login failed",
                "Invalid state parameter. You can close this window.",
            )
            if self.done_event:
                type(self).result = {
                    "error": "invalid_state",
                    "error_description": "OAuth state mismatch",
                }
                self.done_event.set()
            return

        if "error" in qs:
            err = (qs.get("error") or ["unknown"])[0]
            desc = (qs.get("error_description") or [""])[0]
            self._respond_html(
                400,
                "Login failed",
                f"{err}: {desc}".strip(": ") + ". You can close this window.",
            )
            if self.done_event:
                type(self).result = {"error": err, "error_description": desc}
                self.done_event.set()
            return

        code = (qs.get("code") or [""])[0]
        if not code:
            self._respond_html(
                400,
                "Login failed",
                "No authorization code received. You can close this window.",
            )
            if self.done_event:
                type(self).result = {
                    "error": "missing_code",
                    "error_description": "No authorization code in callback",
                }
                self.done_event.set()
            return

        self._respond_html(
            200,
            "Login successful",
            "You can close this window and return to aanya.",
        )
        if self.done_event:
            type(self).result = {"code": code}
            self.done_event.set()

    def _respond_html(self, status: int, title: str, body: str) -> None:
        html = (
            f"<!DOCTYPE html><html><head><title>{title}</title></head>"
            f"<body><h1>{title}</h1><p>{body}</p></body></html>"
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)


def _serve_until_done(
    server: http.server.HTTPServer, done: threading.Event
) -> None:
    while not done.is_set():
        server.handle_request()


class _Cancelled(Exception):
    """Login wait was cancelled via cancel_event."""


def _run_auth_code_flow(
    creds: dict[str, str],
    *,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    host, port, path = _parse_redirect_uri(creds["redirect_uri"])
    bind_host = "127.0.0.1" if host in ("localhost", "127.0.0.1") else host

    state = secrets.token_urlsafe(24)
    verifier, challenge = _pkce_pair()
    authorize_url = _build_authorize_url(
        creds, state=state, code_challenge=challenge
    )

    done = threading.Event()
    _AuthCallbackHandler.expected_path = path
    _AuthCallbackHandler.expected_state = state
    _AuthCallbackHandler.result = None
    _AuthCallbackHandler.done_event = done

    _ensure_port_free(port)

    try:
        server = http.server.HTTPServer((bind_host, port), _AuthCallbackHandler)
    except OSError as exc:
        raise RuntimeError(
            f"could not start OAuth callback server on {bind_host}:{port}: {exc}. "
            "Set GOOGLE_REDIRECT_URI to a free localhost port, or "
            "stop whatever is already listening there."
        ) from exc

    server.timeout = 1.0
    thread = threading.Thread(
        target=_serve_until_done, args=(server, done), daemon=True
    )
    thread.start()

    try:
        _open_authorize_url(authorize_url)

        deadline = time.monotonic() + _AUTH_TIMEOUT_SECONDS
        while not done.is_set():
            if cancel_event is not None and cancel_event.is_set():
                raise _Cancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(
                    f"login timed out after {_AUTH_TIMEOUT_SECONDS}s waiting for the "
                    "browser callback. Open this URL and sign in, then retry: "
                    f"{authorize_url}"
                )
            done.wait(timeout=min(0.25, remaining))

        result = _AuthCallbackHandler.result or {}
        if result.get("error"):
            desc = result.get("error_description") or result["error"]
            raise RuntimeError(f"login failed: {desc}")

        code = result.get("code")
        if not code:
            raise RuntimeError("login failed: no authorization code received")

        return _exchange_code(creds, code=code, code_verifier=verifier)
    finally:
        done.set()
        thread.join(timeout=3)
        try:
            server.server_close()
        except Exception:  # noqa: BLE001
            pass


def _login(
    account_name: str,
    creds: dict[str, str],
    *,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    payload = _run_auth_code_flow(creds, cancel_event=cancel_event)
    _store_token(account_name, payload)
    return {
        "account": account_name,
        "status": "authenticated",
        "message": (
            f"Signed in to Google Classroom account '{account_name}'. "
            "Tokens cached under ~/.aanya/google_classroom_tokens/; "
            "they will refresh automatically."
        ),
        "has_refresh_token": bool(
            (_load_cached_tokens(account_name) or {}).get("refresh_token")
        ),
    }


def _logout(account_name: str) -> dict[str, Any]:
    _delete_cached_tokens(account_name)
    _delete_pending_auth(_TOKEN_DIR, account_name)
    return {
        "account": account_name,
        "status": "logged_out",
        "message": f"Cleared cached Classroom tokens for '{account_name}'.",
    }


def _delink_account(account_name: str) -> dict[str, Any]:
    path = _token_path(account_name)
    had_file = path.is_file()
    had_cache = account_name in _token_cache
    _delete_cached_tokens(account_name)
    _delete_pending_auth(_TOKEN_DIR, account_name)
    return {
        "account": account_name,
        "status": "delinked",
        "message": (
            f"Account '{account_name}' has been delinked. "
            "Cached Classroom tokens for this account have been removed."
        ),
        "token_file_removed": had_file,
        "cache_cleared": had_cache or had_file,
    }


def _get_access_token(
    account_name: str,
    creds: dict[str, str],
    *,
    interactive: bool = True,
    cancel_event: threading.Event | None = None,
) -> str:
    cached = _load_cached_tokens(account_name)
    now = time.time()
    if cached and cached.get("access_token") and cached.get("expires_at", 0) > now:
        return cached["access_token"]

    if cached and cached.get("refresh_token"):
        try:
            payload = _request_refresh_token(creds, cached["refresh_token"])
            return _store_token(account_name, payload)
        except RuntimeError:
            _delete_cached_tokens(account_name)

    if not interactive:
        raise RuntimeError(
            f"not_authenticated: Google Classroom account '{account_name}' has no "
            "valid cached sign-in yet. To fix this, call THIS tool yourself with "
            f"action='login' and account_name='{account_name}' — that opens a "
            "browser for the user to sign in once — then retry the original "
            "request. Do not ask the user to run anything."
        )

    if _auto_headless():
        raise RuntimeError(
            f"not_authenticated: Google Classroom account '{account_name}' has no "
            "valid cached sign-in and this machine is headless — call THIS tool "
            f"yourself with action='start_headless_login' and account_name="
            f"'{account_name}', show the returned auth_url to the user, and when "
            "they paste back the redirect URL call action='complete_headless_login' "
            "with callback=<the pasted URL>. Do not open a browser here."
        )

    payload = _run_auth_code_flow(creds, cancel_event=cancel_event)
    return _store_token(account_name, payload)


def _invalidate_access_token(account_name: str) -> None:
    cached = _load_cached_tokens(account_name)
    if not cached:
        return
    cached = dict(cached)
    cached.pop("access_token", None)
    cached["expires_at"] = 0
    _persist_tokens(account_name, cached)


def _classroom_request(
    account_name: str,
    creds: dict[str, str],
    method: str,
    url: str,
    *,
    query: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    _retried: bool = False,
) -> Any:
    token = _get_access_token(account_name, creds, interactive=False)
    full_url = url
    if query:
        # Preserve repeated keys (courseStates, states) encoded by the caller.
        sep = "&" if "?" in full_url else "?"
        full_url = f"{full_url}{sep}{urllib.parse.urlencode(query)}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }

    try:
        return _http_json(
            method, full_url, headers=headers, json_body=json_body
        )
    except RuntimeError as exc:
        msg = str(exc)
        if (msg.startswith("HTTP 401") or msg.startswith("HTTP 403")) and not _retried:
            _invalidate_access_token(account_name)
            try:
                return _classroom_request(
                    account_name,
                    creds,
                    method,
                    url,
                    query=query,
                    json_body=json_body,
                    _retried=True,
                )
            except RuntimeError as retry_exc:
                retry_msg = str(retry_exc)
                if retry_msg.startswith("HTTP 401") or "not_authenticated" in retry_msg:
                    raise RuntimeError(
                        f"not_authenticated: Classroom API returned 401 for "
                        f"account '{account_name}'. Call action='login' with "
                        f"account_name='{account_name}' to open a browser and "
                        "re-authorize, then retry."
                    ) from retry_exc
                raise
        if msg.startswith("HTTP 401"):
            raise RuntimeError(
                f"not_authenticated: Classroom API returned 401 for account "
                f"'{account_name}'. Call action='login' with "
                f"account_name='{account_name}' to open a browser and "
                "re-authorize, then retry."
            ) from exc
        raise


def _paginate(
    account_name: str,
    creds: dict[str, str],
    url: str,
    items_key: str,
    *,
    query: dict[str, str] | None = None,
    limit: int = 50,
    page_size: int = 100,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    page_token = None
    base_query = dict(query or {})
    while len(collected) < limit:
        q = dict(base_query)
        q["pageSize"] = str(min(page_size, max(1, limit - len(collected))))
        if page_token:
            q["pageToken"] = page_token
        data = _classroom_request(account_name, creds, "GET", url, query=q)
        if not isinstance(data, dict):
            break
        items = data.get(items_key) or []
        collected.extend(items)
        page_token = data.get("nextPageToken")
        if not page_token:
            break
    return collected[:limit]


def _normalize_limit(limit: Any, default: int = 50, maximum: int = 200) -> int:
    if limit is None or limit == "":
        return default
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return default
    return max(1, min(value, maximum))


def _need(value: Any, name: str) -> str:
    text = "" if value is None else str(value).strip()
    if not text:
        raise RuntimeError(f"error: {name} is required for this action")
    return text


def _as_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        raise RuntimeError(f"error: expected a number, got {value!r}") from None


def _is_authenticated(cached: dict[str, Any] | None) -> bool:
    if not cached:
        return False
    return bool(
        (cached.get("expires_at", 0) > time.time() and cached.get("access_token"))
        or cached.get("refresh_token")
    )


# One list_accounts call shares this budget across every live profile read.
_LIST_IDENTITY_BUDGET_S = 2.0
_LIST_IDENTITY_REQUEST_S = 3.0


def _persist_account_email(account_name: str, email: str | None) -> None:
    if not isinstance(email, str) or not email.strip():
        return
    cached = _load_cached_tokens(account_name)
    if not isinstance(cached, dict):
        return
    entry = dict(cached)
    entry["email"] = email.strip()
    _persist_tokens(account_name, entry)


def _cached_account_email(cached: dict[str, Any] | None) -> str | None:
    if not isinstance(cached, dict):
        return None
    email = cached.get("email")
    if isinstance(email, str) and email.strip():
        return email.strip()
    return None


def _lookup_account_email(
    name: str,
    creds: dict[str, str],
    cached: dict[str, Any] | None,
    deadline: float,
) -> str | None:
    """Cached address, else one non-interactive userProfiles/me read.

    Same endpoint as ``_get_profile``, but budgeted and never interactive.
    """
    email = _cached_account_email(cached)
    if email:
        return email
    # Only an already-valid access token is used for this read. A token refresh
    # can outlive the whole connector probe budget, and refreshing is the job of
    # a real API call, not of a status check — so never refresh from here.
    if not (
        isinstance(cached, dict)
        and cached.get("access_token")
        and cached.get("expires_at", 0) > time.time()
    ):
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    timeout = min(_LIST_IDENTITY_REQUEST_S, remaining)
    try:
        token = _get_access_token(name, creds, interactive=False)
        data = _http_json(
            "GET",
            f"{_CLASSROOM_BASE}/userProfiles/me",
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        )
    except Exception:  # noqa: BLE001 — a status probe must not raise
        return None
    if not isinstance(data, dict):
        return None
    live = data.get("emailAddress")
    if not isinstance(live, str) or not live.strip():
        return None
    _persist_account_email(name, live)
    return live.strip()


def _list_accounts(creds: dict[str, str] | None) -> dict[str, Any]:
    if creds is None:
        return {
            "count": 0,
            "accounts": [],
            "oauth_client_configured": False,
            "message": (
                "Google OAuth client not configured. Set GOOGLE_CLIENT_ID and "
                "GOOGLE_CLIENT_SECRET in the environment, then login with an "
                "account_name (e.g. 'school' or 'work')."
            ),
        }

    accounts = []
    deadline = time.monotonic() + _LIST_IDENTITY_BUDGET_S
    for name in _discover_logged_in_accounts():
        cached = _load_cached_tokens(name)
        try:
            email = _lookup_account_email(name, creds, cached, deadline)
        except Exception:  # noqa: BLE001 — listing must never raise
            email = None
        accounts.append(
            {
                "account_name": name,
                "authenticated": _is_authenticated(cached),
                "redirect_uri": creds["redirect_uri"],
                "email": email,
            }
        )
    result: dict[str, Any] = {
        "count": len(accounts),
        "accounts": accounts,
        "oauth_client_configured": True,
    }
    if not accounts:
        result["message"] = (
            "No Google Classroom accounts signed in yet. Call login with an "
            "account_name (e.g. 'school' or 'work') to sign in — the same "
            "GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET pair is used for every "
            "account. Tokens are stored separately from Gmail/Calendar."
        )
    return result


def _ok(data: dict[str, Any]) -> str:
    return json.dumps({"success": True, "data": data}, indent=2, default=str)


def _profile_name(profile: dict[str, Any] | None) -> str | None:
    if not profile:
        return None
    name = profile.get("name") or {}
    if isinstance(name, dict):
        return name.get("fullName") or name.get("givenName")
    if isinstance(name, str):
        return name
    return profile.get("emailAddress")


def _format_due(item: dict[str, Any]) -> str | None:
    due_date = item.get("dueDate") or {}
    if not due_date:
        return None
    year = due_date.get("year")
    month = due_date.get("month")
    day = due_date.get("day")
    if not (year and month and day):
        return None
    stamp = f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
    due_time = item.get("dueTime") or {}
    hours = due_time.get("hours")
    minutes = due_time.get("minutes")
    if hours is not None:
        stamp += f" {int(hours):02d}:{int(minutes or 0):02d}"
    return stamp


def _due_sort_key(item: dict[str, Any]) -> tuple[int, int, int, int, int]:
    d = item.get("dueDate") or {}
    t = item.get("dueTime") or {}
    return (
        int(d.get("year") or 9999),
        int(d.get("month") or 12),
        int(d.get("day") or 31),
        int(t.get("hours") or 23),
        int(t.get("minutes") or 59),
    )


def _parse_due_date(due_date: str) -> dict[str, int]:
    raw = due_date.strip()
    try:
        parsed = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError as exc:
        raise RuntimeError(
            "error: due_date must be YYYY-MM-DD (e.g. 2026-09-15)"
        ) from exc
    return {"year": parsed.year, "month": parsed.month, "day": parsed.day}


def _parse_due_time(due_time: str) -> dict[str, int]:
    raw = due_time.strip()
    try:
        parsed = datetime.strptime(raw, "%H:%M")
    except ValueError as exc:
        raise RuntimeError(
            "error: due_time must be HH:MM 24-hour (e.g. 23:59)"
        ) from exc
    return {"hours": parsed.hour, "minutes": parsed.minute}


def _summarize_course(course: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": course.get("id"),
        "name": course.get("name"),
        "section": course.get("section"),
        "description": course.get("descriptionHeading") or course.get("description"),
        "room": course.get("room"),
        "course_state": course.get("courseState"),
        "enrollment_code": course.get("enrollmentCode"),
        "owner_id": course.get("ownerId"),
        "alternate_link": course.get("alternateLink"),
        "update_time": course.get("updateTime"),
    }


def _summarize_coursework(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "course_id": item.get("courseId"),
        "title": item.get("title"),
        "description": item.get("description"),
        "state": item.get("state"),
        "work_type": item.get("workType"),
        "max_points": item.get("maxPoints"),
        "due": _format_due(item),
        "alternate_link": item.get("alternateLink"),
        "topic_id": item.get("topicId"),
        "creation_time": item.get("creationTime"),
        "update_time": item.get("updateTime"),
    }


def _summarize_submission(
    item: dict[str, Any],
    *,
    students: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    user_id = item.get("userId")
    student = (students or {}).get(user_id or "")
    state = item.get("state")
    return {
        "id": item.get("id"),
        "course_id": item.get("courseId"),
        "coursework_id": item.get("courseWorkId"),
        "student_user_id": user_id,
        "student_name": (student or {}).get("name"),
        "student_email": (student or {}).get("email"),
        "state": state,
        "late": item.get("late"),
        "draft_grade": item.get("draftGrade"),
        "assigned_grade": item.get("assignedGrade"),
        "turned_in": state in _SUBMITTED_STATES,
        "update_time": item.get("updateTime"),
    }


def _summarize_person(entry: dict[str, Any]) -> dict[str, Any]:
    profile = entry.get("profile") or {}
    return {
        "user_id": entry.get("userId") or profile.get("id"),
        "name": _profile_name(profile),
        "email": profile.get("emailAddress"),
        "course_id": entry.get("courseId"),
    }


def _summarize_announcement(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "course_id": item.get("courseId"),
        "text": item.get("text"),
        "state": item.get("state"),
        "creation_time": item.get("creationTime"),
        "update_time": item.get("updateTime"),
        "alternate_link": item.get("alternateLink"),
        "creator_user_id": item.get("creatorUserId"),
    }


def _summarize_material(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "course_id": item.get("courseId"),
        "title": item.get("title"),
        "description": item.get("description"),
        "state": item.get("state"),
        "alternate_link": item.get("alternateLink"),
        "creation_time": item.get("creationTime"),
        "topic_id": item.get("topicId"),
    }


def _student_map(
    account_name: str, creds: dict[str, str], course_id: str
) -> dict[str, dict[str, Any]]:
    try:
        rows = _paginate(
            account_name,
            creds,
            f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}/students",
            "students",
            limit=500,
        )
    except RuntimeError:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        person = _summarize_person(row)
        uid = person.get("user_id")
        if uid:
            out[str(uid)] = person
    return out


def _get_profile(account_name: str, creds: dict[str, str]) -> dict[str, Any]:
    data = _classroom_request(
        account_name,
        creds,
        "GET",
        f"{_CLASSROOM_BASE}/userProfiles/me",
    )
    profile = data if isinstance(data, dict) else {}
    return {
        "account": account_name,
        "profile": {
            "id": profile.get("id"),
            "name": _profile_name(profile),
            "email": profile.get("emailAddress"),
            "photo_url": profile.get("photoUrl"),
            "verified_teacher": profile.get("verifiedTeacher"),
        },
    }


def _list_courses(
    account_name: str,
    creds: dict[str, str],
    *,
    course_state: str | None,
    name_contains: str | None,
    student_id: str | None,
    limit: int,
) -> dict[str, Any]:
    query: dict[str, str] = {}
    state_filter = (course_state or "ACTIVE").strip().upper()
    if state_filter and state_filter != "ALL":
        # Classroom accepts repeated courseStates; a single value is enough here.
        query["courseStates"] = state_filter
    if student_id and str(student_id).strip():
        query["studentId"] = str(student_id).strip()

    courses = _paginate(
        account_name,
        creds,
        f"{_CLASSROOM_BASE}/courses",
        "courses",
        query=query or None,
        limit=limit,
    )
    needle = (name_contains or "").strip().lower()
    if needle:
        courses = [
            c
            for c in courses
            if needle in (c.get("name") or "").lower()
            or needle in (c.get("section") or "").lower()
            or needle in (c.get("descriptionHeading") or "").lower()
        ]
    summaries = [_summarize_course(c) for c in courses]
    return {
        "account": account_name,
        "course_state": state_filter or "ALL",
        "name_contains": name_contains,
        "count": len(summaries),
        "courses": summaries,
    }


def _get_course(
    account_name: str, creds: dict[str, str], course_id: str
) -> dict[str, Any]:
    data = _classroom_request(
        account_name,
        creds,
        "GET",
        f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}",
    )
    return {"account": account_name, "course": _summarize_course(data)}


def _create_course(
    account_name: str,
    creds: dict[str, str],
    *,
    name: str,
    section: str | None,
    description: str | None,
    room: str | None,
    course_state: str | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"name": name, "ownerId": "me"}
    if section:
        body["section"] = section
    if description:
        body["descriptionHeading"] = description
        body["description"] = description
    if room:
        body["room"] = room
    if course_state:
        body["courseState"] = course_state.strip().upper()
    data = _classroom_request(
        account_name, creds, "POST", f"{_CLASSROOM_BASE}/courses", json_body=body
    )
    return {
        "account": account_name,
        "status": "created",
        "course": _summarize_course(data),
    }


def _patch_course(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    *,
    name: str | None,
    section: str | None,
    description: str | None,
    room: str | None,
    course_state: str | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {}
    mask: list[str] = []
    if name:
        body["name"] = name
        mask.append("name")
    if section is not None:
        body["section"] = section
        mask.append("section")
    if description is not None:
        body["description"] = description
        body["descriptionHeading"] = description
        mask.extend(["description", "descriptionHeading"])
    if room is not None:
        body["room"] = room
        mask.append("room")
    if course_state:
        body["courseState"] = course_state.strip().upper()
        mask.append("courseState")
    if not body:
        raise RuntimeError(
            "error: provide at least one of name, section, description, room, "
            "course_state to update a course"
        )
    data = _classroom_request(
        account_name,
        creds,
        "PATCH",
        f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}",
        query={"updateMask": ",".join(mask)},
        json_body=body,
    )
    return {
        "account": account_name,
        "status": "updated",
        "course": _summarize_course(data),
    }


def _delete_course(
    account_name: str, creds: dict[str, str], course_id: str
) -> dict[str, Any]:
    _classroom_request(
        account_name,
        creds,
        "DELETE",
        f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}",
    )
    return {
        "account": account_name,
        "status": "deleted",
        "course_id": course_id,
        "message": f"Deleted course '{course_id}'.",
    }


def _list_coursework(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    *,
    limit: int,
) -> dict[str, Any]:
    items = _paginate(
        account_name,
        creds,
        f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}/courseWork",
        "courseWork",
        limit=limit,
    )
    summaries = [_summarize_coursework(i) for i in items]
    with_due = [s for s in summaries if s.get("due")]
    return {
        "account": account_name,
        "course_id": course_id,
        "count": len(summaries),
        "coursework": summaries,
        "with_due_date": with_due,
    }


def _get_coursework(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    coursework_id: str,
) -> dict[str, Any]:
    data = _classroom_request(
        account_name,
        creds,
        "GET",
        (
            f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}"
            f"/courseWork/{urllib.parse.quote(coursework_id)}"
        ),
    )
    return {"account": account_name, "coursework": _summarize_coursework(data)}


def _coursework_body(
    *,
    title: str | None,
    description: str | None,
    work_type: str | None,
    max_points: Any,
    due_date: str | None,
    due_time: str | None,
    topic_id: str | None,
    creating: bool,
) -> tuple[dict[str, Any], list[str]]:
    body: dict[str, Any] = {}
    mask: list[str] = []
    if title:
        body["title"] = title
        mask.append("title")
    if description is not None:
        body["description"] = description
        mask.append("description")
    wt = (work_type or ("ASSIGNMENT" if creating else "")).strip().upper()
    if wt:
        body["workType"] = wt
        mask.append("workType")
        if creating and wt == "ASSIGNMENT":
            body["assignment"] = {}
    points = _as_float(max_points)
    if points is not None:
        body["maxPoints"] = points
        mask.append("maxPoints")
    if due_date:
        body["dueDate"] = _parse_due_date(due_date)
        body["dueTime"] = (
            _parse_due_time(due_time) if due_time else {"hours": 23, "minutes": 59}
        )
        mask.extend(["dueDate", "dueTime"])
    elif due_time:
        raise RuntimeError("error: due_date is required when due_time is set")
    if topic_id:
        body["topicId"] = topic_id
        mask.append("topicId")
    if creating:
        body.setdefault("state", "PUBLISHED")
    return body, mask


def _create_coursework(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    *,
    title: str,
    description: str | None,
    work_type: str | None,
    max_points: Any,
    due_date: str | None,
    due_time: str | None,
    topic_id: str | None,
) -> dict[str, Any]:
    body, _ = _coursework_body(
        title=title,
        description=description,
        work_type=work_type,
        max_points=max_points,
        due_date=due_date,
        due_time=due_time,
        topic_id=topic_id,
        creating=True,
    )
    data = _classroom_request(
        account_name,
        creds,
        "POST",
        f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}/courseWork",
        json_body=body,
    )
    return {
        "account": account_name,
        "status": "created",
        "coursework": _summarize_coursework(data),
    }


def _update_coursework(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    coursework_id: str,
    *,
    title: str | None,
    description: str | None,
    max_points: Any,
    due_date: str | None,
    due_time: str | None,
    topic_id: str | None,
) -> dict[str, Any]:
    body, mask = _coursework_body(
        title=title,
        description=description,
        work_type=None,
        max_points=max_points,
        due_date=due_date,
        due_time=due_time,
        topic_id=topic_id,
        creating=False,
    )
    body.pop("workType", None)
    mask = [m for m in mask if m != "workType"]
    if not body:
        raise RuntimeError(
            "error: provide title, description, max_points, due_date, or "
            "topic_id to update coursework"
        )
    data = _classroom_request(
        account_name,
        creds,
        "PATCH",
        (
            f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}"
            f"/courseWork/{urllib.parse.quote(coursework_id)}"
        ),
        query={"updateMask": ",".join(mask)},
        json_body=body,
    )
    return {
        "account": account_name,
        "status": "updated",
        "coursework": _summarize_coursework(data),
    }


def _delete_coursework(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    coursework_id: str,
) -> dict[str, Any]:
    _classroom_request(
        account_name,
        creds,
        "DELETE",
        (
            f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}"
            f"/courseWork/{urllib.parse.quote(coursework_id)}"
        ),
    )
    return {
        "account": account_name,
        "status": "deleted",
        "course_id": course_id,
        "coursework_id": coursework_id,
    }


def _list_due_coursework(
    account_name: str,
    creds: dict[str, str],
    *,
    course_state: str | None,
    name_contains: str | None,
    limit: int,
) -> dict[str, Any]:
    """Courses plus coursework that has a due date — 'what's due'."""
    listed = _list_courses(
        account_name,
        creds,
        course_state=course_state or "ACTIVE",
        name_contains=name_contains,
        student_id=None,
        limit=limit,
    )
    due_items: list[dict[str, Any]] = []
    courses = listed["courses"]
    per_course_cap = max(20, limit)
    for course in courses:
        cid = course.get("id")
        if not cid:
            continue
        work = _paginate(
            account_name,
            creds,
            f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(str(cid))}/courseWork",
            "courseWork",
            limit=per_course_cap,
        )
        for item in work:
            if not item.get("dueDate"):
                continue
            summary = _summarize_coursework(item)
            summary["course_name"] = course.get("name")
            due_items.append(summary)
    due_items.sort(key=_due_sort_key)
    today = date.today()
    for item in due_items:
        due = item.get("due") or ""
        try:
            due_d = datetime.strptime(due[:10], "%Y-%m-%d").date()
            item["overdue"] = due_d < today
        except ValueError:
            item["overdue"] = False
    return {
        "account": account_name,
        "course_count": len(courses),
        "courses": courses,
        "due_count": len(due_items),
        "due_coursework": due_items[:limit],
    }


def _list_submissions(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    coursework_id: str,
    *,
    states: str | None,
    limit: int,
) -> dict[str, Any]:
    query: dict[str, str] = {}
    state_filter = (states or "").strip().upper()
    if state_filter:
        # Classroom accepts repeated `states`; comma-separated is mapped to the
        # first value here and remaining values are filtered client-side so a
        # simple "NEW,CREATED" argument still works.
        wanted = [s.strip() for s in state_filter.split(",") if s.strip()]
        if wanted:
            query["states"] = wanted[0]
    else:
        wanted = []

    raw = _paginate(
        account_name,
        creds,
        (
            f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}"
            f"/courseWork/{urllib.parse.quote(coursework_id)}/studentSubmissions"
        ),
        "studentSubmissions",
        query=query or None,
        limit=limit,
    )
    if wanted:
        wanted_set = set(wanted)
        raw = [s for s in raw if (s.get("state") or "") in wanted_set]

    students = _student_map(account_name, creds, course_id)
    summaries = [_summarize_submission(s, students=students) for s in raw]
    not_submitted = [
        s for s in summaries if (s.get("state") or "") in _NOT_SUBMITTED_STATES
    ]
    submitted = [
        s for s in summaries if (s.get("state") or "") in _SUBMITTED_STATES
    ]
    return {
        "account": account_name,
        "course_id": course_id,
        "coursework_id": coursework_id,
        "count": len(summaries),
        "submissions": summaries,
        "not_submitted": not_submitted,
        "not_submitted_count": len(not_submitted),
        "submitted": submitted,
        "submitted_count": len(submitted),
    }


def _submission_url(course_id: str, coursework_id: str, submission_id: str) -> str:
    return (
        f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}"
        f"/courseWork/{urllib.parse.quote(coursework_id)}"
        f"/studentSubmissions/{urllib.parse.quote(submission_id)}"
    )


def _get_submission(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    coursework_id: str,
    submission_id: str,
) -> dict[str, Any]:
    data = _classroom_request(
        account_name,
        creds,
        "GET",
        _submission_url(course_id, coursework_id, submission_id),
    )
    students = _student_map(account_name, creds, course_id)
    return {
        "account": account_name,
        "submission": _summarize_submission(data, students=students),
    }


def _grade_submission(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    coursework_id: str,
    submission_id: str,
    *,
    grade: Any,
    draft_grade: Any,
) -> dict[str, Any]:
    assigned = _as_float(grade)
    draft = _as_float(draft_grade)
    if assigned is None and draft is None:
        raise RuntimeError(
            "error: grade (assigned) or draft_grade is required for grade_submission"
        )
    body: dict[str, Any] = {}
    mask: list[str] = []
    if assigned is not None:
        body["assignedGrade"] = assigned
        mask.append("assignedGrade")
    if draft is not None:
        body["draftGrade"] = draft
        mask.append("draftGrade")
    elif assigned is not None:
        body["draftGrade"] = assigned
        mask.append("draftGrade")
    data = _classroom_request(
        account_name,
        creds,
        "PATCH",
        _submission_url(course_id, coursework_id, submission_id),
        query={"updateMask": ",".join(mask)},
        json_body=body,
    )
    return {
        "account": account_name,
        "status": "graded",
        "submission": _summarize_submission(data),
    }


def _return_submission(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    coursework_id: str,
    submission_id: str,
) -> dict[str, Any]:
    data = _classroom_request(
        account_name,
        creds,
        "POST",
        _submission_url(course_id, coursework_id, submission_id) + ":return",
        json_body={},
    )
    return {
        "account": account_name,
        "status": "returned",
        "submission": _summarize_submission(data if isinstance(data, dict) else {}),
    }


def _turn_in_submission(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    coursework_id: str,
    submission_id: str,
) -> dict[str, Any]:
    data = _classroom_request(
        account_name,
        creds,
        "POST",
        _submission_url(course_id, coursework_id, submission_id) + ":turnIn",
        json_body={},
    )
    return {
        "account": account_name,
        "status": "turned_in",
        "submission": _summarize_submission(data if isinstance(data, dict) else {}),
    }


def _drive_upload(
    account_name: str,
    creds: dict[str, str],
    file_path: str,
    display_name: str,
    *,
    _retried: bool = False,
) -> dict:
    token = _get_access_token(account_name, creds, interactive=False)
    mime, _ = mimetypes.guess_type(file_path)
    mime = mime or "application/octet-stream"
    file_bytes = Path(file_path).read_bytes()
    boundary = f"aanya_{secrets.token_hex(8)}"
    metadata = json.dumps({"name": display_name}).encode("utf-8")
    body = (
        f"--{boundary}\r\n".encode("utf-8")
        + b"Content-Type: application/json; charset=UTF-8\r\n\r\n"
        + metadata
        + b"\r\n"
        + f"--{boundary}\r\n".encode("utf-8")
        + f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
        + file_bytes
        + b"\r\n"
        + f"--{boundary}--\r\n".encode("utf-8")
    )
    url = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart"
    try:
        data = _http_json(
            "POST",
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
            raw_body=body,
            raw_content_type=f"multipart/related; boundary={boundary}",
        )
    except RuntimeError as exc:
        msg = str(exc)
        if (msg.startswith("HTTP 401") or msg.startswith("HTTP 403")) and not _retried:
            _invalidate_access_token(account_name)
            return _drive_upload(
                account_name,
                creds,
                file_path,
                display_name,
                _retried=True,
            )
        raise
    if not isinstance(data, dict):
        raise RuntimeError(f"Drive upload returned unexpected payload: {data!r}")
    return data


def _attach_submission_file(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    coursework_id: str,
    file_path: str,
    file_name: str | None = None,
) -> dict:
    path = Path(file_path).expanduser()
    if not path.is_file():
        raise RuntimeError(f"no such file: {path}")
    display_name = file_name or path.name
    uploaded = _drive_upload(account_name, creds, str(path), display_name)
    subs = _paginate(
        account_name,
        creds,
        (
            f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}"
            f"/courseWork/{urllib.parse.quote(coursework_id)}/studentSubmissions"
        ),
        "studentSubmissions",
        query={"userId": "me"},
        limit=1,
    )
    if not subs:
        raise RuntimeError(
            "no student submission found for userId='me' on this coursework"
        )
    submission_id = subs[0]["id"]
    existing = (subs[0].get("assignmentSubmission") or {}).get("attachments") or []
    updated = _classroom_request(
        account_name,
        creds,
        "POST",
        (
            f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}"
            f"/courseWork/{urllib.parse.quote(coursework_id)}"
            f"/studentSubmissions/{urllib.parse.quote(str(submission_id))}"
            ":modifyAttachments"
        ),
        json_body={
            "addAttachments": [
                {"driveFile": {"id": uploaded["id"]}}
            ]
        },
    )
    if not isinstance(updated, dict):
        updated = {}
    return {
        "account": account_name,
        "course_id": course_id,
        "coursework_id": coursework_id,
        "submission_id": submission_id,
        "state": updated.get("state"),
        "attachment_count": len(existing) + 1,
        "drive_file": {"id": uploaded["id"], "name": uploaded["name"]},
        "draft": updated.get("state") != "TURNED_IN",
        "message": "attached as draft (state CREATED, not turned in)",
    }


def _list_students(
    account_name: str, creds: dict[str, str], course_id: str, *, limit: int
) -> dict[str, Any]:
    rows = _paginate(
        account_name,
        creds,
        f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}/students",
        "students",
        limit=limit,
    )
    people = [_summarize_person(r) for r in rows]
    return {
        "account": account_name,
        "course_id": course_id,
        "count": len(people),
        "students": people,
    }


def _list_teachers(
    account_name: str, creds: dict[str, str], course_id: str, *, limit: int
) -> dict[str, Any]:
    rows = _paginate(
        account_name,
        creds,
        f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}/teachers",
        "teachers",
        limit=limit,
    )
    people = [_summarize_person(r) for r in rows]
    return {
        "account": account_name,
        "course_id": course_id,
        "count": len(people),
        "teachers": people,
    }


def _list_announcements(
    account_name: str, creds: dict[str, str], course_id: str, *, limit: int
) -> dict[str, Any]:
    rows = _paginate(
        account_name,
        creds,
        f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}/announcements",
        "announcements",
        limit=limit,
    )
    items = [_summarize_announcement(r) for r in rows]
    return {
        "account": account_name,
        "course_id": course_id,
        "count": len(items),
        "announcements": items,
    }


def _get_announcement(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    announcement_id: str,
) -> dict[str, Any]:
    data = _classroom_request(
        account_name,
        creds,
        "GET",
        (
            f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}"
            f"/announcements/{urllib.parse.quote(announcement_id)}"
        ),
    )
    return {
        "account": account_name,
        "announcement": _summarize_announcement(data),
    }


def _create_announcement(
    account_name: str, creds: dict[str, str], course_id: str, text: str
) -> dict[str, Any]:
    data = _classroom_request(
        account_name,
        creds,
        "POST",
        f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}/announcements",
        json_body={"text": text, "state": "PUBLISHED"},
    )
    return {
        "account": account_name,
        "status": "created",
        "announcement": _summarize_announcement(data),
    }


def _update_announcement(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    announcement_id: str,
    text: str,
) -> dict[str, Any]:
    data = _classroom_request(
        account_name,
        creds,
        "PATCH",
        (
            f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}"
            f"/announcements/{urllib.parse.quote(announcement_id)}"
        ),
        query={"updateMask": "text"},
        json_body={"text": text},
    )
    return {
        "account": account_name,
        "status": "updated",
        "announcement": _summarize_announcement(data),
    }


def _delete_announcement(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    announcement_id: str,
) -> dict[str, Any]:
    _classroom_request(
        account_name,
        creds,
        "DELETE",
        (
            f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}"
            f"/announcements/{urllib.parse.quote(announcement_id)}"
        ),
    )
    return {
        "account": account_name,
        "status": "deleted",
        "course_id": course_id,
        "announcement_id": announcement_id,
    }


def _list_materials(
    account_name: str, creds: dict[str, str], course_id: str, *, limit: int
) -> dict[str, Any]:
    rows = _paginate(
        account_name,
        creds,
        (
            f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}"
            "/courseWorkMaterials"
        ),
        "courseWorkMaterial",
        limit=limit,
    )
    items = [_summarize_material(r) for r in rows]
    return {
        "account": account_name,
        "course_id": course_id,
        "count": len(items),
        "materials": items,
    }


def _get_material(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    material_id: str,
) -> dict[str, Any]:
    data = _classroom_request(
        account_name,
        creds,
        "GET",
        (
            f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}"
            f"/courseWorkMaterials/{urllib.parse.quote(material_id)}"
        ),
    )
    return {"account": account_name, "material": _summarize_material(data)}


def _create_material(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    *,
    title: str,
    description: str | None,
    topic_id: str | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"title": title, "state": "PUBLISHED"}
    if description:
        body["description"] = description
    if topic_id:
        body["topicId"] = topic_id
    data = _classroom_request(
        account_name,
        creds,
        "POST",
        (
            f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}"
            "/courseWorkMaterials"
        ),
        json_body=body,
    )
    return {
        "account": account_name,
        "status": "created",
        "material": _summarize_material(data),
    }


def _delete_material(
    account_name: str,
    creds: dict[str, str],
    course_id: str,
    material_id: str,
) -> dict[str, Any]:
    _classroom_request(
        account_name,
        creds,
        "DELETE",
        (
            f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}"
            f"/courseWorkMaterials/{urllib.parse.quote(material_id)}"
        ),
    )
    return {
        "account": account_name,
        "status": "deleted",
        "course_id": course_id,
        "material_id": material_id,
    }


def _list_topics(
    account_name: str, creds: dict[str, str], course_id: str, *, limit: int
) -> dict[str, Any]:
    rows = _paginate(
        account_name,
        creds,
        f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}/topics",
        "topic",
        limit=limit,
    )
    topics = [
        {
            "id": r.get("topicId") or r.get("id"),
            "name": r.get("name"),
            "course_id": r.get("courseId") or course_id,
        }
        for r in rows
    ]
    return {
        "account": account_name,
        "course_id": course_id,
        "count": len(topics),
        "topics": topics,
    }


def _create_topic(
    account_name: str, creds: dict[str, str], course_id: str, name: str
) -> dict[str, Any]:
    data = _classroom_request(
        account_name,
        creds,
        "POST",
        f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}/topics",
        json_body={"name": name},
    )
    return {
        "account": account_name,
        "status": "created",
        "topic": {
            "id": data.get("topicId") or data.get("id"),
            "name": data.get("name"),
            "course_id": data.get("courseId") or course_id,
        },
    }


def _delete_topic(
    account_name: str, creds: dict[str, str], course_id: str, topic_id: str
) -> dict[str, Any]:
    _classroom_request(
        account_name,
        creds,
        "DELETE",
        (
            f"{_CLASSROOM_BASE}/courses/{urllib.parse.quote(course_id)}"
            f"/topics/{urllib.parse.quote(topic_id)}"
        ),
    )
    return {
        "account": account_name,
        "status": "deleted",
        "course_id": course_id,
        "topic_id": topic_id,
    }


def _google_classroom(
    action: str,
    account_name: str | None = None,
    course_id: str | None = None,
    coursework_id: str | None = None,
    announcement_id: str | None = None,
    submission_id: str | None = None,
    student_id: str | None = None,
    title: str | None = None,
    description: str | None = None,
    text: str | None = None,
    name: str | None = None,
    section: str | None = None,
    room: str | None = None,
    work_type: str | None = None,
    max_points: float | int | str | None = None,
    due_date: str | None = None,
    due_time: str | None = None,
    file_name: str | None = None,
    file_path: str | None = None,
    course_state: str | None = None,
    states: str | None = None,
    limit: int | str | None = None,
    grade: float | int | str | None = None,
    draft_grade: float | int | str | None = None,
    topic_id: str | None = None,
    material_id: str | None = None,
    name_contains: str | None = None,
    cancel_event: threading.Event | None = None,
    headless: bool | None = None,
    callback: str | None = None,
) -> str:
    try:
        act = (action or "").strip()
        if act not in _VALID_ACTIONS:
            return (
                "error: invalid action. Must be one of: "
                + ", ".join(sorted(_VALID_ACTIONS))
            )

        creds_or_err = _load_credentials()
        creds = creds_or_err if isinstance(creds_or_err, dict) else None

        if act == "list_accounts":
            return _ok(_list_accounts(creds))

        if act == "delink_account":
            if account_name is None or not str(account_name).strip():
                return "error: account_name is required for delink_account"
            return _ok(_delink_account(str(account_name).strip().lower()))

        if creds is None:
            return creds_or_err  # not_authenticated string from _load_credentials

        if act == "start_headless_login":
            if account_name is None or not str(account_name).strip():
                return "error: account_name is required for start_headless_login"
            name_key = str(account_name).strip().lower()
            result = _start_headless_login(
                creds, name_key, _TOKEN_DIR, scopes=_SCOPES
            )
            return _ok(result)

        if act == "complete_headless_login":
            if callback is None or not str(callback).strip():
                return (
                    "error: callback is required for complete_headless_login "
                    "(paste the full redirect URL from the address bar)"
                )
            if account_name is not None and str(account_name).strip():
                name_key = str(account_name).strip().lower()
            else:
                pending = _list_pending_auth_accounts(_TOKEN_DIR)
                if not pending:
                    return (
                        "error: no pending link found — start one with "
                        "start_headless_login first"
                    )
                if len(pending) > 1:
                    return (
                        "error: multiple pending Classroom links "
                        f"({', '.join(pending)}); pass account_name to pick one"
                    )
                name_key = pending[0]
            result = _complete_headless_login(
                creds,
                name_key,
                _TOKEN_DIR,
                str(callback),
                scopes=_SCOPES,
                exchange=_exchange_code,
                store=_store_token,
                verify_profile=_get_profile,
            )
            return _ok(result)

        name_key = _resolve_account_name(account_name)
        lim = _normalize_limit(limit)

        if act == "login":
            use_headless = (
                headless is True
                or (headless is None and _auto_headless())
            )
            if use_headless:
                result = _start_headless_login(
                    creds, name_key, _TOKEN_DIR, scopes=_SCOPES
                )
            else:
                result = _login(name_key, creds, cancel_event=cancel_event)
        elif act == "logout":
            result = _logout(name_key)
        elif act == "get_profile":
            result = _get_profile(name_key, creds)
        elif act == "list_courses":
            result = _list_courses(
                name_key,
                creds,
                course_state=course_state,
                name_contains=name_contains,
                student_id=student_id,
                limit=lim,
            )
        elif act == "get_course":
            result = _get_course(name_key, creds, _need(course_id, "course_id"))
        elif act == "create_course":
            result = _create_course(
                name_key,
                creds,
                name=_need(name or title, "name"),
                section=section,
                description=description,
                room=room,
                course_state=course_state,
            )
        elif act == "update_course":
            result = _patch_course(
                name_key,
                creds,
                _need(course_id, "course_id"),
                name=name or title,
                section=section,
                description=description,
                room=room,
                course_state=course_state,
            )
        elif act == "delete_course":
            result = _delete_course(name_key, creds, _need(course_id, "course_id"))
        elif act == "archive_course":
            result = _patch_course(
                name_key,
                creds,
                _need(course_id, "course_id"),
                name=None,
                section=None,
                description=None,
                room=None,
                course_state="ARCHIVED",
            )
        elif act == "list_coursework":
            result = _list_coursework(
                name_key, creds, _need(course_id, "course_id"), limit=lim
            )
        elif act == "get_coursework":
            result = _get_coursework(
                name_key,
                creds,
                _need(course_id, "course_id"),
                _need(coursework_id, "coursework_id"),
            )
        elif act == "create_coursework":
            result = _create_coursework(
                name_key,
                creds,
                _need(course_id, "course_id"),
                title=_need(title, "title"),
                description=description,
                work_type=work_type,
                max_points=max_points,
                due_date=due_date,
                due_time=due_time,
                topic_id=topic_id,
            )
        elif act == "update_coursework":
            result = _update_coursework(
                name_key,
                creds,
                _need(course_id, "course_id"),
                _need(coursework_id, "coursework_id"),
                title=title,
                description=description,
                max_points=max_points,
                due_date=due_date,
                due_time=due_time,
                topic_id=topic_id,
            )
        elif act == "delete_coursework":
            result = _delete_coursework(
                name_key,
                creds,
                _need(course_id, "course_id"),
                _need(coursework_id, "coursework_id"),
            )
        elif act == "list_due_coursework":
            result = _list_due_coursework(
                name_key,
                creds,
                course_state=course_state,
                name_contains=name_contains,
                limit=lim,
            )
        elif act == "list_submissions":
            result = _list_submissions(
                name_key,
                creds,
                _need(course_id, "course_id"),
                _need(coursework_id, "coursework_id"),
                states=states,
                limit=lim,
            )
        elif act == "get_submission":
            result = _get_submission(
                name_key,
                creds,
                _need(course_id, "course_id"),
                _need(coursework_id, "coursework_id"),
                _need(submission_id, "submission_id"),
            )
        elif act == "grade_submission":
            result = _grade_submission(
                name_key,
                creds,
                _need(course_id, "course_id"),
                _need(coursework_id, "coursework_id"),
                _need(submission_id, "submission_id"),
                grade=grade,
                draft_grade=draft_grade,
            )
        elif act == "return_submission":
            result = _return_submission(
                name_key,
                creds,
                _need(course_id, "course_id"),
                _need(coursework_id, "coursework_id"),
                _need(submission_id, "submission_id"),
            )
        elif act == "turn_in_submission":
            result = _turn_in_submission(
                name_key,
                creds,
                _need(course_id, "course_id"),
                _need(coursework_id, "coursework_id"),
                _need(submission_id, "submission_id"),
            )
        elif act == "list_students":
            result = _list_students(
                name_key, creds, _need(course_id, "course_id"), limit=lim
            )
        elif act == "list_teachers":
            result = _list_teachers(
                name_key, creds, _need(course_id, "course_id"), limit=lim
            )
        elif act == "list_announcements":
            result = _list_announcements(
                name_key, creds, _need(course_id, "course_id"), limit=lim
            )
        elif act == "get_announcement":
            result = _get_announcement(
                name_key,
                creds,
                _need(course_id, "course_id"),
                _need(announcement_id, "announcement_id"),
            )
        elif act == "create_announcement":
            result = _create_announcement(
                name_key,
                creds,
                _need(course_id, "course_id"),
                _need(text, "text"),
            )
        elif act == "update_announcement":
            result = _update_announcement(
                name_key,
                creds,
                _need(course_id, "course_id"),
                _need(announcement_id, "announcement_id"),
                _need(text, "text"),
            )
        elif act == "delete_announcement":
            result = _delete_announcement(
                name_key,
                creds,
                _need(course_id, "course_id"),
                _need(announcement_id, "announcement_id"),
            )
        elif act == "list_materials":
            result = _list_materials(
                name_key, creds, _need(course_id, "course_id"), limit=lim
            )
        elif act == "get_material":
            result = _get_material(
                name_key,
                creds,
                _need(course_id, "course_id"),
                _need(material_id, "material_id"),
            )
        elif act == "create_material":
            result = _create_material(
                name_key,
                creds,
                _need(course_id, "course_id"),
                title=_need(title, "title"),
                description=description,
                topic_id=topic_id,
            )
        elif act == "delete_material":
            result = _delete_material(
                name_key,
                creds,
                _need(course_id, "course_id"),
                _need(material_id, "material_id"),
            )
        elif act == "list_topics":
            result = _list_topics(
                name_key, creds, _need(course_id, "course_id"), limit=lim
            )
        elif act == "create_topic":
            result = _create_topic(
                name_key,
                creds,
                _need(course_id, "course_id"),
                _need(name or title, "name"),
            )
        elif act == "delete_topic":
            result = _delete_topic(
                name_key,
                creds,
                _need(course_id, "course_id"),
                _need(topic_id, "topic_id"),
            )
        elif act == "attach_submission_file":
            result = _attach_submission_file(
                name_key,
                creds,
                _need(course_id, "course_id"),
                _need(coursework_id, "coursework_id"),
                _need(file_path, "file_path"),
                file_name=file_name,
            )
        else:
            return f"error: unhandled action: {act}"

        return _ok(result)
    except _Cancelled:
        return "(cancelled)"
    except Exception as exc:  # noqa: BLE001 — never raise out of a tool handler
        msg = str(exc)
        if msg == "(cancelled)":
            return "(cancelled)"
        if not msg.startswith("error:"):
            msg = f"error: {msg}"
        return msg


register(
    Tool(
        name="google_classroom",
        description=(
            "Google Classroom integration: manage courses, coursework/assignments, "
            "student submissions, rosters, and announcements across multiple Google "
            "accounts. Uses the same Google OAuth client credentials as the existing "
            "google_integration (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET env vars), "
            "with per-account tokens cached under ~/.aanya/google_classroom_tokens/. "
            "Supports OAuth 2.0 delegated login, listing signed-in accounts, listing "
            "courses, getting course details, listing coursework/assignments and "
            "their student submissions, listing rosters (students/teachers), and "
            "listing/creating announcements and coursework, and attaching a local file "
            "to the calling student's own submission as a draft (never turns it in). "
            "Call action='list_accounts' first whenever the user asks which Classroom "
            "accounts are linked. "
            "HEADLESS LINKING (server/phone): when this machine has no browser "
            "(auto-detected via AANYA_HEADLESS or non-macOS without DISPLAY) — or "
            "when asked — use action='start_headless_login' (account_name required) "
            "to get an auth URL to show the user; the user opens it on their own "
            "device, and when the localhost:8080 redirect fails to load they paste "
            "the ENTIRE address-bar URL back into chat. When the user pastes that "
            "URL (or a bare code), call action='complete_headless_login' with "
            "callback=<the pasted URL> and the same account_name. Tokens are then "
            "cached under ~/.aanya/google_classroom_tokens/ exactly like interactive "
            "login."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": (
                        "One of: list_accounts, login, logout, delink_account, "
                        "start_headless_login, complete_headless_login, "
                        "get_profile, list_courses, get_course, create_course, "
                        "update_course, delete_course, archive_course, "
                        "list_coursework, get_coursework, create_coursework, "
                        "update_coursework, delete_coursework, list_due_coursework, "
                        "list_submissions, get_submission, grade_submission, "
                        "return_submission, turn_in_submission, attach_submission_file, "
                        "list_students, "
                        "list_teachers, list_announcements, get_announcement, "
                        "create_announcement, update_announcement, "
                        "delete_announcement, list_materials, get_material, "
                        "create_material, delete_material, list_topics, "
                        "create_topic, delete_topic. Use list_due_coursework for "
                        "'what's due'. Use list_submissions (then not_submitted) "
                        "for who hasn't turned work in. delink_account requires "
                        "account_name. start_headless_login requires account_name "
                        "and returns an auth URL; complete_headless_login requires "
                        "callback=<pasted redirect URL>."
                    ),
                },
                "account_name": {
                    "type": "string",
                    "description": (
                        "Label for which Google identity to use (e.g. 'school', "
                        "'work'). Case-insensitive. Same OAuth client for every "
                        "account; Classroom tokens are stored per name under "
                        "~/.aanya/google_classroom_tokens/. If omitted, uses the "
                        "first signed-in account, or 'default'."
                    ),
                },
                "headless": {
                    "type": "boolean",
                    "description": (
                        "Optional. For action='login'. true → always use headless "
                        "link-based login (no browser, no port 8080); false → "
                        "always open a browser; omitted → auto-detect (headless "
                        "on servers without a display, interactive on a Mac)."
                    ),
                },
                "callback": {
                    "type": "string",
                    "description": (
                        "Required for action='complete_headless_login'. The FULL "
                        "redirect URL the user pasted back "
                        "(http://localhost:8080/callback?code=...&state=...) or "
                        "just the raw code."
                    ),
                },
                "course_id": {
                    "type": "string",
                    "description": (
                        "Classroom course id (required for course-scoped actions)."
                    ),
                },
                "coursework_id": {
                    "type": "string",
                    "description": (
                        "Coursework / assignment id (required for get_coursework, "
                        "list_submissions, and other coursework-item actions)."
                    ),
                },
                "announcement_id": {
                    "type": "string",
                    "description": "Announcement id for get/update/delete_announcement.",
                },
                "submission_id": {
                    "type": "string",
                    "description": (
                        "Student submission id for get/grade/return/turn_in. "
                        "attach_submission_file finds the caller's own submission "
                        "(userId='me') and returns this id; do not pass it for that "
                        "action."
                    ),
                },
                "student_id": {
                    "type": "string",
                    "description": (
                        "Optional student user id filter for list_courses "
                        "(Classroom studentId query param)."
                    ),
                },
                "title": {
                    "type": "string",
                    "description": (
                        "Title for create_coursework / create_material; also "
                        "accepted as the course name for create_course."
                    ),
                },
                "description": {
                    "type": "string",
                    "description": (
                        "Optional description for coursework, materials, or courses."
                    ),
                },
                "text": {
                    "type": "string",
                    "description": "Announcement body for create/update_announcement.",
                },
                "name": {
                    "type": "string",
                    "description": "Course name for create_course, or topic name.",
                },
                "section": {
                    "type": "string",
                    "description": "Optional course section (e.g. 'Period 2').",
                },
                "room": {
                    "type": "string",
                    "description": "Optional classroom / room label.",
                },
                "work_type": {
                    "type": "string",
                    "description": (
                        "Coursework type for create_coursework: ASSIGNMENT "
                        "(default), SHORT_ANSWER_QUESTION, or "
                        "MULTIPLE_CHOICE_QUESTION."
                    ),
                },
                "max_points": {
                    "type": "number",
                    "description": "Maximum grade points for coursework.",
                },
                "due_date": {
                    "type": "string",
                    "description": (
                        "Due date as YYYY-MM-DD for create/update_coursework."
                    ),
                },
                "due_time": {
                    "type": "string",
                    "description": (
                        "Due time as HH:MM (24-hour, UTC). Defaults to 23:59 "
                        "when due_date is set without due_time."
                    ),
                },
                "course_state": {
                    "type": "string",
                    "description": (
                        "Filter/value for list_courses / create/update_course: "
                        "ACTIVE (default for lists), ARCHIVED, PROVISIONED, "
                        "DECLINED, SUSPENDED, or ALL (no filter)."
                    ),
                },
                "states": {
                    "type": "string",
                    "description": (
                        "Optional comma-separated submission states for "
                        "list_submissions: NEW, CREATED, TURNED_IN, RETURNED, "
                        "RECLAIMED."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results for list actions (default 50, max 200).",
                },
                "grade": {
                    "type": "number",
                    "description": "Assigned grade for grade_submission.",
                },
                "draft_grade": {
                    "type": "number",
                    "description": "Draft grade for grade_submission.",
                },
                "topic_id": {
                    "type": "string",
                    "description": "Topic id for coursework/materials or delete_topic.",
                },
                "material_id": {
                    "type": "string",
                    "description": "Coursework-material id for get/delete_material.",
                },
                "name_contains": {
                    "type": "string",
                    "description": (
                        "Case-insensitive substring filter on course name/section "
                        "for list_courses and list_due_coursework (e.g. 'history')."
                    ),
                },
                "file_path": {
                    "type": "string",
                    "description": (
                        "Absolute or ~-relative path to a local file to upload and "
                        "attach to the student's own submission as a draft (used by "
                        "attach_submission_file)."
                    ),
                },
                "file_name": {
                    "type": "string",
                    "description": (
                        "Optional display name for the uploaded file; defaults to "
                        "the file's basename."
                    ),
                },
            },
            "required": ["action"],
        },
        handler=_google_classroom,
    )
)
