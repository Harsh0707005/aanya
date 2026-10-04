"""Multi-account Google (Gmail / Calendar / Meet) via OAuth 2.0 delegated auth.

Uses the authorization-code flow with browser login (and PKCE). Access +
refresh tokens are cached on disk under ~/.aanya/google_tokens/ and refreshed
automatically.

One OAuth client for the whole tool (set once in .env):

    GOOGLE_CLIENT_ID
    GOOGLE_CLIENT_SECRET
    GOOGLE_REDIRECT_URI    (optional — default http://localhost:8080/callback)

Multiple Google accounts still work: pass account_name (e.g. 'personal',
'work') on login and subsequent calls. Each account gets its own token file
under ~/.aanya/google_tokens/<account>.json. Google's consent screen lets the
user pick which Google identity to sign in as.

Google Cloud OAuth client must allow the redirect URI and enable Gmail API +
Google Calendar API. Scopes requested: gmail.readonly, gmail.send, calendar
(read/write), userinfo.email, userinfo.profile (openid).

Three login modes for action='login': (1) interactive — default on Macs;
opens a browser and blocks until the localhost callback arrives.
(2) headless paste-back — headless=true, or auto-detected on servers with no
display; returns an auth URL and waits for complete_headless_login with a
pasted redirect URL. (3) link login — open_browser=false; the tool opens no
browser, returns the auth URL immediately, and a background localhost
callback listener completes the flow (token cached; no paste-back) once that
URL is opened in any browser on this machine.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import mimetypes
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone
from email import encoders
from email.header import Header
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .base import Tool
from .. import credentials
from .registry import register

_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_GMAIL_BASE = "https://gmail.googleapis.com/gmail/v1"
_CALENDAR_BASE = "https://www.googleapis.com/calendar/v3"
_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"

_SCOPES = " ".join(
    [
        "openid",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.send",
        "https://www.googleapis.com/auth/calendar",
    ]
)

_DEFAULT_REDIRECT_URI = "http://localhost:8080/callback"
_AUTH_TIMEOUT_SECONDS = 300
_TOKEN_DIR = credentials.UserDataDir("google_tokens")  # ~/.aanya/google_tokens for the owner; per-user in production

_VALID_ACTIONS = frozenset(
    {
        "list_accounts",
        "login",
        "logout",
        "delink_account",
        "start_headless_login",
        "complete_headless_login",
        "get_emails",
        "get_message",
        "get_email_full",
        "get_calendar",
        "get_profile",
        "search_emails",
        "send_email",
        "create_calendar_event",
        "list_meetings_by_day",
        "list_all_meetings",
    }
)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TZ_SUFFIX_RE = re.compile(r"(Z|[+-]\d{2}:?\d{2})$", re.IGNORECASE)

# Gmail label aliases (user-facing folder names → Gmail labelIds).
_FOLDER_LABELS = {
    "inbox": "INBOX",
    "sent": "SENT",
    "sentitems": "SENT",
    "draft": "DRAFT",
    "drafts": "DRAFT",
    "trash": "TRASH",
    "spam": "SPAM",
    "starred": "STARRED",
    "important": "IMPORTANT",
    "unread": "UNREAD",
}

# In-process mirror of the on-disk cache (account_name -> token entry).
_token_cache: dict[str, dict[str, Any]] = credentials.UserScopedCache()  # per-user in production


def _clear_token_cache() -> None:
    """Test helper — wipe in-memory tokens between cases."""
    _token_cache.clear()


def _load_credentials() -> dict[str, str] | str:
    """Read the single shared OAuth client from the environment."""
    client_id = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
    if not (client_id and client_secret):
        return (
            "error: Google credentials missing. "
            "Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in the environment."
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
    """Account names that have a token file (or in-memory cache entry)."""
    names: set[str] = set(_token_cache.keys())
    try:
        if _TOKEN_DIR.is_dir():
            for path in _TOKEN_DIR.glob("*.json"):
                # pending_*.json are in-flight headless OAuth records, not tokens
                if path.name.startswith("pending_"):
                    continue
                names.add(path.stem.lower())
    except OSError:
        pass
    return sorted(names)


def _resolve_account_name(account_name: str | None) -> str:
    """Pick which named Google login to use (token key), not which OAuth client."""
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
    creds: dict[str, str],
    *,
    state: str,
    code_challenge: str,
    scopes: str = _SCOPES,
) -> str:
    params = {
        "client_id": creds["client_id"],
        "response_type": "code",
        "redirect_uri": creds["redirect_uri"],
        "scope": scopes,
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
    # Keep a previously resolved address across refreshes so list_accounts
    # stays a cache read.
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


def _listening_pids(port: int) -> list[int]:
    """Return PIDs currently LISTENing on TCP `port` (IPv4 and IPv6)."""
    try:
        out = subprocess.run(
            ["lsof", f"-tiTCP:{port}", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return []
    pids: list[int] = []
    for line in (out.stdout or "").splitlines():
        line = line.strip()
        if line.isdigit():
            pids.append(int(line))
    return sorted(set(pids))


def _process_label(pid: int) -> str:
    """Best-effort short name for logging (comm + args preview)."""
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "comm="],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        name = (out.stdout or "").strip()
        return name or "unknown"
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return "unknown"


def _ensure_port_free(port: int) -> None:
    """Kill whatever is LISTENing on `port` so the OAuth callback can bind.

    No-op if the port is free. Never kills this process or its parent.
    Does not restart anything that was killed — just frees the port and returns.
    """
    me = os.getpid()
    parent = os.getppid()
    protected = {me, parent}

    pids = [p for p in _listening_pids(port) if p not in protected]
    if not pids:
        return

    for pid in pids:
        label = _process_label(pid)
        try:
            print(
                f"[google oauth] port {port} held by pid {pid} ({label}) — SIGTERM",
                file=sys.stderr,
            )
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
        except PermissionError as exc:
            print(
                f"[google oauth] warning: cannot SIGTERM pid {pid} ({label}): {exc}",
                file=sys.stderr,
            )

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        remaining = [p for p in _listening_pids(port) if p not in protected]
        if not remaining:
            return
        time.sleep(0.1)

    for pid in [p for p in _listening_pids(port) if p not in protected]:
        label = _process_label(pid)
        try:
            print(
                f"[google oauth] pid {pid} ({label}) still on port {port} — SIGKILL",
                file=sys.stderr,
            )
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            continue
        except PermissionError as exc:
            print(
                f"[google oauth] warning: cannot SIGKILL pid {pid} ({label}): {exc}",
                file=sys.stderr,
            )

    # Give the kernel a moment to reclaim the socket after SIGKILL
    # (Docker Desktop's com.docker.backend can take a beat to drop the bind).
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        remaining = [p for p in _listening_pids(port) if p not in protected]
        if not remaining:
            return
        time.sleep(0.1)


def _named_browser_argv(url: str, browser: str) -> list[str]:
    """Build the macOS `open -a <AppName> <url>` argv for a named browser."""
    return ["open", "-a", browser.strip(), url]


def _mac_app_exists(app_name: str) -> bool:
    """True if Launch Services can resolve `app_name` on this Mac.

    Cheap path check in the usual Applications folders first; falls back to
    `open -Ra` (same name resolution as `open -a`, exit 0 only when found).
    Never opens a browser window — `-R` reveals in Finder only when given a
    file, and we pass none.
    """
    if sys.platform != "darwin":
        return False
    name = (app_name or "").strip()
    if not name:
        return False
    for root in (
        Path("/Applications"),
        Path.home() / "Applications",
        Path("/System/Applications"),
    ):
        if (root / f"{name}.app").is_dir():
            return True
    try:
        r = subprocess.run(
            ["open", "-Ra", name],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return r.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def _open_authorize_url(url: str, browser: str | None = None) -> str:
    """Open the OAuth authorize URL in a browser.

    When `browser` is a non-empty macOS app name and that app is installed,
    uses `open -a "<AppName>" <url>`. Otherwise (missing app, non-macOS, or
    launch failure) logs a warning and falls back to the system default via
    webbrowser.open. Returns ``"named"`` or ``"default"`` for which path ran.
    """
    name = (browser or "").strip()
    if name:
        if sys.platform != "darwin":
            print(
                f"[google oauth] warning: browser={name!r} ignored "
                "(open -a is macOS-only); using system default browser",
                file=sys.stderr,
            )
        elif not _mac_app_exists(name):
            print(
                f"[google oauth] warning: browser app {name!r} not found; "
                "falling back to system default browser",
                file=sys.stderr,
            )
        else:
            try:
                r = subprocess.run(
                    _named_browser_argv(url, name),
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                if r.returncode == 0:
                    return "named"
                err = (r.stderr or "").strip() or f"exit {r.returncode}"
                print(
                    f"[google oauth] warning: open -a {name!r} failed ({err}); "
                    "falling back to system default browser",
                    file=sys.stderr,
                )
            except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
                print(
                    f"[google oauth] warning: could not open {name!r}: {exc}; "
                    "falling back to system default browser",
                    file=sys.stderr,
                )
    webbrowser.open(url)
    return "default"


def _auto_headless() -> bool:
    """Whether this host should use link-based (no browser) OAuth.

    Explicit ``AANYA_HEADLESS`` wins. Otherwise macOS is interactive; other
    platforms are headless unless a display (DISPLAY / WAYLAND_DISPLAY) is set.
    Same env convention as ``server.headless_excluded_tools``, plus the display
    check so a Linux desktop with a GUI still opens a browser.
    """
    override = os.environ.get("AANYA_HEADLESS", "").strip().lower()
    if override in {"1", "true", "yes", "on"}:
        return True
    if override in {"0", "false", "no", "off"}:
        return False
    if sys.platform == "darwin":
        return False
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return False
    return True


def _pending_auth_path(token_dir: Path, account_name: str) -> Path:
    return token_dir / f"pending_{account_name.lower()}.json"


def _save_pending_auth(
    token_dir: Path,
    account_name: str,
    *,
    state: str,
    code_verifier: str,
    ttl_seconds: int = 1200,
) -> dict[str, Any]:
    now = time.time()
    record: dict[str, Any] = {
        "account_name": account_name.lower(),
        "state": state,
        "code_verifier": code_verifier,
        "created_at": now,
        "expires_at": now + ttl_seconds,
        "ttl_seconds": ttl_seconds,
        "single_use": True,
    }
    token_dir.mkdir(parents=True, exist_ok=True)
    path = _pending_auth_path(token_dir, account_name)
    path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return record


def _load_pending_auth(token_dir: Path, account_name: str) -> dict[str, Any] | None:
    path = _pending_auth_path(token_dir, account_name)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _delete_pending_auth(token_dir: Path, account_name: str) -> None:
    path = _pending_auth_path(token_dir, account_name)
    try:
        if path.is_file():
            path.unlink()
    except OSError:
        pass


def _list_pending_auth_accounts(token_dir: Path) -> list[str]:
    """Account names that have an in-flight headless pending_*.json record."""
    if not token_dir.is_dir():
        return []
    names: list[str] = []
    try:
        for path in sorted(token_dir.glob("pending_*.json")):
            # pending_<account>.json → <account>
            stem = path.stem  # pending_<account>
            if stem.startswith("pending_"):
                names.append(stem[len("pending_") :].lower())
    except OSError:
        return []
    return names


def _start_headless_login(
    creds: dict[str, str],
    account_name: str,
    token_dir: Path,
    *,
    scopes: str = _SCOPES,
    ttl_seconds: int = 1200,
) -> dict[str, Any]:
    """Begin a link-based OAuth flow — returns an auth URL, opens nothing."""
    name = account_name.strip().lower()
    _delete_pending_auth(token_dir, name)
    state = secrets.token_urlsafe(24)
    verifier, challenge = _pkce_pair()
    auth_url = _build_authorize_url(
        creds, state=state, code_challenge=challenge, scopes=scopes
    )
    record = _save_pending_auth(
        token_dir,
        name,
        state=state,
        code_verifier=verifier,
        ttl_seconds=ttl_seconds,
    )
    return {
        "status": "awaiting_authorization",
        "account_name": name,
        "auth_url": auth_url,
        "expires_at": record["expires_at"],
        "instructions": (
            "Open this link on your phone, sign in to the Google account you want "
            "to link, and tap Allow. The page will then fail to load "
            "(http://localhost:8080/callback only exists on aanya's machine — that "
            "is EXPECTED and fine). Copy the ENTIRE URL from your phone's address "
            "bar (it starts with http://localhost:8080/callback?code=...) and paste "
            "it back into chat here. No browser was opened on the server."
        ),
    }


def _parse_callback_or_code(
    callback_or_code: str,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Return (code, state, error, error_description) from a pasted URL or bare code."""
    raw = (callback_or_code or "").strip()
    if not raw:
        return None, None, None, None

    looks_like_url = (
        raw.startswith("http://")
        or raw.startswith("https://")
        or ("code=" in raw)
        or ("error=" in raw)
    )
    if looks_like_url:
        # Allow a bare query string ("?code=...&state=...") as well as a full URL.
        to_parse = raw if "://" in raw else ("http://localhost/callback" + (
            raw if raw.startswith("?") else ("?" + raw)
        ))
        parsed = urlparse(to_parse)
        qs = urllib.parse.parse_qs(parsed.query)
        code = (qs.get("code") or [None])[0]
        state = (qs.get("state") or [None])[0]
        error = (qs.get("error") or [None])[0]
        error_description = (qs.get("error_description") or [None])[0]
        return code, state, error, error_description

    return raw, None, None, None


