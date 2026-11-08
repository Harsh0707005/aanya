"""Per-user GitHub access for the server's coding agents, through Composio.

How the big hosted coding agents handle a person's repository: they never
touch the laptop's folder. The repo is cloned from GitHub into the agent's
own sandbox, the work goes on a branch, and git carries it back (push, pull
request). Only commits move, never files. aanya does the same on the
shared server, and for that the server needs to act on GitHub AS THE USER.

The permission is the person's ordinary GitHub connection in Composio — the
same one the Connectors tab and the onboarding offer, under the same aanya
user id as every other app (composio_link.py). Composio's managed GitHub app
asks for ``repo`` (clone, push, pull requests), ``user`` (name and commit
email) and a few more, and Composio hands the connected account's access
token back to the server (``connected_accounts.get(...).state.val``). Nothing
extra to register, no callback route, no second consent screen: when a
request first concerns one of the person's repositories and GitHub is not
connected, aanya asks in plain words and gives them the Composio sign-in
link. The token is read here, held briefly in memory, and spent only by
``git_repo`` (tools/git_repo.py), which runs git OUTSIDE the agent sandbox —
the agent commits locally, git_repo fetches and pushes as the person. The
token is never placed in an agent's environment.

Owner / dev: with no Composio key, or no GitHub account connected, ``token()``
is None and git simply runs with the machine's own credentials.
"""

from __future__ import annotations

import sys
import threading
import time

import requests

from . import composio_link

TOOLKIT = "github"
API = "https://api.github.com"
_HTTP_TIMEOUT = 20
# What Composio's managed GitHub app is granted (it also asks for gist,
# notifications, project, workflow and codespace). ``repo`` is what git needs.
SCOPES = "repo user"
_CACHE_TTL_S = 5 * 60

_lock = threading.Lock()
# composio user id -> (monotonic time, {"token", "login", "email", "account_id", "name"})
# Only a FOUND connection is cached: a person who has just approved the link
# must see "connected" on the next status call, not five minutes later.
_cache: dict[str, tuple[float, dict]] = {}


# ---------------------------------------------------------------------------
# the connection
# ---------------------------------------------------------------------------


def configured() -> bool:
    """Composio is set up (COMPOSIO_API_KEY), so GitHub can be connected."""
    return composio_link.configured()


def _account(user_id=None) -> dict | None:
    """The user's connected GitHub account in Composio (oldest connected one)."""
    rows = composio_link._accounts(user_id).get(TOOLKIT, [])
    live = [r for r in rows if r.get("status") == "connected" and r.get("id")]
    return live[0] if live else None


def _access_token(account_id: str) -> str | None:
    acc = composio_link.client().connected_accounts.get(account_id)
    val = getattr(getattr(acc, "state", None), "val", None)
    tok = getattr(val, "access_token", None)
    return tok if isinstance(tok, str) and tok else None


def _resolve(user_id=None, *, refresh: bool = False) -> dict:
    """{"token", "login", "email", "account_id", "name"} for the user's
    connected GitHub, or {} when there is none (or Composio is unset)."""
    if not configured():
        return {}
    key = composio_link.composio_user_id(user_id)
    now = time.monotonic()
    if not refresh:
        with _lock:
            hit = _cache.get(key)
        if hit and now - hit[0] < _CACHE_TTL_S:
            return hit[1]
    info: dict = {}
    try:
        acc = _account(user_id)
        if acc:
            tok = _access_token(acc["id"])
            if tok:
                info = {"token": tok, "account_id": acc["id"], "name": acc.get("name"),
                        "login": None, "email": None}
                try:
                    info["login"], info["email"] = _whoami(tok)
                except requests.HTTPError as exc:
                    if getattr(exc.response, "status_code", None) in (401, 403):
                        info = {}      # the token is dead: not connected, not cached
                except Exception:  # noqa: BLE001 — git can still run; identity falls back
                    pass
    except Exception as exc:  # noqa: BLE001
        print(f"[github] could not read the GitHub connection: {exc}", file=sys.stderr)
        info = {}
    if info:
        with _lock:
            _cache[key] = (now, info)
    return info


def forget_cache(user_id=None) -> None:
    if not configured():
        return
    with _lock:
        _cache.pop(composio_link.composio_user_id(user_id), None)


def token(user_id=None) -> str | None:
    return _resolve(user_id).get("token")


def login(user_id=None) -> str | None:
    return _resolve(user_id).get("login")


def email(user_id=None) -> str | None:
    return _resolve(user_id).get("email")


def connected(user_id=None) -> bool:
    return bool(token(user_id))


def status(user_id=None) -> dict:
    info = _resolve(user_id)
    return {
        "configured": configured(),
        "connected": bool(info.get("token")),
        "login": info.get("login"),
        "account": info.get("name"),
        "scopes": SCOPES,
    }


def connect_link(name: str | None = None) -> dict:
    """Start connecting the caller's GitHub through Composio.

    Returns {"url", "name", "account_id"}; the person opens the url (GitHub's
    own authorization page, via Composio). Raises composio_link.AppsError when
    Composio is unset or refuses (e.g. an account by that name is connected).
    """
    res = composio_link.connect(TOOLKIT, name)
    forget_cache()
    return {"url": res["redirect_url"], "name": res.get("name"), "account_id": res.get("account_id")}


def forget(user_id=None) -> bool:
    """Disconnect every GitHub account of the caller in Composio."""
    try:
        res = composio_link.disconnect(TOOLKIT)
    except Exception as exc:  # noqa: BLE001
        print(f"[github] disconnect failed: {exc}", file=sys.stderr)
        return False
    forget_cache(user_id)
    return bool(res.get("removed"))


# ---------------------------------------------------------------------------
# small GitHub API helpers used by git_repo
# ---------------------------------------------------------------------------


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
