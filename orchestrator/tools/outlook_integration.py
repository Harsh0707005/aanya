"""Multi-account Outlook / Microsoft Graph via OAuth 2.0 delegated auth.

Uses the authorization-code flow with browser login (and PKCE). Access +
refresh tokens are cached on disk under ~/.aanya/outlook_tokens/ and refreshed
automatically. Client-credentials (app-only) is not used.

Accounts are auto-discovered from environment variables:

    OUTLOOK_<ACCOUNT>_TENANT_ID
    OUTLOOK_<ACCOUNT>_CLIENT_ID
    OUTLOOK_<ACCOUNT>_CLIENT_SECRET   (optional — confidential clients)
    OUTLOOK_<ACCOUNT>_REDIRECT_URI    (optional — default http://localhost:8765/callback)

e.g. OUTLOOK_ZENTRA_*, OUTLOOK_PERSONAL_*. Switch with account_name.

Azure app registration must allow the redirect URI, and grant delegated
Graph permissions: User.Read, Mail.Read, Calendars.Read (plus offline_access
is requested so refresh tokens are issued).
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .base import Tool
from .. import credentials, deployment, user_scope
from .registry import register

_GRAPH_BASE = "https://graph.microsoft.com/v1.0"
_AUTHORIZE_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize"
_TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"

# Delegated scopes. offline_access is required for refresh tokens.
_SCOPES = "openid offline_access User.Read Mail.Read Calendars.Read"

_DEFAULT_REDIRECT_URI = "http://localhost:8080/callback"
_AUTH_TIMEOUT_SECONDS = 300
_TOKEN_DIR = credentials.UserDataDir("outlook_tokens")  # ~/.aanya/outlook_tokens for the owner; per-user in production

_VALID_ACTIONS = frozenset(
    {
        "list_accounts",
        "login",
        "start_headless_login",
        "complete_headless_login",
        "logout",
        "get_emails",
        "get_calendar",
        "get_profile",
        "search_emails",
    }
)

# Matches OUTLOOK_<ACCOUNT>_TENANT_ID — account names are alphanumeric.
_ACCOUNT_TENANT_RE = re.compile(r"^OUTLOOK_([A-Za-z0-9]+)_TENANT_ID$")

# In-process mirror of the on-disk cache (account_name -> token entry).
_token_cache: dict[str, dict[str, Any]] = credentials.UserScopedCache()  # per-user in production


def _clear_token_cache() -> None:
    """Test helper — wipe in-memory tokens between cases."""
    _token_cache.clear()


def _env_prefix(account_name: str) -> str:
    return f"OUTLOOK_{account_name.upper()}"


def _read_env(prefix: str, suffix: str) -> str:
    return os.environ.get(f"{prefix}_{suffix}", "").strip()


# ---------------------------------------------------------------------------
# Shared-server (production, non-owner) mode.
#
# The owner keeps the per-account scheme above (OUTLOOK_<ACCOUNT>_TENANT_ID /
# CLIENT_ID ... in the environment). A normal user on a shared server must NOT
# register an Azure app: the operator registers ONE multi-tenant app
# (OUTLOOK_PLATFORM_CLIENT_ID [+ _CLIENT_SECRET, _REDIRECT_URI]) and each user
# only authorizes their own Microsoft account. Their account names are free
# labels; their tokens live in their own private token directory.
# ---------------------------------------------------------------------------
_PLATFORM_PREFIX = "OUTLOOK_PLATFORM"
_PLATFORM_TENANT = "common"  # any work/school/personal Microsoft account


def _platform_mode() -> bool:
    return deployment.is_production() and not user_scope.is_owner(user_scope.effective_user_id())


def _platform_creds(account_name: str) -> dict[str, str] | str:
    client_id = os.environ.get(f"{_PLATFORM_PREFIX}_CLIENT_ID", "").strip()
    if not client_id:
        return "error: Outlook sign-in isn't enabled on this server yet (the operator has not set up the Microsoft app)."
    return {
        "tenant_id": _PLATFORM_TENANT,
        "client_id": client_id,
        "client_secret": os.environ.get(f"{_PLATFORM_PREFIX}_CLIENT_SECRET", "").strip(),
        "redirect_uri": os.environ.get(f"{_PLATFORM_PREFIX}_REDIRECT_URI", "").strip() or _DEFAULT_REDIRECT_URI,
        "prefix": _PLATFORM_PREFIX,
        "account_name": account_name,
    }


def _token_account_names() -> list[str]:
    """Accounts this user has signed in (a token file exists), excluding the
    in-flight pending_*.json records."""
    names: set[str] = set(_token_cache.keys())
    try:
        if _TOKEN_DIR.is_dir():
            for path in _TOKEN_DIR.glob("*.json"):
                if not path.name.startswith("pending_"):
                    names.add(path.stem.lower())
    except OSError:
        pass
    return sorted(names)


def _safe_account_label(raw: str | None) -> str | None:
    """A user-chosen account label, reduced to a safe file-name stem."""
    label = re.sub(r"[^a-z0-9_-]+", "", (raw or "").strip().lower())[:40]
    return label or None


def _discover_account_names() -> list[str]:
    """Find accounts that have TENANT_ID + CLIENT_ID configured."""
    if _platform_mode():
        return _token_account_names()
    names: set[str] = set()
    for key in os.environ:
        m = _ACCOUNT_TENANT_RE.match(key)
        if not m:
            continue
        name = m.group(1).lower()
        prefix = _env_prefix(name)
        if _read_env(prefix, "TENANT_ID") and _read_env(prefix, "CLIENT_ID"):
            names.add(name)
    return sorted(names)


def _load_credentials(account_name: str) -> dict[str, str] | str:
    prefix = _env_prefix(account_name)
    tenant = _read_env(prefix, "TENANT_ID")
    client_id = _read_env(prefix, "CLIENT_ID")
    if not (tenant and client_id):
        return (
            f"error: Outlook account '{account_name}' credentials missing. "
            f"Set {prefix}_TENANT_ID and {prefix}_CLIENT_ID in the environment."
        )
    redirect = _read_env(prefix, "REDIRECT_URI") or _DEFAULT_REDIRECT_URI
    return {
        "tenant_id": tenant,
        "client_id": client_id,
        "client_secret": _read_env(prefix, "CLIENT_SECRET"),
        "redirect_uri": redirect,
        "prefix": prefix,
        "account_name": account_name,
    }


def _resolve_account(account_name: str | None) -> str | dict[str, str]:
    """Return credentials dict, or an error string."""
    if _platform_mode():
        chosen = _safe_account_label(account_name)
        if chosen is None:
            existing = _token_account_names()
            chosen = existing[0] if existing else "default"
        return _platform_creds(chosen)
    accounts = _discover_account_names()
    if not accounts:
        return (
            "error: no Outlook accounts configured. Set "
            "OUTLOOK_<ACCOUNT>_TENANT_ID and OUTLOOK_<ACCOUNT>_CLIENT_ID "
            "(e.g. OUTLOOK_ZENTRA_TENANT_ID). Optional: "
            "OUTLOOK_<ACCOUNT>_CLIENT_SECRET, OUTLOOK_<ACCOUNT>_REDIRECT_URI."
        )

    if account_name is None or str(account_name).strip() == "":
        chosen = accounts[0]
    else:
        chosen = str(account_name).strip().lower()
        if chosen not in accounts:
            return (
                f"error: Outlook account '{chosen}' not found. "
                f"Configured accounts: {', '.join(accounts)}"
            )

    return _load_credentials(chosen)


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
        # Restrict to owner read/write — tokens are secrets.
        os.chmod(path, 0o600)
    except OSError:
        # In-memory cache still works for this process even if disk write fails.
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
    timeout: float = 30,
) -> Any:
    body: bytes | None = None
    req_headers = dict(headers or {})
    if form is not None:
        body = urllib.parse.urlencode(form).encode("utf-8")
        req_headers.setdefault(
            "Content-Type", "application/x-www-form-urlencoded"
        )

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
    """Return (code_verifier, code_challenge) for S256 PKCE."""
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
        "response_mode": "query",
        "scope": _SCOPES,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    return (
        _AUTHORIZE_URL.format(tenant=creds["tenant_id"])
        + "?"
        + urllib.parse.urlencode(params)
    )


def _exchange_code(
    creds: dict[str, str], *, code: str, code_verifier: str
) -> dict[str, Any]:
    form: dict[str, str] = {
        "grant_type": "authorization_code",
        "client_id": creds["client_id"],
        "code": code,
        "redirect_uri": creds["redirect_uri"],
        "code_verifier": code_verifier,
        "scope": _SCOPES,
    }
    if creds.get("client_secret"):
        form["client_secret"] = creds["client_secret"]
    url = _TOKEN_URL.format(tenant=creds["tenant_id"])
    data = _http_json("POST", url, form=form)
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
        "refresh_token": refresh_token,
        "scope": _SCOPES,
    }
    if creds.get("client_secret"):
        form["client_secret"] = creds["client_secret"]
    url = _TOKEN_URL.format(tenant=creds["tenant_id"])
    data = _http_json("POST", url, form=form)
    if "access_token" not in data:
        raise RuntimeError(
            f"authentication error: refresh response missing access_token: {data}"
        )
    return data


def _store_token(account_name: str, token_payload: dict[str, Any]) -> str:
    expires_in = int(token_payload.get("expires_in", 3600))
    entry: dict[str, Any] = {
        "access_token": token_payload["access_token"],
        # Refresh a minute early to avoid edge-of-expiry failures.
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
    _persist_tokens(account_name, entry)
    return entry["access_token"]


def _parse_redirect_uri(redirect_uri: str) -> tuple[str, int, str]:
    parsed = urlparse(redirect_uri)
    host = parsed.hostname or "localhost"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    return host, port, path


class _AuthCallbackHandler(http.server.BaseHTTPRequestHandler):
    """Captures ?code= / ?error= from the OAuth redirect."""

    # Set on the class by _run_auth_code_flow before serving.
    expected_path: str = "/callback"
    expected_state: str = ""
    result: dict[str, str] | None = None
    done_event: threading.Event | None = None

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        # Silence the default stderr access log.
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


def _run_auth_code_flow(creds: dict[str, str]) -> dict[str, Any]:
    """Open the browser, capture the auth code, exchange it for tokens."""
    host, port, path = _parse_redirect_uri(creds["redirect_uri"])
    # Local callback server must bind to localhost / 127.0.0.1.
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

    try:
        server = http.server.HTTPServer((bind_host, port), _AuthCallbackHandler)
    except OSError as exc:
        raise RuntimeError(
            f"could not start OAuth callback server on {bind_host}:{port}: {exc}. "
            f"Set {creds['prefix']}_REDIRECT_URI to a free localhost port, or "
            "stop whatever is already listening there."
        ) from exc

    server.timeout = 1.0
    thread = threading.Thread(target=_serve_until_done, args=(server, done), daemon=True)
    thread.start()

    try:
        opened = webbrowser.open(authorize_url)
        if not opened:
            # Still wait — user may paste the URL manually; surface it in errors.
            pass

        if not done.wait(timeout=_AUTH_TIMEOUT_SECONDS):
            raise RuntimeError(
                f"login timed out after {_AUTH_TIMEOUT_SECONDS}s waiting for the "
                "browser callback. Open this URL and sign in, then retry: "
                f"{authorize_url}"
            )

        result = _AuthCallbackHandler.result or {}
        if result.get("error"):
            desc = result.get("error_description") or result["error"]
            raise RuntimeError(f"login failed: {desc}")

        code = result.get("code")
        if not code:
            raise RuntimeError("login failed: no authorization code received")

        return _exchange_code(creds, code=code, code_verifier=verifier)
    finally:
        # NOTE: do NOT call server.shutdown() here — that only works with
        # serve_forever(); with our manual handle_request() loop it blocks
        # forever (its internal shutdown event is never set). Instead just
        # signal done (the serve loop exits within server.timeout), join the
        # thread, and close the socket.
        done.set()
        thread.join(timeout=3)
        try:
            server.server_close()
        except Exception:  # noqa: BLE001
            pass


def _serve_until_done(
    server: http.server.HTTPServer, done: threading.Event
) -> None:
    while not done.is_set():
        server.handle_request()


def _login(account_name: str, creds: dict[str, str]) -> dict[str, Any]:
    payload = _run_auth_code_flow(creds)
    _store_token(account_name, payload)
    return {
        "account": account_name,
        "status": "authenticated",
        "message": (
            f"Signed in to Outlook account '{account_name}'. "
            "Tokens cached for reuse; they will refresh automatically."
        ),
        "has_refresh_token": bool(
            (_load_cached_tokens(account_name) or {}).get("refresh_token")
        ),
    }


# --------------------------------------------------------------- headless sign-in
# A remote brain cannot open a browser for the user, so sign-in is link-based:
# `start_headless_login` returns an authorization URL (and remembers the PKCE
# verifier + state in the user's private token directory); the user approves,
# their browser lands on a redirect page that does not load, and they paste that
# address back into `complete_headless_login`. Mirrors google_integration.

_PENDING_TTL_SECONDS = 1200


def _pending_path(account_name: str) -> Path:
    return _TOKEN_DIR / f"pending_{account_name.lower()}.json"


def _start_headless_login(account_name: str, creds: dict[str, str]) -> dict[str, Any]:
    state = secrets.token_urlsafe(24)
    verifier, challenge = _pkce_pair()
    now = time.time()
    record = {
        "account_name": account_name.lower(), "state": state, "code_verifier": verifier,
        "created_at": now, "expires_at": now + _PENDING_TTL_SECONDS, "single_use": True,
    }
    path = _pending_path(account_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return {
        "status": "awaiting_authorization",
        "account_name": account_name.lower(),
        "auth_url": _build_authorize_url(creds, state=state, code_challenge=challenge),
        "expires_at": record["expires_at"],
        "instructions": (
            "Open this link, sign in to the Microsoft account you want to link, and approve. "
            "The page will then fail to load — that is expected. Copy the ENTIRE address from "
            "the address bar and paste it back here. No browser was opened on the server."
        ),
    }


def _parse_callback(raw: str) -> tuple[str | None, str | None, str | None, str | None]:
    """(code, state, error, error_description) from a pasted URL, bare query or bare code."""
    text = (raw or "").strip()
    if not text:
        return None, None, None, None
    if text.startswith(("http://", "https://")) or "code=" in text or "error=" in text:
        target = text if "://" in text else "http://localhost/callback" + (text if text.startswith("?") else "?" + text)
        qs = urllib.parse.parse_qs(urlparse(target).query)
        first = lambda k: (qs.get(k) or [None])[0]  # noqa: E731
        return first("code"), first("state"), first("error"), first("error_description")
    return text, None, None, None


def _complete_headless_login(account_name: str, creds: dict[str, str], callback: str) -> dict[str, Any]:
    code, pasted_state, error, desc = _parse_callback(callback)
    if error:
        raise RuntimeError(f"Microsoft sign-in was denied or failed ({error}): {desc or error}")
    path = _pending_path(account_name)
    try:
        pending = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    except (OSError, json.JSONDecodeError):
        pending = None
    if not isinstance(pending, dict):
        raise RuntimeError(
            f"no pending sign-in for Outlook account '{account_name}'. Start a new one "
            "(Connect in the Connectors tab) and paste the address back when done."
        )
    if time.time() > float(pending.get("expires_at") or 0):
        path.unlink(missing_ok=True)
        raise RuntimeError("the pending sign-in link expired. Start a fresh one.")
    if pasted_state is not None and pasted_state != (pending.get("state") or ""):
        raise RuntimeError("state mismatch — the pasted address does not belong to this sign-in. Paste the full address exactly as shown.")
    if not code:
        raise RuntimeError("no authorization code found — paste the ENTIRE address from the address bar.")
    try:
        payload = _exchange_code(creds, code=code, code_verifier=pending.get("code_verifier") or "")
    except RuntimeError as exc:
        raise RuntimeError(f"the authorization code is invalid or was already used — start a fresh link ({exc})") from exc
    _store_token(account_name, payload)
    path.unlink(missing_ok=True)
    return {
        "account": account_name.lower(),
        "status": "authenticated",
        "message": f"Signed in to Outlook account '{account_name}'. Tokens are cached and refresh automatically.",
    }


def _logout(account_name: str) -> dict[str, Any]:
    _delete_cached_tokens(account_name)
    _pending_path(account_name).unlink(missing_ok=True)
    return {
        "account": account_name,
        "status": "logged_out",
        "message": f"Cleared cached tokens for '{account_name}'.",
    }


def _get_access_token(
    account_name: str,
    creds: dict[str, str],
    *,
    interactive: bool = True,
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
            # Refresh failed — fall through to interactive login if allowed.
            _delete_cached_tokens(account_name)

    if not interactive and _platform_mode():
        raise RuntimeError(
            f"not_authenticated: Outlook account '{account_name}' is not signed in. Tell the user to "
            "open the Connectors tab in the aanya desktop app and connect Outlook there; "
            "you cannot sign in on their behalf. Then retry."
        )
    if not interactive:
        raise RuntimeError(
            f"not_authenticated: Outlook account '{account_name}' has no valid cached "
            f"sign-in yet. To fix this, call THIS tool yourself with action='login' and "
            f"account_name='{account_name}' — that opens a browser for the user to sign in "
            "once — then retry the original request. Do not ask the user to run anything."
        )

    payload = _run_auth_code_flow(creds)
    return _store_token(account_name, payload)


def _invalidate_access_token(account_name: str) -> None:
    """Drop the access token but keep any refresh_token for the refresh grant."""
    cached = _load_cached_tokens(account_name)
    if not cached:
        return
    cached = dict(cached)
    cached.pop("access_token", None)
    cached["expires_at"] = 0
    _persist_tokens(account_name, cached)


def _graph_request(
    account_name: str,
    creds: dict[str, str],
    method: str,
    path: str,
    *,
    query: dict[str, str] | None = None,
    extra_headers: dict[str, str] | None = None,
    _retried: bool = False,
) -> Any:
    # interactive=False: a read action never blocks on / silently pops a browser.
    # If there's no usable token it returns a clean "not_authenticated" error that
    # the orchestrator reacts to by calling action='login' itself (which is the
    # announced, browser-opening step) and then retrying.
    token = _get_access_token(account_name, creds, interactive=False)
    url = f"{_GRAPH_BASE}{path}"
    if query:
        url = f"{url}?{urllib.parse.urlencode(query)}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)

    try:
        return _http_json(method, url, headers=headers)
    except RuntimeError as exc:
        msg = str(exc)
        # Token expired / unauthorized — invalidate and retry once via refresh
        # (or a fresh interactive login).
        if (msg.startswith("HTTP 401") or msg.startswith("HTTP 403")) and not _retried:
            _invalidate_access_token(account_name)
            return _graph_request(
                account_name,
                creds,
                method,
                path,
                query=query,
                extra_headers=extra_headers,
                _retried=True,
            )
        raise


def _normalize_limit(limit: Any) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return 10
    return max(1, min(value, 100))


def _summarize_message(msg: dict[str, Any]) -> dict[str, Any]:
    from_info = (msg.get("from") or {}).get("emailAddress") or {}
    return {
        "id": msg.get("id"),
        "subject": msg.get("subject"),
        "from": from_info.get("address") or from_info.get("name"),
        "receivedDateTime": msg.get("receivedDateTime"),
        "isRead": msg.get("isRead"),
        "bodyPreview": msg.get("bodyPreview"),
        "webLink": msg.get("webLink"),
    }


def _summarize_event(event: dict[str, Any]) -> dict[str, Any]:
    start = event.get("start") or {}
    end = event.get("end") or {}
    return {
        "id": event.get("id"),
        "subject": event.get("subject"),
        "start": start.get("dateTime") or start.get("date"),
        "end": end.get("dateTime") or end.get("date"),
        "location": (event.get("location") or {}).get("displayName"),
        "organizer": ((event.get("organizer") or {}).get("emailAddress") or {}).get(
            "address"
        ),
        "isAllDay": event.get("isAllDay"),
        "webLink": event.get("webLink"),
    }


def _folder_path(folder: str) -> str:
    name = (folder or "inbox").strip() or "inbox"
    return f"/mailFolders/{urllib.parse.quote(name)}/messages"


def _get_emails(
    account_name: str, creds: dict[str, str], folder: str, limit: int
) -> dict[str, Any]:
    # Delegated tokens always act as the signed-in user (/me).
    path = f"/me{_folder_path(folder)}"
    try:
        data = _graph_request(
            account_name,
            creds,
            "GET",
            path,
            query={
                "$top": str(limit),
                "$select": "id,subject,from,receivedDateTime,isRead,bodyPreview,webLink",
                "$orderby": "receivedDateTime desc",
            },
        )
    except RuntimeError as exc:
        if "HTTP 404" in str(exc):
            return {
                "account": account_name,
                "folder": folder or "inbox",
                "count": 0,
                "emails": [],
                "message": "No emails found (folder empty or not found).",
            }
        raise

    messages = data.get("value") if isinstance(data, dict) else None
    if messages is None:
        messages = []
    emails = [_summarize_message(m) for m in messages if isinstance(m, dict)]
    result: dict[str, Any] = {
        "account": account_name,
        "folder": folder or "inbox",
        "count": len(emails),
        "emails": emails,
    }
    if not emails:
        result["message"] = "No emails found."
    return result


def _get_calendar(
    account_name: str, creds: dict[str, str], limit: int
) -> dict[str, Any]:
    path = "/me/calendar/events"
    try:
        data = _graph_request(
            account_name,
            creds,
            "GET",
            path,
            query={
                "$top": str(limit),
                "$select": "id,subject,start,end,location,organizer,isAllDay,webLink",
                "$orderby": "start/dateTime",
            },
        )
    except RuntimeError as exc:
        if "HTTP 404" in str(exc):
            return {
                "account": account_name,
                "count": 0,
                "events": [],
                "message": "No calendar events found.",
            }
        raise

    events_raw = data.get("value") if isinstance(data, dict) else None
    if events_raw is None:
        events_raw = []
    events = [_summarize_event(e) for e in events_raw if isinstance(e, dict)]
    result: dict[str, Any] = {
        "account": account_name,
        "count": len(events),
        "events": events,
    }
    if not events:
        result["message"] = "No calendar events found."
    return result


def _get_profile(account_name: str, creds: dict[str, str]) -> dict[str, Any]:
    data = _graph_request(
        account_name,
        creds,
        "GET",
        "/me",
        query={
            "$select": (
                "id,displayName,mail,userPrincipalName,"
                "jobTitle,officeLocation,mobilePhone"
            ),
        },
    )
    if not isinstance(data, dict):
        return {"account": account_name, "profile": {}}
    return {
        "account": account_name,
        "profile": {
            "id": data.get("id"),
            "displayName": data.get("displayName"),
            "mail": data.get("mail"),
            "userPrincipalName": data.get("userPrincipalName"),
            "jobTitle": data.get("jobTitle"),
            "officeLocation": data.get("officeLocation"),
            "mobilePhone": data.get("mobilePhone"),
        },
    }


def _search_emails(
    account_name: str, creds: dict[str, str], query: str, limit: int
) -> dict[str, Any]:
    path = "/me/messages"
    search_term = query.strip()
    data = _graph_request(
        account_name,
        creds,
        "GET",
        path,
        query={
            "$search": f'"{search_term}"',
            "$top": str(limit),
            "$select": (
                "id,subject,from,receivedDateTime,isRead,"
                "bodyPreview,webLink,parentFolderId"
            ),
        },
        extra_headers={"ConsistencyLevel": "eventual"},
    )
    messages = data.get("value") if isinstance(data, dict) else None
    if messages is None:
        messages = []
    emails = [_summarize_message(m) for m in messages if isinstance(m, dict)]
    result: dict[str, Any] = {
        "account": account_name,
        "query": search_term,
        "count": len(emails),
        "emails": emails,
    }
    if not emails:
        result["message"] = f"No emails matching '{search_term}'."
    return result


def _list_accounts() -> dict[str, Any]:
    if _platform_mode():
        accounts = []
        for name in _token_account_names():
            cached = _load_cached_tokens(name)
            authenticated = bool(
                cached and ((cached.get("expires_at", 0) > time.time() and cached.get("access_token"))
                            or cached.get("refresh_token"))
            )
            accounts.append({"account_name": name, "configured": True, "authenticated": authenticated})
        result: dict[str, Any] = {
            "count": len(accounts), "accounts": accounts,
            "platform_app_configured": credentials.platform_oauth_configured("outlook"),
        }
        if not accounts:
            result["message"] = "No Outlook account is connected."
        return result
    accounts = []
    for name in _discover_account_names():
        prefix = _env_prefix(name)
        cached = _load_cached_tokens(name)
        authenticated = bool(
            cached
            and (
                (cached.get("expires_at", 0) > time.time() and cached.get("access_token"))
                or cached.get("refresh_token")
            )
        )
        accounts.append(
            {
                "account_name": name,
                "prefix": prefix,
                "configured": True,
                "authenticated": authenticated,
                "has_client_secret": bool(_read_env(prefix, "CLIENT_SECRET")),
                "redirect_uri": _read_env(prefix, "REDIRECT_URI")
                or _DEFAULT_REDIRECT_URI,
            }
        )
    result: dict[str, Any] = {"count": len(accounts), "accounts": accounts}
    if not accounts:
        result["message"] = "No Outlook accounts configured."
    return result


def _outlook_integration(
    action: str,
    account_name: str | None = None,
    folder: str | None = "inbox",
    limit: int | str | None = 10,
    query: str | None = None,
    callback: str | None = None,
) -> str:
    try:
        act = (action or "").strip()
        if act not in _VALID_ACTIONS:
            return (
                "error: invalid action. Must be one of: "
                + ", ".join(sorted(_VALID_ACTIONS))
            )

        if act == "list_accounts":
            return json.dumps(_list_accounts(), indent=2)

        resolved = _resolve_account(account_name)
        if isinstance(resolved, str):
            return resolved

        creds = resolved
        name = creds["account_name"]
        lim = _normalize_limit(limit)

        if act == "start_headless_login":
            result = _start_headless_login(name, creds)
        elif act == "complete_headless_login":
            if not (callback or "").strip():
                return "error: callback (the pasted address or code) is required for complete_headless_login"
            result = _complete_headless_login(name, creds, callback or "")
        elif act == "login":
            result = _login(name, creds)
        elif act == "logout":
            result = _logout(name)
        elif act == "get_emails":
            result = _get_emails(name, creds, folder or "inbox", lim)
        elif act == "get_calendar":
            result = _get_calendar(name, creds, lim)
        elif act == "get_profile":
            result = _get_profile(name, creds)
        elif act == "search_emails":
            if not (query or "").strip():
                return "error: query is required for search_emails"
            result = _search_emails(name, creds, query or "", lim)
        else:
            return f"error: unhandled action: {act}"

        return json.dumps(result, indent=2)
    except Exception as exc:  # noqa: BLE001 — never raise out of a tool handler
        msg = str(exc)
        if not msg.startswith("error:"):
            msg = f"error: {msg}"
        return msg


register(
    Tool(
        name="outlook_integration",
        description=(
            "Outlook / Microsoft Graph integration using OAuth 2.0 delegated "
            "(browser login) auth across multiple named accounts. Auto-discovers "
            "accounts from OUTLOOK_<ACCOUNT>_TENANT_ID / CLIENT_ID env vars "
            "(optional CLIENT_SECRET, REDIRECT_URI). ALWAYS call "
            "action='list_accounts' first when the user asks which Outlook "
            "accounts are configured/available, or before mapping a vague "
            "account label to a real one — never answer from memory. Tokens "
            "are cached under ~/.aanya/outlook_tokens/ and refreshed "
            "automatically. Use action='login' to sign in via browser (also "
            "auto-triggers when a Graph call needs auth). Actions: "
            "list_accounts, login, logout, get_emails, get_calendar, "
            "get_profile, search_emails, start_headless_login / complete_headless_login "
            "(link-based sign-in that opens no browser on the server; used by the "
            "Connectors tab)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": (
                        "One of: 'list_accounts' (show configured accounts and "
                        "auth status), 'login' (open browser for OAuth sign-in), "
                        "'logout' (clear cached tokens), 'get_emails' (list "
                        "messages in a folder, default inbox), 'get_calendar' "
                        "(list calendar events), 'get_profile' (signed-in user "
                        "profile), 'search_emails' (search mailbox; requires "
                        "query)."
                    ),
                },
                "account_name": {
                    "type": "string",
                    "description": (
                        "Named account to use (e.g. 'zentra', 'personal'). Case-"
                        "insensitive. If omitted, defaults to the first "
                        "configured account. Credentials: OUTLOOK_<ACCOUNT>_"
                        "TENANT_ID / CLIENT_ID (optional CLIENT_SECRET, "
                        "REDIRECT_URI). Uses delegated /me — sign in with login."
                    ),
                },
                "folder": {
                    "type": "string",
                    "description": (
                        "Mail folder for get_emails (e.g. 'inbox', 'sentitems', "
                        "'drafts'). Defaults to 'inbox'."
                    ),
                },
                "callback": {
                    "type": "string",
                    "description": (
                        "For complete_headless_login: the full redirect address (or bare "
                        "code) the user pasted after approving the sign-in link."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results to return (default 10, max 100).",
                },
                "query": {
                    "type": "string",
                    "description": (
                        "Search text for search_emails (searches across all "
                        "mailbox folders)."
                    ),
                },
            },
            "required": ["action"],
        },
        handler=_outlook_integration,
    )
)