def _complete_headless_login(
    creds: dict[str, str],
    account_name: str,
    token_dir: Path,
    callback_or_code: str,
    *,
    scopes: str = _SCOPES,  # noqa: ARG001 — kept for API symmetry with start
    exchange: Callable[..., dict[str, Any]],
    store: Callable[[str, dict[str, Any]], Any],
    verify_profile: Callable[[str, dict[str, str]], dict[str, Any]],
    ttl_seconds: int = 1200,  # noqa: ARG001 — expiry is on the pending record
) -> dict[str, Any]:
    """Finish a link-based OAuth flow from a pasted redirect URL or bare code."""
    del scopes, ttl_seconds  # API symmetry only
    name = account_name.strip().lower()
    code, pasted_state, error, error_description = _parse_callback_or_code(
        callback_or_code
    )

    if error:
        desc = error_description or error
        raise RuntimeError(
            f"Google authorization was denied or failed ({error}): {desc}"
        )

    pending = _load_pending_auth(token_dir, name)
    if not pending:
        raise RuntimeError(
            f"no pending link for Google account '{name}'. Start a new one with "
            "action='start_headless_login' (or login with headless=True) and paste "
            "back the redirect URL when done."
        )

    expires_at = float(pending.get("expires_at") or 0)
    if time.time() > expires_at:
        _delete_pending_auth(token_dir, name)
        raise RuntimeError(
            f"the pending link for '{name}' expired. Request a fresh one."
        )

    expected_state = pending.get("state") or ""
    if pasted_state is not None and pasted_state != expected_state:
        raise RuntimeError(
            f"state mismatch — the pasted URL does not match the pending link for "
            f"'{name}'. Paste the full URL from the address bar exactly as shown."
        )

    if not code:
        raise RuntimeError(
            "no authorization code found in the pasted URL. Paste the ENTIRE URL "
            "from the address bar."
        )

    verifier = pending.get("code_verifier") or ""
    try:
        payload = exchange(creds, code=code, code_verifier=verifier)
    except RuntimeError as exc:
        raise RuntimeError(
            "authorization code is invalid or was already used — paste a fresh "
            f"link ({exc})"
        ) from exc

    store(name, payload)
    _delete_pending_auth(token_dir, name)

    email: str | None = None
    note: str | None = None
    try:
        profile_info = verify_profile(name, creds)
        if isinstance(profile_info, dict):
            profile = profile_info.get("profile") or {}
            if isinstance(profile, dict):
                email = profile.get("email") or None
    except Exception as exc:  # noqa: BLE001 — linking succeeded; profile is best-effort
        note = f"linked, but could not fetch profile: {exc}"

    # This helper is shared with Classroom, whose tokens live in another
    # directory. Only the Gmail/Calendar cache is this module's to write.
    if token_dir == _TOKEN_DIR:
        _persist_account_email(name, email)

    # After store(), the token file (or in-memory merge) holds the refresh token.
    # For google_integration/classroom, store writes under token_dir via their
    # own _store_token; we can't read that file generically, so prefer the
    # exchange payload and treat a missing key as False.
    has_refresh = bool(payload.get("refresh_token"))

    tokens_hint = f"~/.aanya/{token_dir.name}/"
    email_part = email if email else "unknown"
    message = (
        f"Linked Google account '{name}' ({email_part}). "
        f"Tokens cached under {tokens_hint}; they will refresh automatically."
    )
    if note:
        message = f"{message} ({note})"

    return {
        "status": "authenticated",
        "account_name": name,
        "email": email,
        "has_refresh_token": has_refresh,
        "message": message,
    }


