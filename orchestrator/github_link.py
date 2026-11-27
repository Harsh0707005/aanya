"""Per-user GitHub access for the server's coding agents.

How the big hosted coding agents handle a person's repository: they never
touch the laptop's folder. The repo is cloned from GitHub into the agent's
own sandbox, the work goes on a branch, and git carries it back (push, pull
request). Only commits move, never files. aanya does the same on the
shared server, and for that the server needs to act on GitHub AS THE USER.

This module is that permission. When a request first concerns one of the
person's repositories, aanya asks them in plain words whether its server
may connect to their GitHub (read and push to their repositories). If they
agree they open a GitHub authorization page (aanya's own OAuth app); the
callback lands here, and the token is stored in that user's slot of the
credential vault (credentials.py) under ``GITHUB_TOKEN`` — encrypted, read
only under their identity, and never placed in a sandboxed agent's
environment: the agent commits locally, and ``git_repo`` (tools/git_repo.py)
does the fetch/push OUTSIDE the sandbox with the token, so the token can be
spent on the person's behalf but never read by what runs for them.

Why not the person's GitHub connection in Composio (the Connectors tab)?
Tried on 2026-11-08: Composio never hands the application a connected
account's token — ``connected_accounts.get(...).state.val.access_token`` is
the literal string "REDACTED", for Composio-managed and custom auth configs
alike (docs: "Connected-account API responses redact credentials by default"),
and git clone/push cannot go through Composio's proxy. So GitHub for CODE is
aanya's own OAuth app below; Composio's GitHub connection stays what it is
(issues, API actions through Composio tools).

Configuration (platform names, server-wide):
    AANYA_GITHUB_CLIENT_ID / AANYA_GITHUB_CLIENT_SECRET   the OAuth app
    AANYA_GITHUB_REDIRECT_URL   optional; default <public base>/github/callback,
                                the public base being AANYA_PUBLIC_URL or the
                                request's own host.

Routes (orchestrator/server.py includes the router with no blanket auth; each
route states its own):
    POST /github/connect     (auth)   -> {"url": <GitHub authorize link>}
    GET  /github/callback    (public) GitHub redirects the browser here
    GET  /github/status      (auth)   -> {"configured", "connected", "login"}
    POST /github/disconnect  (auth)   revokes the token at GitHub and forgets it

Owner / dev: the owner's Mac already has git credentials, so for the owner
``token()`` may be None and git simply runs with the machine's own setup; the
owner can still connect (their vault slot) if they want pushes from the server.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import time
import urllib.parse
import uuid

import requests
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from . import credentials, user_scope

router = APIRouter()
_bearer = HTTPBearer(auto_error=False)

SCOPES = "repo read:user user:email"
_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
_TOKEN_URL = "https://github.com/login/oauth/access_token"
API = "https://api.github.com"
_STATE_TTL_S = 15 * 60
_HTTP_TIMEOUT = 20

# Vault names (GITHUB_ prefix = an integration credential, per user).
TOKEN_NAME = "GITHUB_TOKEN"
LOGIN_NAME = "GITHUB_LOGIN"
EMAIL_NAME = "GITHUB_EMAIL"


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------


def client_id() -> str:
    return (os.environ.get("AANYA_GITHUB_CLIENT_ID") or "").strip()


def client_secret() -> str:
    return (os.environ.get("AANYA_GITHUB_CLIENT_SECRET") or "").strip()


def configured() -> bool:
    return bool(client_id() and client_secret())


def _public_base(request: Request | None) -> str:
    env = (os.environ.get("AANYA_PUBLIC_URL") or "").strip().rstrip("/")
    if env:
        return env
    if request is None:
        return ""
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}"


def redirect_url(request: Request | None = None) -> str:
    explicit = (os.environ.get("AANYA_GITHUB_REDIRECT_URL") or "").strip()
    if explicit:
        return explicit
    return _public_base(request) + "/github/callback"


# ---------------------------------------------------------------------------
# signed state: the callback arrives from the browser with no bearer token,
# so the state carries the user id, signed with the OAuth client secret.
# ---------------------------------------------------------------------------


def _sign(payload: bytes) -> str:
    return hmac.new(client_secret().encode(), payload, hashlib.sha256).hexdigest()[:40]


def make_state(user_id: uuid.UUID, now: float | None = None) -> str:
    exp = int((now if now is not None else time.time()) + _STATE_TTL_S)
    payload = f"{user_id}:{exp}:{secrets.token_urlsafe(8)}".encode()
    body = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    return f"{body}.{_sign(payload)}"


def read_state(state: str, now: float | None = None) -> uuid.UUID | None:
    """The user id the state was issued for, or None when forged/expired."""
    try:
        body, sig = (state or "").split(".", 1)
        payload = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        if not hmac.compare_digest(sig, _sign(payload)):
            return None
        uid_s, exp_s, _nonce = payload.decode().split(":", 2)
        if int(exp_s) < (now if now is not None else time.time()):
            return None
        return uuid.UUID(uid_s)
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# stored connection
# ---------------------------------------------------------------------------


def token(user_id=None) -> str | None:
    try:
        return credentials.get(TOKEN_NAME, user_id)
    except Exception:
        return None


def login(user_id=None) -> str | None:
    try:
        return credentials.get(LOGIN_NAME, user_id)
    except Exception:
        return None


def email(user_id=None) -> str | None:
    try:
        return credentials.get(EMAIL_NAME, user_id)
    except Exception:
        return None


def connected(user_id=None) -> bool:
    return bool(token(user_id))


def status(user_id=None) -> dict:
    return {
        "configured": configured(),
        "connected": connected(user_id),
        "login": login(user_id),
        "scopes": SCOPES,
    }


def authorize_url(user_id: uuid.UUID, request: Request | None = None) -> str:
    if not configured():
        raise RuntimeError("GitHub access is not configured on this aanya (AANYA_GITHUB_CLIENT_ID/SECRET)")
    params = {
        "client_id": client_id(),
        "redirect_uri": redirect_url(request),
        "scope": SCOPES,
        "state": make_state(user_id),
        "allow_signup": "false",
    }
    return _AUTHORIZE_URL + "?" + urllib.parse.urlencode(params)


def _exchange_code(code: str, request: Request | None) -> str:
    resp = requests.post(
        _TOKEN_URL,
        data={"client_id": client_id(), "client_secret": client_secret(), "code": code,
              "redirect_uri": redirect_url(request)},
        headers={"Accept": "application/json"},
        timeout=_HTTP_TIMEOUT,
    )
    data = resp.json() if resp.content else {}
    tok = (data.get("access_token") or "").strip()
    if resp.status_code != 200 or not tok:
        raise RuntimeError(data.get("error_description") or data.get("error") or f"GitHub answered {resp.status_code}")
    return tok


def api_headers(tok: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "aanya"}


def _whoami(tok: str) -> tuple[str, str]:
    """(login, commit email) for the token's user."""
    me = requests.get(f"{API}/user", headers=api_headers(tok), timeout=_HTTP_TIMEOUT)
    me.raise_for_status()
    data = me.json()
    user_login = data.get("login") or "github-user"
    mail = data.get("email") or ""
    if not mail:
        try:
            emails = requests.get(f"{API}/user/emails", headers=api_headers(tok), timeout=_HTTP_TIMEOUT).json()
            primary = [e for e in emails if isinstance(e, dict) and e.get("primary") and e.get("verified")]
            mail = (primary or [{}])[0].get("email") or ""
        except Exception:  # noqa: BLE001 — the noreply form below is always valid
            mail = ""
    if not mail:
        mail = f"{data.get('id', 0)}+{user_login}@users.noreply.github.com"
    return user_login, mail


