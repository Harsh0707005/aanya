"""Gmail push-notification watcher via IMAP IDLE — a genuinely long-lived
push connection, not polling: the server holds the connection open and sends
an untagged `* n EXISTS` line the instant new mail arrives in the watched
folder. Python's imaplib has no built-in IDLE support, so this speaks the
handful of raw IDLE/DONE lines directly over the connection's own socket —
the same small recipe every bare-imaplib IDLE implementation uses.

Reuses google_integration's shared OAuth client (GOOGLE_CLIENT_ID/SECRET)
and its OAuth-exchange helpers, but keeps its OWN token file
(~/.aanya/google_tokens/<account>.imap.json) rather than broadening that
module's scope, because IMAP over XOAUTH2 needs the full
`https://mail.google.com/` scope — the Gmail-API tool's own login only
requests gmail.readonly/gmail.send (REST-API scopes; not enough for raw
IMAP). Duplicating the small token-exchange/refresh calls here (not the
whole browser-login dance, which IS imported) rather than widening a shared
file's scope for every other Gmail feature matches this project's existing
convention of deliberate duplication across files over reaching into an
unrelated shared boundary (see e.g. the PWA's /transcribe endpoint
duplicating STT's non-speech guard instead of importing the PCM16-specific
helper).

Two prerequisites only the user can do:
  1. IMAP must be enabled on the Gmail account itself (Gmail Settings ->
     "Forwarding and POP/IMAP" -> Enable IMAP) — a mailbox setting, separate
     from OAuth.
  2. The one-time IMAP-scope sign-in this module's `preflight()` opens in a
     browser (broader than whatever scope the account may already have
     granted the regular google_integration tool).
"""

from __future__ import annotations

import base64
import email
import http.server
import imaplib
import json
import secrets
import select
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from ...tools.google_integration import (
    _AuthCallbackHandler,
    _AUTH_TIMEOUT_SECONDS as _GOOGLE_AUTH_TIMEOUT,
    _ensure_port_free,
    _exchange_code,
    _load_credentials,
    _open_authorize_url,
    _parse_redirect_uri,
    _pkce_pair,
    _request_refresh_token,
    _serve_until_done,
)
from ... import credentials
from ..base import BaseWatcher, register_watcher_type

_TOKEN_DIR = credentials.UserDataDir("google_tokens")  # per-user in production, like google_integration
_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
# openid+email so the token exchange's id_token tells us the actual mailbox
# address, needed for XOAUTH2's `user=` field — mail.google.com is what
# actually grants IMAP.
_IMAP_SCOPES = "https://mail.google.com/ openid email"
_IDLE_RENEW_SECONDS = 25 * 60  # Gmail drops an outstanding IDLE after ~29 minutes
_IMAP_HOST = "imap.gmail.com"


# --------------------------------------------------------------------- auth


def _imap_token_path(account_name: str) -> Path:
    return _TOKEN_DIR / f"{account_name.strip().lower()}.imap.json"