class _AuthCallbackHandler(http.server.BaseHTTPRequestHandler):
    """Captures ?code= / ?error= from the OAuth redirect."""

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


def _run_auth_code_flow(
    creds: dict[str, str],
    *,
    browser: str | None = None,
) -> dict[str, Any]:
    """Open the browser, capture the auth code, exchange it for tokens."""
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
        _open_authorize_url(authorize_url, browser=browser)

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
        # Do NOT call server.shutdown() — that only works with serve_forever();
        # with a manual handle_request() loop it blocks forever.
        done.set()
        thread.join(timeout=3)
        try:
            server.server_close()
        except Exception:  # noqa: BLE001
            pass


def _serve_link_login(
    creds: dict[str, str],
    account_name: str,
    token_dir: Path,
    server: http.server.HTTPServer,
    done: threading.Event,
    *,
    code_verifier: str,
    timeout_seconds: int = _AUTH_TIMEOUT_SECONDS,
) -> None:
    """Daemon-thread body for link-based login (open_browser=False).

    Serves the localhost callback until Google redirects back to it (or the
    timeout elapses), then exchanges the code for tokens, caches them for
    ``account_name`` and closes the server. This runs in the background AFTER
    the dispatcher has already returned the auth URL, so the manager can open
    that URL in any browser on this machine and the flow completes by itself —
    nothing needs to be pasted back.
    """
    deadline = time.monotonic() + timeout_seconds
    try:
        while not done.is_set():
            if time.monotonic() >= deadline:
                print(
                    f"[google oauth] link login for '{account_name}' timed out after "
                    f"{timeout_seconds}s — callback listener closed. Start a fresh "
                    "login if you still want to link it.",
                    file=sys.stderr,
                )
                return
            try:
                server.handle_request()
            except OSError:
                return
        result = _AuthCallbackHandler.result or {}
        if result.get("error"):
            desc = result.get("error_description") or result["error"]
            print(
                f"[google oauth] link login for '{account_name}' failed: {desc}",
                file=sys.stderr,
            )
            return
        code = result.get("code")
        if not code:
            print(
                f"[google oauth] link login for '{account_name}' failed: "
                "no authorization code in callback",
                file=sys.stderr,
            )
            return
        payload = _exchange_code(creds, code=code, code_verifier=code_verifier)
        _store_token(account_name, payload)
        _delete_pending_auth(token_dir, account_name)
        print(
            f"[google oauth] link login complete: account '{account_name}' linked "
            "and tokens cached.",
            file=sys.stderr,
        )
    except Exception as exc:  # noqa: BLE001 — background thread must not die loudly
        print(
            f"[google oauth] link login for '{account_name}' errored: {exc}",
            file=sys.stderr,
        )
    finally:
        try:
            server.server_close()
        except Exception:  # noqa: BLE001
            pass


def _start_link_login(
    creds: dict[str, str],
    account_name: str,
    token_dir: Path,
    *,
    scopes: str = _SCOPES,
    ttl_seconds: int = 1200,
    wait_seconds: int = _AUTH_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Begin a no-browser link login — return the auth URL immediately.

    Frees the redirect port, binds the localhost callback server and serves it
    on a background daemon thread (see ``_serve_link_login``), and writes the
    usual pending_<account>.json record (so ``complete_headless_login`` paste-
    back still works as a fallback). Opens NOTHING. The caller (orchestrator
    manager) is expected to open ``auth_url`` in a browser of its choice right
    after this returns; once the user authorizes, Google's redirect hits the
    background listener and the flow completes by itself. If no callback
    arrives within ``wait_seconds`` the listener closes itself.
    """
    name = account_name.strip().lower()
    host, port, path = _parse_redirect_uri(creds["redirect_uri"])
    bind_host = "127.0.0.1" if host in ("localhost", "127.0.0.1") else host

    _delete_pending_auth(token_dir, name)
    state = secrets.token_urlsafe(24)
    verifier, challenge = _pkce_pair()
    auth_url = _build_authorize_url(
        creds, state=state, code_challenge=challenge, scopes=scopes
    )
    record = _save_pending_auth(
        token_dir,
        name,
        state=state,
        code_verifier=verifier,
        ttl_seconds=ttl_seconds,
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
        _delete_pending_auth(token_dir, name)
        raise RuntimeError(
            f"could not start OAuth callback server on {bind_host}:{port}: {exc}. "
            "Another Google login may already be in progress — wait for it or retry."
        ) from exc
    server.timeout = 1.0

    threading.Thread(
        target=_serve_link_login,
        args=(creds, name, token_dir, server, done),
        kwargs={"code_verifier": verifier, "timeout_seconds": wait_seconds},
        name=f"google-oauth-link-{name}",
        daemon=True,
    ).start()

    return {
        "status": "awaiting_authorization",
        "mode": "link_auto",
        "account_name": name,
        "auth_url": auth_url,
        "callback": creds["redirect_uri"],
        "listener": "listening",
        "expires_at": record["expires_at"],
        "instructions": (
            "No browser was opened by the tool. Open the auth_url yourself in "
            "whichever browser is wanted (e.g. Safari or Chrome) so the user can "
            "sign in. The OAuth callback listener is already running on this "
            "machine, so once the user authorizes, the flow completes by itself — "
            f"the token is cached for '{name}' and the account will show in "
            "list_accounts. No paste-back is needed. (If the link is opened "
            "somewhere that cannot reach this machine's localhost, paste the "
            "redirect URL back into complete_headless_login as a fallback.)"
        ),
    }


def _login(
    account_name: str,
    creds: dict[str, str],
    *,
    browser: str | None = None,
) -> dict[str, Any]:
    payload = _run_auth_code_flow(creds, browser=browser)
    _store_token(account_name, payload)
    email: str | None = None
    try:
        profile_info = _get_profile(account_name, creds)
        profile = profile_info.get("profile") if isinstance(profile_info, dict) else None
        if isinstance(profile, dict):
            found = profile.get("email")
            email = found if isinstance(found, str) else None
    except Exception:  # noqa: BLE001 — sign-in already succeeded; email is best-effort
        email = None
    _persist_account_email(account_name, email)
    return {
        "account": account_name,
        "status": "authenticated",
        "message": (
            f"Signed in to Google account '{account_name}'. "
            "Tokens cached for reuse; they will refresh automatically."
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
        "message": f"Cleared cached tokens for '{account_name}'.",
    }


def _delink_account(account_name: str) -> dict[str, Any]:
    """Remove a named account's token file and in-memory cache entry."""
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
            "Cached tokens and local data for this account have been removed."
        ),
        "token_file_removed": had_file,
        "cache_cleared": had_cache or had_file,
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
            _delete_cached_tokens(account_name)

    if not interactive:
        raise RuntimeError(
            f"not_authenticated: Google account '{account_name}' has no valid cached "
            f"sign-in yet. To fix this, call THIS tool yourself with action='login' and "
            f"account_name='{account_name}' — that opens a browser for the user to sign in "
            "once — then retry the original request. Do not ask the user to run anything."
        )

    if _auto_headless():
        raise RuntimeError(
            f"not_authenticated: Google account '{account_name}' has no valid cached "
            "sign-in and this machine is headless — call THIS tool yourself with "
            f"action='start_headless_login' and account_name='{account_name}', show the "
            "returned auth_url to the user, and when they paste back the redirect URL "
            "call action='complete_headless_login' with callback=<the pasted URL>. "
            "Do not open a browser here."
        )

    payload = _run_auth_code_flow(creds)
    return _store_token(account_name, payload)