def store(user_id: uuid.UUID, tok: str, user_login: str, mail: str) -> None:
    with user_scope.acting_as(user_id):
        credentials.set(TOKEN_NAME, tok, user_id)
        credentials.set(LOGIN_NAME, user_login, user_id)
        credentials.set(EMAIL_NAME, mail, user_id)


def forget(user_id=None) -> bool:
    tok = token(user_id)
    if tok and configured():
        try:  # best-effort revoke so the grant disappears from the person's GitHub settings too
            requests.delete(f"{API}/applications/{client_id()}/token", auth=(client_id(), client_secret()),
                            json={"access_token": tok}, headers={"Accept": "application/vnd.github+json"},
                            timeout=_HTTP_TIMEOUT)
        except Exception:  # noqa: BLE001
            pass
    removed = False
    for name in (TOKEN_NAME, LOGIN_NAME, EMAIL_NAME):
        try:
            removed = credentials.delete(name, user_id) or removed
        except Exception:  # noqa: BLE001
            pass
    return removed


# ---------------------------------------------------------------------------
# small GitHub API helpers used by git_repo
# ---------------------------------------------------------------------------


def list_repos(tok: str, query: str | None = None, limit: int = 30) -> list[dict]:
    rows: list[dict] = []
    page = 1
    q = (query or "").strip().lower()
    while page <= 3:
        resp = requests.get(f"{API}/user/repos",
                            params={"per_page": 100, "sort": "pushed", "affiliation": "owner,collaborator,organization_member",
                                    "page": page},
                            headers=api_headers(tok), timeout=_HTTP_TIMEOUT)
        resp.raise_for_status()
        batch = resp.json()
        if not batch:
            break
        for r in batch:
            full = r.get("full_name") or ""
            if q and q not in full.lower() and q not in (r.get("description") or "").lower():
                continue
            rows.append({"repo": full, "private": bool(r.get("private")), "default_branch": r.get("default_branch"),
                         "pushed_at": r.get("pushed_at"), "description": (r.get("description") or "")[:120]})
            if len(rows) >= limit:
                return rows
        if len(batch) < 100:
            break
        page += 1
    return rows