def _load_imap_token(account_name: str) -> dict | None:
    path = _imap_token_path(account_name)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _save_imap_token(account_name: str, data: dict) -> None:
    _TOKEN_DIR.mkdir(parents=True, exist_ok=True)
    path = _imap_token_path(account_name)
    path.write_text(json.dumps(data), encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _email_from_id_token(id_token: str) -> str | None:
    try:
        payload_b64 = id_token.split(".")[1]
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        return payload.get("email")
    except Exception:
        return None


def _store_imap_token(account_name: str, payload: dict) -> dict:
    expires_in = int(payload.get("expires_in", 3600))
    entry = {"access_token": payload["access_token"], "expires_at": time.time() + max(expires_in - 60, 0)}
    prior = _load_imap_token(account_name) or {}
    if payload.get("refresh_token"):
        entry["refresh_token"] = payload["refresh_token"]
    elif prior.get("refresh_token"):
        entry["refresh_token"] = prior["refresh_token"]
    email_addr = _email_from_id_token(payload["id_token"]) if payload.get("id_token") else None
    entry["email"] = email_addr or prior.get("email")
    _save_imap_token(account_name, entry)
    return entry


def _build_authorize_url_imap(creds: dict, *, state: str, code_challenge: str) -> str:
    params = {
        "client_id": creds["client_id"],
        "response_type": "code",
        "redirect_uri": creds["redirect_uri"],
        "scope": _IMAP_SCOPES,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "consent select_account",
    }
    return _AUTHORIZE_URL + "?" + urllib.parse.urlencode(params)


def _run_imap_auth_code_flow(creds: dict) -> dict:
    """Open the browser, capture the auth code, exchange it for IMAP-scoped
    tokens. Mirrors google_integration._run_auth_code_flow exactly, just
    against `_build_authorize_url_imap` instead of the module's own scope."""
    host, port, path = _parse_redirect_uri(creds["redirect_uri"])
    bind_host = "127.0.0.1" if host in ("localhost", "127.0.0.1") else host

    state = secrets.token_urlsafe(24)
    verifier, challenge = _pkce_pair()
    authorize_url = _build_authorize_url_imap(creds, state=state, code_challenge=challenge)

    done = threading.Event()
    _AuthCallbackHandler.expected_path = path
    _AuthCallbackHandler.expected_state = state
    _AuthCallbackHandler.result = None
    _AuthCallbackHandler.done_event = done

    _ensure_port_free(port)

    try:
        server = http.server.HTTPServer((bind_host, port), _AuthCallbackHandler)
    except OSError as exc:
        raise RuntimeError(f"could not start OAuth callback server on {bind_host}:{port}: {exc}") from exc

    server.timeout = 1.0
    thread = threading.Thread(target=_serve_until_done, args=(server, done), daemon=True)
    thread.start()
    try:
        _open_authorize_url(authorize_url)
        if not done.wait(timeout=_GOOGLE_AUTH_TIMEOUT):
            raise RuntimeError(
                f"login timed out after {_GOOGLE_AUTH_TIMEOUT}s waiting for the browser callback. "
                f"Open this URL and sign in, then retry: {authorize_url}"
            )
        result = _AuthCallbackHandler.result or {}
        if result.get("error"):
            raise RuntimeError(f"login failed: {result.get('error_description') or result['error']}")
        code = result.get("code")
        if not code:
            raise RuntimeError("login failed: no authorization code received")
        return _exchange_code(creds, code=code, code_verifier=verifier)
    finally:
        done.set()
        thread.join(timeout=3)
        try:
            server.server_close()
        except Exception:
            pass


def _get_imap_token(account_name: str, creds: dict, *, interactive: bool) -> dict:
    """Returns a token dict with 'access_token' + 'email', or raises
    RuntimeError. `interactive=False` (used from the watcher's own run loop)
    never opens a browser — a background thread hanging on user input would
    be a real bug, not a convenience."""
    cached = _load_imap_token(account_name)
    now = time.time()
    if cached and cached.get("access_token") and cached.get("expires_at", 0) > now and cached.get("email"):
        return cached
    if cached and cached.get("refresh_token"):
        try:
            payload = _request_refresh_token(creds, cached["refresh_token"])
            entry = _store_imap_token(account_name, payload)
            if entry.get("email"):
                return entry
        except RuntimeError:
            pass
    if not interactive:
        raise RuntimeError(
            f"not_authenticated: Gmail account '{account_name}' has no IMAP-scoped sign-in yet. "
            "Recreate this watcher (manage_watchers action='create') to trigger the one-time "
            "IMAP sign-in — it needs the full mail scope, separate from the regular Google "
            "integration login."
        )
    payload = _run_imap_auth_code_flow(creds)
    return _store_imap_token(account_name, payload)


def _xoauth2_string(email_addr: str, access_token: str) -> str:
    return f"user={email_addr}\x01auth=Bearer {access_token}\x01\x01"


# --------------------------------------------------------------------- IDLE


def _idle_once(imap: imaplib.IMAP4_SSL, deadline: float, stop_event: threading.Event) -> str:
    """Issue IDLE, block until new mail arrives, `stop_event` fires, or
    `deadline` (monotonic) passes — renewing before Gmail's own ~29 minute
    IDLE limit — then send DONE. Returns 'exists' | 'timeout' | 'stopped' |
    'closed'.

    Polls socket readability with `select.select` rather than setting a
    timeout on the SSL socket directly: Python's ssl module permanently
    marks an SSLSocket as "timed out" after its FIRST read timeout, so every
    read after that raises `OSError: cannot read from timed out object`
    instead of `socket.timeout` — which killed the IDLE loop on its second
    poll, every time. The socket stays in blocking mode with no timeout set
    on it at all; `imap.readline()` is only called once `select` has
    confirmed data is actually waiting, so it never blocks long enough to
    matter.
    """
    tag = f"IA{int(time.time() * 1000) % 1_000_000}".encode()
    imap.send(tag + b" IDLE\r\n")
    line = imap.readline()
    if not line.startswith(b"+"):
        raise RuntimeError(f"IDLE not accepted by server: {line!r}")

    sock = imap.sock
    result = "timeout"
    try:
        while True:
            if stop_event.is_set():
                result = "stopped"
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                result = "timeout"
                break
            readable, _, _ = select.select([sock], [], [], min(remaining, 1.0))
            if not readable:
                continue
            raw = imap.readline()
            if not raw:
                result = "closed"
                break
            if b"EXISTS" in raw or b"RECENT" in raw:
                result = "exists"
                break
    finally:
        try:
            imap.send(b"DONE\r\n")
            for _ in range(5):
                resp = imap.readline()
                if not resp or resp.startswith(tag):
                    break
        except Exception:
            pass
    return result


def _fetch_summary(imap: imaplib.IMAP4_SSL, uid: bytes, account: str, folder: str) -> dict:
    # BODY.PEEK never marks the message as read.
    typ, data = imap.fetch(uid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
    headers = ""
    if typ == "OK" and data and data[0]:
        raw = data[0][1] if isinstance(data[0], tuple) else b""
        headers = raw.decode("utf-8", errors="replace") if raw else ""
    msg = email.message_from_string(headers)
    return {
        "source": "gmail_imap",
        "account": account,
        "folder": folder,
        "from": msg.get("From", ""),
        "subject": msg.get("Subject", ""),
        "date": msg.get("Date", ""),
    }


@register_watcher_type("gmail_imap")
class GmailImapWatcher(BaseWatcher):
    description = (
        "Push-based Gmail watcher over IMAP IDLE — fires the moment new mail "
        "arrives in a folder (default INBOX), not on a poll schedule. Needs "
        "IMAP enabled in the Gmail account's own settings (Settings > "
        "Forwarding and POP/IMAP > Enable IMAP) and a one-time extra sign-in "
        "aanya opens in a browser (broader access than the regular Google "
        "integration login, which IMAP itself requires)."
    )
    config_schema = {
        "type": "object",
        "properties": {
            "account_name": {
                "type": "string",
                "description": "Account label, e.g. 'primary' — can match an existing google_integration account name or be a new one.",
            },
            "folder": {"type": "string", "description": "IMAP folder to watch, default INBOX."},
        },
        "required": ["account_name"],
    }

    @classmethod
    def preflight(cls, config: dict) -> "str | None":
        creds = _load_credentials()
        if isinstance(creds, str):
            return creds
        account = str(config.get("account_name", "")).strip()
        if not account:
            return "account_name is required"
        try:
            _get_imap_token(account, creds, interactive=True)
        except RuntimeError as exc:
            return f"could not authorize IMAP access for '{account}': {exc}"
        return None

    def _run(self) -> None:
        creds = _load_credentials()
        if isinstance(creds, str):
            self._last_error = creds
            return
        account = str(self.config.get("account_name", "")).strip()
        folder = str(self.config.get("folder") or "INBOX")
        backoff = 5

        while not self._stop_event.is_set():
            imap: imaplib.IMAP4_SSL | None = None
            try:
                token = _get_imap_token(account, creds, interactive=False)
                if not token.get("email"):
                    raise RuntimeError("IMAP token has no known mailbox address — re-run the sign-in")
                imap = imaplib.IMAP4_SSL(_IMAP_HOST)
                auth_str = _xoauth2_string(token["email"], token["access_token"])
                imap.authenticate("XOAUTH2", lambda _: auth_str.encode())
                imap.select(folder)
                backoff = 5

                typ, data = imap.search(None, "ALL")
                known_uids = set((data[0] or b"").split()) if typ == "OK" else set()

                while not self._stop_event.is_set():
                    deadline = time.monotonic() + _IDLE_RENEW_SECONDS
                    outcome = _idle_once(imap, deadline, self._stop_event)
                    if outcome == "stopped":
                        break
                    if outcome == "closed":
                        raise RuntimeError("IMAP connection closed by server")
                    if outcome == "exists":
                        imap.select(folder)  # refresh the mailbox's known message set
                        typ, data = imap.search(None, "ALL")
                        all_uids = set((data[0] or b"").split()) if typ == "OK" else known_uids
                        new_uids = sorted(all_uids - known_uids, key=lambda x: int(x))
                        known_uids = all_uids
                        for uid in new_uids:
                            self.emit(_fetch_summary(imap, uid, account, folder))
                    # 'timeout' just means the IDLE window elapsed — loop
                    # renews it, no reconnect needed.
                self._last_error = None
            except Exception as exc:  # noqa: BLE001 — reconnect rather than die
                self._last_error = str(exc)
                print(f"[watchers] gmail_imap#{self.watcher_id} ({account}): {exc}", file=sys.stderr)
            finally:
                if imap is not None:
                    try:
                        imap.logout()
                    except Exception:
                        pass
            if self._stop_event.is_set():
                break
            if self._stop_event.wait(backoff):
                break
            backoff = min(backoff * 2, 300)