def _invalidate_access_token(account_name: str) -> None:
    cached = _load_cached_tokens(account_name)
    if not cached:
        return
    cached = dict(cached)
    cached.pop("access_token", None)
    cached["expires_at"] = 0
    _persist_tokens(account_name, cached)


def _google_request(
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
            return _google_request(
                account_name,
                creds,
                method,
                url,
                query=query,
                json_body=json_body,
                _retried=True,
            )
        raise


def _normalize_limit(limit: Any) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return 10
    return max(1, min(value, 100))


def _resolve_label(folder: str | None) -> str:
    raw = (folder or "INBOX").strip() or "INBOX"
    key = raw.lower()
    return _FOLDER_LABELS.get(key, raw.upper())


def _header_map(headers: list[dict[str, Any]] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for h in headers or []:
        name = (h.get("name") or "").lower()
        if name and name not in out:
            out[name] = h.get("value") or ""
    return out


_MAX_BODY_BYTES = 1_000_000
_DEFAULT_DOWNLOAD_DIR = "/tmp/gmail_attachments"


def _b64_decode_gmail(data: str) -> bytes:
    """Decode Gmail body/attachment payloads (URL-safe or standard base64)."""
    raw = (data or "").encode("ascii")
    padded = raw + b"=" * ((4 - len(raw) % 4) % 4)
    try:
        return base64.urlsafe_b64decode(padded)
    except Exception:
        return base64.b64decode(padded)


def _decode_part_text(data: str) -> str:
    return _b64_decode_gmail(data).decode("utf-8", errors="replace")


def _safe_filename(name: str) -> str:
    base = Path(str(name or "").replace("\\", "/")).name.strip()
    base = base.replace("\x00", "")
    if not base or base in {".", ".."}:
        return "attachment"
    return base


def _unique_path(directory: Path, filename: str) -> Path:
    dest = directory / filename
    if not dest.exists():
        return dest
    stem, suffix = dest.stem, dest.suffix
    n = 1
    while True:
        candidate = directory / f"{stem}_{n}{suffix}"
        if not candidate.exists():
            return candidate
        n += 1


def _part_is_attachment(part: dict[str, Any]) -> bool:
    filename = (part.get("filename") or "").strip()
    body = part.get("body") if isinstance(part.get("body"), dict) else {}
    headers = _header_map(part.get("headers") if isinstance(part.get("headers"), list) else None)
    disposition = (headers.get("content-disposition") or "").strip().lower()
    disp_type = disposition.split(";", 1)[0].strip()
    if filename and body.get("attachmentId"):
        return True
    if disp_type == "attachment":
        return True
    return False


def _walk_mime(
    part: dict[str, Any],
    *,
    text_parts: list[str],
    html_parts: list[str],
    attachment_parts: list[dict[str, Any]],
) -> None:
    if not isinstance(part, dict):
        return
    body = part.get("body") if isinstance(part.get("body"), dict) else {}
    mime = (part.get("mimeType") or "").lower()
    if _part_is_attachment(part):
        attachment_parts.append(part)
    elif mime == "text/plain" and body.get("data"):
        text_parts.append(_decode_part_text(str(body["data"])))
    elif mime == "text/html" and body.get("data"):
        html_parts.append(_decode_part_text(str(body["data"])))
    for child in part.get("parts") or []:
        if isinstance(child, dict):
            _walk_mime(
                child,
                text_parts=text_parts,
                html_parts=html_parts,
                attachment_parts=attachment_parts,
            )


def _maybe_cap_body(text: str, notes: list[str], label: str) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= _MAX_BODY_BYTES:
        return text
    notes.append(
        f"{label} truncated from {len(encoded)} bytes to {_MAX_BODY_BYTES} bytes."
    )
    return encoded[:_MAX_BODY_BYTES].decode("utf-8", errors="replace")


def _save_attachment(
    account_name: str,
    creds: dict[str, str],
    message_id: str,
    part: dict[str, Any],
    download_dir: Path,
) -> dict[str, Any]:
    filename = _safe_filename(part.get("filename") or "")
    mime_type = part.get("mimeType") or "application/octet-stream"
    body = part.get("body") if isinstance(part.get("body"), dict) else {}
    attachment_id = body.get("attachmentId")
    raw: bytes | None = None
    err: str | None = None

    if attachment_id:
        try:
            data = _google_request(
                account_name,
                creds,
                "GET",
                (
                    f"{_GMAIL_BASE}/users/me/messages/"
                    f"{urllib.parse.quote(message_id)}/attachments/"
                    f"{urllib.parse.quote(str(attachment_id))}"
                ),
            )
            payload = data.get("data") if isinstance(data, dict) else None
            if not payload:
                err = "attachment API response missing data field"
            else:
                raw = _b64_decode_gmail(str(payload))
        except RuntimeError as exc:
            err = str(exc)
    elif body.get("data"):
        raw = _b64_decode_gmail(str(body["data"]))
    else:
        err = "no attachmentId or inline data on this part"

    record: dict[str, Any] = {
        "filename": filename,
        "mime_type": mime_type,
        "size_bytes": body.get("size") if body.get("size") is not None else None,
        "saved_path": None,
    }
    if err:
        record["error"] = err
        return record

    dest = _unique_path(download_dir, filename)
    dest.write_bytes(raw or b"")
    record["size_bytes"] = len(raw or b"")
    record["saved_path"] = str(dest)
    return record


def _get_message(
    account_name: str,
    creds: dict[str, str],
    message_id: str,
    download_dir: str | None,
) -> dict[str, Any]:
    mid = (message_id or "").strip()
    if not mid:
        raise RuntimeError("error: message_id is required for get_message")

    dest_dir = Path(
        (download_dir or "").strip() or _DEFAULT_DOWNLOAD_DIR
    )
    dest_dir.mkdir(parents=True, exist_ok=True)

    msg = _google_request(
        account_name,
        creds,
        "GET",
        f"{_GMAIL_BASE}/users/me/messages/{urllib.parse.quote(mid)}",
        query={"format": "full"},
    )
    if not isinstance(msg, dict):
        raise RuntimeError("error: unexpected Gmail message response")

    payload = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
    raw_headers = payload.get("headers") if isinstance(payload.get("headers"), list) else []
    headers_list = [
        {"name": h.get("name") or "", "value": h.get("value") or ""}
        for h in raw_headers
        if isinstance(h, dict)
    ]
    hmap = _header_map(raw_headers)

    text_parts: list[str] = []
    html_parts: list[str] = []
    attachment_parts: list[dict[str, Any]] = []
    _walk_mime(
        payload,
        text_parts=text_parts,
        html_parts=html_parts,
        attachment_parts=attachment_parts,
    )

    notes: list[str] = []
    body_text = _maybe_cap_body("\n\n".join(text_parts), notes, "body_text")
    body_html = _maybe_cap_body("\n".join(html_parts), notes, "body_html")
    if not body_text and body_html:
        notes.append("HTML-only email: body_text is empty.")
    if not attachment_parts:
        notes.append("No attachments on this message.")

    attachments = [
        _save_attachment(account_name, creds, mid, part, dest_dir)
        for part in attachment_parts
    ]

    date_raw = hmap.get("date", "")
    date_iso = date_raw
    if date_raw:
        try:
            date_iso = parsedate_to_datetime(date_raw).isoformat()
        except (TypeError, ValueError, IndexError):
            pass
    elif msg.get("internalDate"):
        try:
            ms = int(msg["internalDate"])
            date_iso = datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()
        except (TypeError, ValueError, OSError):
            date_iso = str(msg.get("internalDate") or "")

    return {
        "account": account_name,
        "message_id": msg.get("id") or mid,
        "thread_id": msg.get("threadId"),
        "internal_date": msg.get("internalDate"),
        "date": date_iso,
        "headers": headers_list,
        "subject": hmap.get("subject") or "(no subject)",
        "from": hmap.get("from") or "",
        "to": hmap.get("to") or "",
        "body_text": body_text,
        "body_html": body_html,
        "attachments": attachments,
        "note": " ".join(notes).strip(),
    }


def _summarize_gmail_message(msg: dict[str, Any]) -> dict[str, Any]:
    payload = msg.get("payload") or {}
    headers = _header_map(payload.get("headers"))
    date_raw = headers.get("date", "")
    date_iso = date_raw
    if date_raw:
        try:
            date_iso = parsedate_to_datetime(date_raw).isoformat()
        except (TypeError, ValueError, IndexError):
            pass
    return {
        "id": msg.get("id"),
        "threadId": msg.get("threadId"),
        "subject": headers.get("subject") or "(no subject)",
        "from": headers.get("from") or "",
        "date": date_iso,
        "snippet": msg.get("snippet") or "",
        "labelIds": msg.get("labelIds") or [],
    }


def _fetch_message_details(
    account_name: str,
    creds: dict[str, str],
    message_ids: list[str],
) -> list[dict[str, Any]]:
    emails: list[dict[str, Any]] = []
    # metadataHeaders is multi-valued — build the query string by hand.
    meta_q = urllib.parse.urlencode(
        [
            ("format", "metadata"),
            ("metadataHeaders", "From"),
            ("metadataHeaders", "Subject"),
            ("metadataHeaders", "Date"),
        ]
    )
    for mid in message_ids:
        detail = _google_request(
            account_name,
            creds,
            "GET",
            f"{_GMAIL_BASE}/users/me/messages/{urllib.parse.quote(mid)}?{meta_q}",
        )
        if isinstance(detail, dict):
            emails.append(_summarize_gmail_message(detail))
    return emails


def _list_message_ids(
    account_name: str,
    creds: dict[str, str],
    *,
    label: str | None = None,
    query: str | None = None,
    limit: int = 10,
) -> list[str]:
    params: dict[str, str] = {"maxResults": str(limit)}
    if label:
        params["labelIds"] = label
    if query:
        params["q"] = query
    data = _google_request(
        account_name,
        creds,
        "GET",
        f"{_GMAIL_BASE}/users/me/messages",
        query=params,
    )
    messages = data.get("messages") if isinstance(data, dict) else None
    if not messages:
        return []
    return [m["id"] for m in messages if isinstance(m, dict) and m.get("id")]


def _get_emails(
    account_name: str, creds: dict[str, str], folder: str | None, limit: int
) -> dict[str, Any]:
    label = _resolve_label(folder)
    try:
        ids = _list_message_ids(
            account_name, creds, label=label, limit=limit
        )
    except RuntimeError as exc:
        if "HTTP 404" in str(exc):
            return {
                "account": account_name,
                "folder": label,
                "count": 0,
                "emails": [],
                "message": "No emails found (folder empty or not found).",
            }
        raise

    if not ids:
        return {
            "account": account_name,
            "folder": label,
            "count": 0,
            "emails": [],
            "message": "No emails found.",
        }

    emails = _fetch_message_details(account_name, creds, ids)
    return {
        "account": account_name,
        "folder": label,
        "count": len(emails),
        "emails": emails,
    }


def _meet_link_from_event(ev: dict[str, Any]) -> str | None:
    hangout = ev.get("hangoutLink")
    if hangout:
        return hangout
    conference = ev.get("conferenceData") or {}
    for entry in conference.get("entryPoints") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("entryPointType") == "video" and entry.get("uri"):
            return entry["uri"]
        if entry.get("uri") and "meet.google.com" in str(entry.get("uri")):
            return entry["uri"]
    entry_points = conference.get("entryPoints") or []
    if entry_points and isinstance(entry_points[0], dict):
        return entry_points[0].get("uri")
    return None


def _summarize_calendar_event(ev: dict[str, Any]) -> dict[str, Any]:
    start = ev.get("start") or {}
    end = ev.get("end") or {}
    attendees_raw = ev.get("attendees") or []
    attendees = [
        a.get("email") or a.get("displayName")
        for a in attendees_raw
        if isinstance(a, dict)
    ]
    return {
        "id": ev.get("id"),
        "title": ev.get("summary") or "(no title)",
        "description": ev.get("description") or "",
        "start": start.get("dateTime") or start.get("date"),
        "end": end.get("dateTime") or end.get("date"),
        "attendees": [a for a in attendees if a],
        "location": ev.get("location"),
        "meet_link": _meet_link_from_event(ev),
        "htmlLink": ev.get("htmlLink"),
        "status": ev.get("status"),
    }


def _list_calendar_events(
    account_name: str,
    creds: dict[str, str],
    *,
    limit: int,
    time_min: str | None = None,
    time_max: str | None = None,
) -> list[dict[str, Any]]:
    query: dict[str, str] = {
        "maxResults": str(limit),
        "singleEvents": "true",
        "orderBy": "startTime",
    }
    if time_min:
        query["timeMin"] = time_min
    if time_max:
        query["timeMax"] = time_max

    data = _google_request(
        account_name,
        creds,
        "GET",
        f"{_CALENDAR_BASE}/calendars/primary/events",
        query=query,
    )
    items = data.get("items") if isinstance(data, dict) else None
    if not items:
        return []
    return [
        _summarize_calendar_event(ev)
        for ev in items
        if isinstance(ev, dict)
    ]


def _normalize_datetime(value: str) -> str:
    """Normalize a datetime string for Calendar API dateTime fields.

    Accepts ISO 8601 (with or without timezone). Bare local datetimes get a
    trailing Z so Google treats them as UTC.
    """
    raw = (value or "").strip().replace(" ", "T", 1)
    if not raw:
        raise ValueError("datetime value is empty")
    if _TZ_SUFFIX_RE.search(raw):
        return raw
    # Allow trailing 'Z' already handled; otherwise assume UTC.
    return raw + "Z"


def _parse_attendees(attendees: str | None) -> list[dict[str, str]]:
    if not attendees or not str(attendees).strip():
        return []
    emails: list[dict[str, str]] = []
    for part in str(attendees).split(","):
        email = part.strip()
        if email:
            emails.append({"email": email})
    return emails


def _get_calendar(
    account_name: str, creds: dict[str, str], limit: int
) -> dict[str, Any]:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        events = _list_calendar_events(
            account_name, creds, limit=limit, time_min=now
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

    result: dict[str, Any] = {
        "account": account_name,
        "count": len(events),
        "events": events,
    }
    if not events:
        result["message"] = "No upcoming calendar events found."
    return result


def _create_calendar_event(
    account_name: str,
    creds: dict[str, str],
    title: str,
    description: str | None,
    start_time: str,
    end_time: str,
    attendees: str | None,
) -> dict[str, Any]:
    start_iso = _normalize_datetime(start_time)
    end_iso = _normalize_datetime(end_time)
    body: dict[str, Any] = {
        "summary": title.strip(),
        "start": {"dateTime": start_iso},
        "end": {"dateTime": end_iso},
        "conferenceData": {
            "createRequest": {
                "requestId": secrets.token_hex(16),
                "conferenceSolutionKey": {"type": "hangoutsMeet"},
            }
        },
    }
    if description is not None and str(description).strip():
        body["description"] = str(description).strip()
    attendee_list = _parse_attendees(attendees)
    if attendee_list:
        body["attendees"] = attendee_list

    data = _google_request(
        account_name,
        creds,
        "POST",
        f"{_CALENDAR_BASE}/calendars/primary/events",
        query={"conferenceDataVersion": "1", "sendUpdates": "all"},
        json_body=body,
    )
    if not isinstance(data, dict):
        raise RuntimeError("unexpected response creating calendar event")

    event = _summarize_calendar_event(data)
    return {
        "account": account_name,
        "status": "created",
        "message": "Calendar event created with Google Meet link.",
        "event": event,
    }


def _list_meetings_by_day(
    account_name: str,
    creds: dict[str, str],
    date: str,
    limit: int,
) -> dict[str, Any]:
    day = (date or "").strip()
    if not _DATE_RE.match(day):
        raise ValueError(
            "date must be in YYYY-MM-DD format for list_meetings_by_day"
        )
    day_start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    day_end = day_start + timedelta(days=1)
    time_min = day_start.strftime("%Y-%m-%dT%H:%M:%SZ")
    time_max = day_end.strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        events = _list_calendar_events(
            account_name,
            creds,
            limit=limit,
            time_min=time_min,
            time_max=time_max,
        )
    except RuntimeError as exc:
        if "HTTP 404" in str(exc):
            return {
                "account": account_name,
                "date": day,
                "count": 0,
                "events": [],
                "message": f"No meetings found on {day}.",
            }
        raise

    result: dict[str, Any] = {
        "account": account_name,
        "date": day,
        "count": len(events),
        "events": events,
    }
    if not events:
        result["message"] = f"No meetings found on {day}."
    return result


def _list_all_meetings(
    account_name: str, creds: dict[str, str], limit: int
) -> dict[str, Any]:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        events = _list_calendar_events(
            account_name, creds, limit=limit, time_min=now
        )
    except RuntimeError as exc:
        if "HTTP 404" in str(exc):
            return {
                "account": account_name,
                "count": 0,
                "events": [],
                "message": "No upcoming meetings found.",
            }
        raise

    result: dict[str, Any] = {
        "account": account_name,
        "count": len(events),
        "events": events,
    }
    if not events:
        result["message"] = "No upcoming meetings found."
    return result


def _get_profile(account_name: str, creds: dict[str, str]) -> dict[str, Any]:
    data = _google_request(account_name, creds, "GET", _USERINFO_URL)
    if not isinstance(data, dict):
        return {"account": account_name, "profile": {}}
    return {
        "account": account_name,
        "profile": {
            "id": data.get("id"),
            "name": data.get("name"),
            "email": data.get("email"),
            "picture": data.get("picture"),
            "given_name": data.get("given_name"),
            "family_name": data.get("family_name"),
        },
    }


def _search_emails(
    account_name: str, creds: dict[str, str], query: str, limit: int
) -> dict[str, Any]:
    search_term = query.strip()
    ids = _list_message_ids(
        account_name, creds, query=search_term, limit=limit
    )
    if not ids:
        return {
            "account": account_name,
            "query": search_term,
            "count": 0,
            "emails": [],
            "message": (
                f"No emails matching '{search_term}'. "
                "Results are limited preview snippets due to Gmail API constraints."
            ),
        }

    emails = _fetch_message_details(account_name, creds, ids)
    return {
        "account": account_name,
        "query": search_term,
        "count": len(emails),
        "emails": emails,
        "note": (
            "Search results include limited preview snippets due to Gmail API constraints."
        ),
    }


def _normalize_addresses(value: Any) -> list[str]:
    """Accept a single address string or a list; strip and drop empties."""
    if value is None:
        return []
    if isinstance(value, str):
        parts = [value]
    elif isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        parts = [str(value)]
    out: list[str] = []
    for part in parts:
        addr = str(part).strip()
        if addr:
            out.append(addr)
    return out


def _send_email(
    account_name: str,
    creds: dict[str, str],
    to: list[str],
    subject: str,
    body: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    attachments: list[str] | None = None,
) -> dict[str, Any]:
    """Build an RFC 5322 MIME message and send via Gmail messages.send."""
    msg = MIMEMultipart()
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:
        msg["Bcc"] = ", ".join(bcc)
    msg["Subject"] = Header(subject, "utf-8")
    msg.attach(MIMEText(body, "plain", "utf-8"))

    attached_names: list[str] = []
    for path in attachments or []:
        p = Path(str(path))
        if not p.is_file():
            raise RuntimeError(f"attachment not found: {path}")
        try:
            file_bytes = p.read_bytes()
        except OSError as exc:
            raise RuntimeError(f"attachment not readable: {path} ({exc})") from exc

        guessed, _ = mimetypes.guess_type(str(p))
        content_type = guessed or "application/octet-stream"
        maintype, _, subtype = content_type.partition("/")
        if not subtype:
            maintype, subtype = "application", "octet-stream"
        part = MIMEBase(maintype, subtype)
        part.set_payload(file_bytes)
        encoders.encode_base64(part)
        filename = p.name
        part.add_header("Content-Disposition", "attachment", filename=filename)
        msg.attach(part)
        attached_names.append(filename)

    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
    data = _google_request(
        account_name,
        creds,
        "POST",
        f"{_GMAIL_BASE}/users/me/messages/send",
        json_body={"raw": raw},
    )
    if not isinstance(data, dict):
        raise RuntimeError("unexpected response sending email")

    result: dict[str, Any] = {
        "account": account_name,
        "to": to,
        "subject": subject,
        "message_id": data.get("id"),
        "message": "Email sent.",
    }
    if cc:
        result["cc"] = cc
    if bcc:
        result["bcc"] = bcc
    if attached_names:
        result["attachments"] = attached_names
        result["attachment_count"] = len(attached_names)
    return result


def _is_authenticated(cached: dict[str, Any] | None) -> bool:
    if not cached:
        return False
    return bool(
        (cached.get("expires_at", 0) > time.time() and cached.get("access_token"))
        or cached.get("refresh_token")
    )


# Shared by every live userinfo lookup inside one list_accounts call.
# Connectors give this probe 8s total, so the budget has to stay under that.
_LIST_IDENTITY_BUDGET_S = 5.0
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
    """Cached address, else one non-interactive userinfo read within the budget."""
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
            _USERINFO_URL,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        )
    except Exception:  # noqa: BLE001 — a status probe must not raise
        return None
    if not isinstance(data, dict):
        return None
    live = data.get("email")
    if not isinstance(live, str) or not live.strip():
        return None
    _persist_account_email(name, live)
    return live.strip()


def _list_accounts(creds: dict[str, str] | None) -> dict[str, Any]:
    """List logged-in Google accounts (token files), not OAuth client configs."""
    if creds is None:
        return {
            "count": 0,
            "accounts": [],
            "oauth_client_configured": False,
            "message": (
                "Google OAuth client not configured. Set GOOGLE_CLIENT_ID and "
                "GOOGLE_CLIENT_SECRET in the environment, then login with an "
                "account_name (e.g. 'personal' or 'work')."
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
            "No Google accounts signed in yet. Call login with an account_name "
            "(e.g. 'personal' or 'work') to sign in — the same GOOGLE_CLIENT_ID / "
            "GOOGLE_CLIENT_SECRET pair is used for every account."
        )
    return result


def _ok(data: dict[str, Any]) -> str:
    return json.dumps({"success": True, "data": data}, indent=2)


def _google_integration(
    action: str,
    account_name: str | None = None,
    folder: str | None = "INBOX",
    limit: int | str | None = 10,
    query: str | None = None,
    title: str | None = None,
    description: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    attendees: str | None = None,
    date: str | None = None,
    message_id: str | None = None,
    download_dir: str | None = None,
    browser: str | None = None,
    headless: bool | None = None,
    open_browser: bool | None = None,
    callback: str | None = None,
    to: str | list[str] | None = None,
    subject: str | None = None,
    body: str | None = None,
    cc: str | list[str] | None = None,
    bcc: str | list[str] | None = None,
    attachments: list[str] | None = None,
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
            return creds_or_err  # error string from _load_credentials

        if act == "start_headless_login":
            if account_name is None or not str(account_name).strip():
                return "error: account_name is required for start_headless_login"
            name = str(account_name).strip().lower()
            result = _start_headless_login(creds, name, _TOKEN_DIR)
            return _ok(result)

        if act == "complete_headless_login":
            if callback is None or not str(callback).strip():
                return (
                    "error: callback is required for complete_headless_login "
                    "(paste the full redirect URL from the address bar)"
                )
            if account_name is not None and str(account_name).strip():
                name = str(account_name).strip().lower()
            else:
                pending = _list_pending_auth_accounts(_TOKEN_DIR)
                if not pending:
                    return (
                        "error: no pending link found — start one with "
                        "start_headless_login first"
                    )
                if len(pending) > 1:
                    return (
                        "error: multiple pending Google links "
                        f"({', '.join(pending)}); pass account_name to pick one"
                    )
                name = pending[0]
            result = _complete_headless_login(
                creds,
                name,
                _TOKEN_DIR,
                str(callback),
                exchange=_exchange_code,
                store=_store_token,
                verify_profile=_get_profile,
            )
            return _ok(result)

        name = _resolve_account_name(account_name)
        lim = _normalize_limit(limit)

        if act == "login":
            if open_browser is False:
                # Link login: return the auth URL now; a background callback
                # listener (already bound) completes the flow once the manager
                # opens the URL in a browser on this machine. No browser is
                # opened here; `browser` and `headless` are ignored.
                result = _start_link_login(creds, name, _TOKEN_DIR)
            elif open_browser is True:
                # Explicitly interactive: always open a browser and wait.
                result = _login(name, creds, browser=browser)
            else:
                use_headless = (
                    headless is True
                    or (headless is None and _auto_headless())
                )
                if use_headless:
                    result = _start_headless_login(creds, name, _TOKEN_DIR)
                else:
                    result = _login(name, creds, browser=browser)
        elif act == "logout":
            result = _logout(name)
        elif act == "get_emails":
            result = _get_emails(name, creds, folder, lim)
        elif act in ("get_message", "get_email_full"):
            if not (message_id or "").strip():
                return "error: message_id is required for get_message"
            result = _get_message(name, creds, message_id or "", download_dir)
        elif act == "get_calendar":
            result = _get_calendar(name, creds, lim)
        elif act == "get_profile":
            result = _get_profile(name, creds)
        elif act == "search_emails":
            if not (query or "").strip():
                return "error: query is required for search_emails"
            result = _search_emails(name, creds, query or "", lim)
        elif act == "send_email":
            to_list = _normalize_addresses(to)
            if not to_list:
                return "error: to is required for send_email"
            if subject is None or not str(subject).strip():
                return "error: subject is required for send_email"
            if body is None or not str(body).strip():
                return "error: body is required for send_email"
            cc_list = _normalize_addresses(cc)
            bcc_list = _normalize_addresses(bcc)
            attach_list: list[str] | None = None
            if attachments is not None:
                if isinstance(attachments, str):
                    attach_list = [attachments]
                else:
                    attach_list = [str(p) for p in attachments]
            result = _send_email(
                name,
                creds,
                to_list,
                str(subject).strip(),
                str(body),
                cc=cc_list or None,
                bcc=bcc_list or None,
                attachments=attach_list,
            )
        elif act == "create_calendar_event":
            if not (title or "").strip():
                return "error: title is required for create_calendar_event"
            if not (start_time or "").strip():
                return "error: start_time is required for create_calendar_event"
            if not (end_time or "").strip():
                return "error: end_time is required for create_calendar_event"
            result = _create_calendar_event(
                name,
                creds,
                title or "",
                description,
                start_time or "",
                end_time or "",
                attendees,
            )
        elif act == "list_meetings_by_day":
            if not (date or "").strip():
                return "error: date is required for list_meetings_by_day (YYYY-MM-DD)"
            result = _list_meetings_by_day(name, creds, date or "", lim)
        elif act == "list_all_meetings":
            result = _list_all_meetings(name, creds, lim)
        else:
            return f"error: unhandled action: {act}"

        return _ok(result)
    except Exception as exc:  # noqa: BLE001 — never raise out of a tool handler
        msg = str(exc)
        if not msg.startswith("error:"):
            msg = f"error: {msg}"
        return msg


register(
    Tool(
        name="google_integration",
        description=(
            "Google integration for managing Gmail, Calendar, and Meet across "
            "multiple accounts. Uses one OAuth client (GOOGLE_CLIENT_ID / "
            "GOOGLE_CLIENT_SECRET) for all accounts; pass account_name to "
            "distinguish which Google identity to use. ALWAYS call "
            "action='list_accounts' first when the user asks which Google "
            "accounts are linked/available, or before mapping a vague account "
            "label to a real one — never answer from memory. Supports OAuth 2.0 "
            "delegated login, listing signed-in accounts, getting/sending emails, "
            "calendar events, creating meetings with Google Meet links, and "
            "searching Gmail. Tokens cached under ~/.aanya/google_tokens/. "
            "HEADLESS LINKING (server/phone): when this machine has no browser "
            "(auto-detected via AANYA_HEADLESS or non-macOS without DISPLAY) — or "
            "when asked — use action='start_headless_login' (account_name required) "
            "to get an auth URL to show the user; the user opens it on their own "
            "device, and when the localhost:8080 redirect fails to load they paste "
            "the ENTIRE address-bar URL back into chat. When the user pastes that "
            "URL (or a bare code), call action='complete_headless_login' with "
            "callback=<the pasted URL> and the same account_name. Tokens are then "
            "cached exactly like interactive login."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": (
                        "One of: 'list_accounts' (show signed-in accounts and "
                        "auth status), 'login' (open browser for OAuth sign-in, or "
                        "start headless link-based login when headless=true / "
                        "auto-detected; optional browser= to pick which macOS "
                        "browser app opens the sign-in page), or — with "
                        "open_browser=false — return an auth_url for the manager "
                        "to open itself (flow auto-completes; no browser opened "
                        "here), "
                        "'start_headless_login' (return an auth URL for the user to "
                        "open on their own device; requires account_name; no "
                        "browser opened here), 'complete_headless_login' (finish "
                        "headless linking with callback=<pasted redirect URL or "
                        "code>), "
                        "'logout' (clear cached tokens), 'delink_account' "
                        "(remove a named account's token file and cache; "
                        "requires account_name), 'get_emails' (list messages "
                        "in a folder, default INBOX), 'get_message' (fetch one "
                        "Gmail message in full including all headers, body, and "
                        "downloaded attachments; alias 'get_email_full'; "
                        "requires message_id), 'get_calendar' (list "
                        "upcoming calendar events), 'get_profile' (signed-in "
                        "user profile), 'search_emails' (search Gmail across "
                        "folders; requires query), 'send_email' (send an email "
                        "via Gmail; requires to, subject, body; optional cc, "
                        "bcc, attachments), 'create_calendar_event' "
                        "(create event with optional attendees and auto Google "
                        "Meet link; requires title, start_time, end_time), "
                        "'list_meetings_by_day' (events for a YYYY-MM-DD date; "
                        "requires date), 'list_all_meetings' (list upcoming "
                        "meetings/events)."
                    ),
                },
                "account_name": {
                    "type": "string",
                    "description": (
                        "Label for which Google identity to use (e.g. 'personal', "
                        "'work'). Case-insensitive. Same OAuth client credentials "
                        "for every account; tokens are stored per name. If "
                        "omitted, uses the first signed-in account, or 'default'."
                    ),
                },
                "browser": {
                    "type": "string",
                    "description": (
                        "Optional. Only for action='login' when a browser is "
                        "actually opened (open_browser is not false). macOS "
                        "application name of the browser that should open the "
                        "Google sign-in page (e.g. 'Google Chrome', 'Safari', "
                        "'Firefox', 'Opera', 'Opera GX', 'Microsoft Edge', "
                        "'Brave', 'Arc', 'Zen Browser'). Uses `open -a`. If "
                        "omitted, uses the system default browser. If the named "
                        "app is not installed, warns and falls back to the "
                        "default."
                    ),
                },
                "headless": {
                    "type": "boolean",
                    "description": (
                        "Optional. For action='login'. true → always use headless "
                        "link-based login (no browser, no port 8080); false → "
                        "always open a browser; omitted → auto-detect (headless "
                        "on servers without a display, interactive on a Mac). "
                        "Ignored when open_browser is set."
                    ),
                },
                "open_browser": {
                    "type": "boolean",
                    "description": (
                        "Optional. For action='login'. false → do NOT open any browser here (no browser); start a "
                        "link login and return the full Google authorization URL (data.auth_url) "
                        "immediately, with a background localhost callback listener already running, so "
                        "the flow completes by itself once the manager opens that URL in a browser on "
                        "this machine (Safari/Chrome etc.) — the account then shows in list_accounts. "
                        "The `browser` and `headless` params are ignored in this mode. true → always "
                        "open the browser and wait for the callback (interactive). Omitted (default) → "
                        "current auto behavior: paste-back headless login on servers, interactive "
                        "browser open on a Mac (see headless)."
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
                "folder": {
                    "type": "string",
                    "description": (
                        "Gmail folder for get_emails (e.g. 'INBOX', 'SENT', "
                        "'DRAFT', 'TRASH'). Defaults to 'INBOX'."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": (
                        "Max results for get_emails, get_calendar, "
                        "list_meetings_by_day, or list_all_meetings "
                        "(default 10, max 100)."
                    ),
                },
                "query": {
                    "type": "string",
                    "description": (
                        "Search text for search_emails (searches across all "
                        "Gmail folders)."
                    ),
                },
                "title": {
                    "type": "string",
                    "description": (
                        "Event title for create_calendar_event (required)."
                    ),
                },
                "description": {
                    "type": "string",
                    "description": (
                        "Optional event description for create_calendar_event."
                    ),
                },
                "start_time": {
                    "type": "string",
                    "description": (
                        "Event start for create_calendar_event. ISO 8601 "
                        "(e.g. '2024-01-15T10:00:00' or with timezone)."
                    ),
                },
                "end_time": {
                    "type": "string",
                    "description": (
                        "Event end for create_calendar_event. ISO 8601 "
                        "(e.g. '2024-01-15T11:00:00' or with timezone)."
                    ),
                },
                "attendees": {
                    "type": "string",
                    "description": (
                        "Optional comma-separated attendee emails for "
                        "create_calendar_event "
                        "(e.g. 'alice@example.com,bob@example.com')."
                    ),
                },
                "date": {
                    "type": "string",
                    "description": (
                        "Day to list for list_meetings_by_day, as YYYY-MM-DD "
                        "(required for that action)."
                    ),
                },
                "message_id": {
                    "type": "string",
                    "description": (
                        "Gmail message id for get_message / get_email_full "
                        "(required for that action)."
                    ),
                },
                "download_dir": {
                    "type": "string",
                    "description": (
                        "Absolute directory to save get_message attachments. "
                        "Created if missing. Defaults to /tmp/gmail_attachments."
                    ),
                },
                "to": {
                    "type": ["string", "array"],
                    "items": {"type": "string"},
                    "description": (
                        "Recipient email address(es) for send_email. A single "
                        "address string or a list of addresses (required)."
                    ),
                },
                "subject": {
                    "type": "string",
                    "description": (
                        "Email subject for send_email (required)."
                    ),
                },
                "body": {
                    "type": "string",
                    "description": (
                        "Plain-text email body for send_email (required)."
                    ),
                },
                "cc": {
                    "type": ["string", "array"],
                    "items": {"type": "string"},
                    "description": (
                        "Optional Cc address(es) for send_email. A single "
                        "address string or a list of addresses."
                    ),
                },
                "bcc": {
                    "type": ["string", "array"],
                    "items": {"type": "string"},
                    "description": (
                        "Optional Bcc address(es) for send_email. A single "
                        "address string or a list of addresses."
                    ),
                },
                "attachments": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional list of absolute local file paths to attach "
                        "for send_email."
                    ),
                },
            },
            "required": ["action"],
        },
        handler=_google_integration,
    )
)