def repo_info(tok: str, full_name: str) -> dict:
    resp = requests.get(f"{API}/repos/{full_name}", headers=api_headers(tok), timeout=_HTTP_TIMEOUT)
    if resp.status_code == 404:
        raise RuntimeError(f"no repository {full_name!r} is visible to this GitHub account")
    resp.raise_for_status()
    return resp.json()


def open_pull_request(tok: str, full_name: str, head: str, base: str, title: str, body: str) -> dict:
    resp = requests.post(f"{API}/repos/{full_name}/pulls", headers=api_headers(tok),
                         json={"title": title, "body": body, "head": head, "base": base}, timeout=_HTTP_TIMEOUT)
    if resp.status_code == 422:
        detail = "; ".join(e.get("message", "") for e in (resp.json().get("errors") or []) if isinstance(e, dict))
        raise RuntimeError(f"GitHub refused the pull request: {detail or resp.json().get('message')}")
    resp.raise_for_status()
    return resp.json()


def create_repo(tok: str, name: str, private: bool = True, description: str = "") -> dict:
    resp = requests.post(f"{API}/user/repos", headers=api_headers(tok),
                         json={"name": name, "private": private, "description": description[:300],
                               "auto_init": False}, timeout=_HTTP_TIMEOUT)
    if resp.status_code == 422:
        raise RuntimeError(resp.json().get("errors", [{}])[0].get("message") or "GitHub refused to create the repository")
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------


def _caller(request: Request, creds: HTTPAuthorizationCredentials | None = Depends(_bearer)):
    from . import server as srv

    return srv._resolved_user(request, creds)


@router.get("/github/status")
def github_status(resolved=Depends(_caller)) -> dict:
    with user_scope.acting_as(resolved.user_id):
        return status(resolved.user_id)


@router.post("/github/connect")
def github_connect(request: Request, resolved=Depends(_caller)) -> dict:
    if not configured():
        raise HTTPException(status_code=503, detail="GitHub access is not configured on this aanya")
    return {"url": authorize_url(resolved.user_id, request), "scopes": SCOPES}


@router.post("/github/disconnect")
def github_disconnect(resolved=Depends(_caller)) -> dict:
    with user_scope.acting_as(resolved.user_id):
        removed = forget(resolved.user_id)
    return {"disconnected": removed}


_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>aanya · GitHub</title>
<style>body{{font:16px/1.5 -apple-system,system-ui,sans-serif;background:#111;color:#eee;display:grid;place-items:center;height:100vh;margin:0}}
main{{max-width:28rem;padding:2rem;text-align:center}}h1{{font-size:1.25rem;margin:0 0 .5rem}}p{{color:#bbb;margin:0}}</style></head>
<body><main><h1>{title}</h1><p>{text}</p></main></body></html>"""


def _page(title: str, text: str, status_code: int = 200) -> HTMLResponse:
    """The little result page. Everything put into it is escaped, because some
    of it comes straight from the address the browser was sent to, and it
    carries a policy that forbids scripts outright."""
    return HTMLResponse(
        _PAGE.format(title=html.escape(str(title), quote=True), text=html.escape(str(text), quote=True)),
        status_code=status_code,
        headers={
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'",
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )


@router.get("/github/callback", response_class=HTMLResponse)
def github_callback(request: Request, code: str | None = Query(default=None), state: str | None = Query(default=None),
                    error: str | None = Query(default=None), error_description: str | None = Query(default=None)):
    if not configured():
        return _page("Not set up", "GitHub access is not configured on this aanya.", 503)
    uid = read_state(state or "")
    if uid is None:
        return _page("That link has expired", "Ask aanya to connect GitHub again.", 400)
    if error or not code:
        return _page("GitHub was not connected",
                     (error_description or error or "No authorization code came back.")[:300], 400)
    try:
        tok = _exchange_code(code, request)
        user_login, mail = _whoami(tok)
        store(uid, tok, user_login, mail)
    except Exception as exc:  # noqa: BLE001 — shown to the person, never a 500 page
        return _page("GitHub was not connected", str(exc)[:300], 502)
    return _page(f"Connected as {user_login}",
                 "aanya can now read and push to your repositories. You can close this tab and go back to aanya.")
