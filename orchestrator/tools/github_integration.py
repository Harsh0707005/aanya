"""Multi-account GitHub API integration via Personal Access Tokens.

Environment variables (label = UPPERCASE of account_name):
    GITHUB_<ACCOUNT>_TOKEN       Required — PAT for that account
    GITHUB_<ACCOUNT>_BASE_URL    Optional — API base (default https://api.github.com)
    GITHUB_API_VERSION           Optional — X-GitHub-Api-Version header (default 2022-11-28)

Never ask for secret values; never log or return token contents. Call
list_accounts to see which accounts are configured (names + whether a custom
base URL is set — never the token itself).

Required token scopes (classic PAT):
    repo                 — repos, issues, PRs, releases, collaborators, branches, deploy keys
    admin:public_key     — Actions secrets (repo public-key encryption path)
    admin:repo_hook      — webhooks
    delete_repo          — delete_repo
    admin:org / org secrets scopes — list/set/delete org secrets (as permitted)

Fine-grained PATs need equivalent repository/organization permissions.

Example calls:
    github_integration(action="list_accounts")
    github_integration(action="get_user", account_name="personal")
    github_integration(action="list_repos", account_name="personal", visibility="all", max_pages=2)
    github_integration(action="create_repo", account_name="personal", name="demo", private=True)
    github_integration(action="set_repo_secret", account_name="personal",
                       owner="me", repo="demo", name="FOO", value="bar")
    github_integration(action="raw_request", account_name="personal",
                       method="GET", path="/rate_limit")
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests
from nacl import encoding, public

from .base import Tool
from .registry import register

_DEFAULT_BASE_URL = "https://api.github.com"
_DEFAULT_API_VERSION = "2022-11-28"
_TIMEOUT_SECONDS = 60
_DEFAULT_PER_PAGE = 30

_VALID_ACTIONS = frozenset(
    {
        "list_accounts",
        "get_user",
        "list_repos",
        "get_repo",
        "create_repo",
        "delete_repo",
        "archive_repo",
        "add_collaborator",
        "remove_collaborator",
        "list_branches",
        "create_branch",
        "protect_branch",
        "unprotect_branch",
        "list_deploy_keys",
        "add_deploy_key",
        "delete_deploy_key",
        "generate_deploy_key_and_add",
        "list_repo_secrets",
        "set_repo_secret",
        "delete_repo_secret",
        "list_org_secrets",
        "set_org_secret",
        "delete_org_secret",
        "list_webhooks",
        "create_webhook",
        "delete_webhook",
        "create_issue",
        "list_issues",
        "create_pull_request",
        "merge_pull_request",
        "list_pull_requests",
        "create_release",
        "raw_request",
    }
)

class _ConfigError(Exception):
    """Missing/invalid config — returned as a clean error string, never leaked tokens."""


class GitHubAPIError(Exception):
    """HTTP/API failure with status, method, path, and GitHub message details."""

    def __init__(self, status: int, method: str, path: str, message: str):
        self.status = status
        self.method = method
        self.path = path
        self.message = message
        super().__init__(f"GitHub API {status} {method} {path}: {message}")


class GitHubRateLimitError(GitHubAPIError):
    """Raised when the API reports rate-limit exhaustion."""

    def __init__(self, status: int, method: str, path: str, message: str, reset_at: str | None = None):
        self.reset_at = reset_at
        if reset_at:
            message = f"{message} (resets at {reset_at})"
        super().__init__(status, method, path, message)


# ---------------------------------------------------------------------------
# Account discovery / credential resolution (never expose tokens)
# ---------------------------------------------------------------------------


def _account_label(account_name: str) -> str:
    return account_name.strip().upper()


def _token_env_name(account: str) -> str:
    return f"GITHUB_{_account_label(account)}_TOKEN"


def _base_url_env_name(account: str) -> str:
    return f"GITHUB_{_account_label(account)}_BASE_URL"


def _env_get(name: str, environ: dict[str, str] | None = None) -> str:
    env = environ if environ is not None else os.environ
    target = name.upper()
    for k, v in env.items():
        if k.upper() == target:
            return (v or "").strip()
    return ""


def list_accounts(environ: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Discover GITHUB_<ACCOUNT>_TOKEN accounts. Never includes token values."""
    env = environ if environ is not None else os.environ
    found: dict[str, dict[str, Any]] = {}
    for key, value in env.items():
        if not (value or "").strip():
            continue
        m = re.match(r"^GITHUB_(.+)_TOKEN$", key, re.IGNORECASE)
        if not m:
            continue
        label = m.group(1).strip().upper()
        if not label:
            continue
        base_set = bool(_env_get(_base_url_env_name(label), env))
        found[label] = {
            "account_name": label.lower(),
            "label": label,
            "token_configured": True,
            "base_url_configured": base_set,
            "base_url_env": _base_url_env_name(label) if base_set else None,
        }
    return sorted(found.values(), key=lambda a: a["label"])


def resolve_credentials(
    account_name: str | None,
    environ: dict[str, str] | None = None,
) -> tuple[str, str, str]:
    """Return (account_label_lower, token, base_url). Raises _ConfigError on missing config.

    Token is never included in error messages.
    """
    if account_name is None or not str(account_name).strip():
        raise _ConfigError(
            "account_name is required. Pass account_name explicitly, or call "
            "action=list_accounts to see configured accounts."
        )
    account = str(account_name).strip()
    label = _account_label(account)
    token = _env_get(_token_env_name(label), environ)
    if not token:
        raise _ConfigError(
            f"no token found for account '{account}'. "
            f"Set {_token_env_name(label)} in the environment "
            "(never paste the token into chat)."
        )
    base = _env_get(_base_url_env_name(label), environ) or _DEFAULT_BASE_URL
    return account.strip().lower(), token, base.rstrip("/")


# ---------------------------------------------------------------------------
# Secrets encryption (PyNaCl sealed box)
# ---------------------------------------------------------------------------


def encrypt_secret(public_key_b64: str, secret_value: str) -> str:
    """Encrypt a secret for GitHub Actions using libsodium sealed box; return base64 ciphertext."""
    public_key = public.PublicKey(public_key_b64.encode("utf-8"), encoding.Base64Encoder())
    sealed = public.SealedBox(public_key)
    ciphertext = sealed.encrypt(secret_value.encode("utf-8"))
    return base64.b64encode(ciphertext).decode("utf-8")


# ---------------------------------------------------------------------------
# GitHub HTTP client
# ---------------------------------------------------------------------------


class GitHubClient:
    """Small wrapper around the GitHub REST API with auth, pagination, and rate-limit handling."""

    def __init__(
        self,
        token: str,
        base_url: str = _DEFAULT_BASE_URL,
        api_version: str | None = None,
        session: requests.Session | None = None,
    ):
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.api_version = api_version or os.environ.get("GITHUB_API_VERSION", _DEFAULT_API_VERSION)
        self.session = session or requests.Session()

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"token {self.token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "aanya-github-integration",
        }
        if self.api_version:
            headers["X-GitHub-Api-Version"] = self.api_version
        if extra:
            headers.update(extra)
        return headers

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        if not path.startswith("/"):
            path = "/" + path
        return urljoin(self.base_url + "/", path.lstrip("/"))

    def _raise_for_response(self, resp: requests.Response, method: str, path: str) -> None:
        if resp.status_code < 400:
            return

        message = resp.reason or "request failed"
        details: list[str] = []
        body_text = ""
        try:
            body = resp.json()
            if isinstance(body, dict):
                if body.get("message"):
                    message = str(body["message"])
                for err in body.get("errors") or []:
                    if isinstance(err, dict) and err.get("message"):
                        details.append(str(err["message"]))
                    elif isinstance(err, str):
                        details.append(err)
                body_text = json.dumps(body)
            else:
                body_text = str(body)
        except Exception:
            body_text = (resp.text or "")[:500]

        remaining = resp.headers.get("X-RateLimit-Remaining")
        rate_limited = (
            resp.status_code == 403
            and (
                remaining == "0"
                or "rate limit" in message.lower()
                or "api rate limit exceeded" in body_text.lower()
            )
        )
        if rate_limited:
            reset_raw = resp.headers.get("X-RateLimit-Reset")
            reset_at = None
            if reset_raw and str(reset_raw).isdigit():
                reset_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(reset_raw)))
            raise GitHubRateLimitError(resp.status_code, method, path, message, reset_at=reset_at)

        if details:
            message = message + " — " + "; ".join(details)
        raise GitHubAPIError(resp.status_code, method, path, message)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        data: Any = None,
        headers: dict[str, str] | None = None,
        raw: bool = False,
    ) -> Any:
        method_u = method.upper()
        url = self._url(path)
        resp = self.session.request(
            method_u,
            url,
            params=params,
            json=json_body,
            data=data,
            headers=self._headers(headers),
            timeout=_TIMEOUT_SECONDS,
        )
        self._raise_for_response(resp, method_u, path)
        if resp.status_code == 204 or not (resp.content or b"").strip():
            return None
        if raw:
            return {"status": resp.status_code, "headers": dict(resp.headers), "text": resp.text}
        ctype = resp.headers.get("Content-Type", "")
        if "json" in ctype or resp.text[:1] in ("{", "["):
            try:
                return resp.json()
            except Exception:
                return resp.text
        return resp.text

    def paginate(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        per_page: int | None = None,
        page: int | None = None,
        max_pages: int | None = None,
        list_key: str | None = None,
    ) -> list[Any]:
        """Fetch one page or auto-paginate when max_pages is set.

        Follows Link: rel="next" when present; otherwise increments ``page``.
        Merges list results across pages.
        """
        params = dict(params or {})
        params["per_page"] = int(per_page) if per_page is not None else _DEFAULT_PER_PAGE
        if page is not None:
            params["page"] = int(page)

        # Single page when max_pages is not requested.
        if max_pages is None:
            data = self.request(method, path, params=params)
            return self._as_list(data, list_key)

        max_pages_i = max(1, int(max_pages))
        results: list[Any] = []
        current_path = path
        current_params: dict[str, Any] | None = dict(params)
        pages_fetched = 0

        while pages_fetched < max_pages_i:
            url = self._url(current_path)
            resp = self.session.request(
                method.upper(),
                url,
                params=current_params,
                headers=self._headers(),
                timeout=_TIMEOUT_SECONDS,
            )
            self._raise_for_response(resp, method.upper(), current_path)
            pages_fetched += 1
            try:
                data = resp.json() if (resp.content or b"").strip() else []
            except Exception:
                data = []
            results.extend(self._as_list(data, list_key))

            next_url = _link_next(resp.headers.get("Link"))
            if next_url:
                # Follow absolute next URL; don't re-apply original query params.
                current_path = next_url
                current_params = None
                continue

            # Fall back to page increment when no Link header.
            if current_params is None:
                break
            current_page = int(current_params.get("page") or 1)
            if len(self._as_list(data, list_key)) < int(current_params.get("per_page") or _DEFAULT_PER_PAGE):
                break
            current_params = dict(current_params)
            current_params["page"] = current_page + 1

        return results

    @staticmethod
    def _as_list(data: Any, list_key: str | None) -> list[Any]:
        if data is None:
            return []
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and list_key and isinstance(data.get(list_key), list):
            return list(data[list_key])
        if isinstance(data, dict):
            return [data]
        return []


def _link_next(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        if 'rel="next"' not in part and "rel=next" not in part:
            continue
        m = re.search(r"<([^>]+)>", part)
        if m:
            return m.group(1).strip()
    return None


# ---------------------------------------------------------------------------
# Envelope + field extractors
# ---------------------------------------------------------------------------


def _envelope(
    ok: bool,
    action: str,
    *,
    account: str | None = None,
    data: Any = None,
    error: str | None = None,
) -> str:
    body: dict[str, Any] = {"ok": ok, "action": action}
    if account is not None:
        body["account"] = account
    if data is not None:
        body["data"] = data
    if error is not None:
        body["error"] = error
    return json.dumps(body, indent=2, default=str)


def _user_summary(u: dict) -> dict[str, Any]:
    return {
        "login": u.get("login"),
        "id": u.get("id"),
        "name": u.get("name"),
        "email": u.get("email"),
        "type": u.get("type"),
        "company": u.get("company"),
        "blog": u.get("blog"),
        "location": u.get("location"),
        "bio": u.get("bio"),
        "public_repos": u.get("public_repos"),
        "private_repos": u.get("total_private_repos"),
        "followers": u.get("followers"),
        "following": u.get("following"),
        "html_url": u.get("html_url"),
        "created_at": u.get("created_at"),
    }


def _repo_summary(r: dict) -> dict[str, Any]:
    owner = r.get("owner") or {}
    return {
        "id": r.get("id"),
        "name": r.get("name"),
        "full_name": r.get("full_name"),
        "owner": owner.get("login"),
        "private": r.get("private"),
        "description": r.get("description"),
        "html_url": r.get("html_url"),
        "clone_url": r.get("clone_url"),
        "ssh_url": r.get("ssh_url"),
        "default_branch": r.get("default_branch"),
        "archived": r.get("archived"),
        "fork": r.get("fork"),
        "language": r.get("language"),
        "stargazers_count": r.get("stargazers_count"),
        "forks_count": r.get("forks_count"),
        "open_issues_count": r.get("open_issues_count"),
        "visibility": r.get("visibility"),
        "created_at": r.get("created_at"),
        "updated_at": r.get("updated_at"),
        "pushed_at": r.get("pushed_at"),
    }


def _branch_summary(b: dict) -> dict[str, Any]:
    commit = b.get("commit") or {}
    return {
        "name": b.get("name"),
        "sha": commit.get("sha"),
        "protected": b.get("protected"),
    }


def _issue_summary(i: dict) -> dict[str, Any]:
    return {
        "number": i.get("number"),
        "id": i.get("id"),
        "title": i.get("title"),
        "state": i.get("state"),
        "user": (i.get("user") or {}).get("login"),
        "assignees": [a.get("login") for a in (i.get("assignees") or []) if isinstance(a, dict)],
        "labels": [
            (lab.get("name") if isinstance(lab, dict) else lab) for lab in (i.get("labels") or [])
        ],
        "html_url": i.get("html_url"),
        "created_at": i.get("created_at"),
        "updated_at": i.get("updated_at"),
    }


def _pr_summary(p: dict) -> dict[str, Any]:
    return {
        "number": p.get("number"),
        "id": p.get("id"),
        "title": p.get("title"),
        "state": p.get("state"),
        "draft": p.get("draft"),
        "user": (p.get("user") or {}).get("login"),
        "head": (p.get("head") or {}).get("ref"),
        "base": (p.get("base") or {}).get("ref"),
        "html_url": p.get("html_url"),
        "merged": p.get("merged"),
        "mergeable": p.get("mergeable"),
        "created_at": p.get("created_at"),
        "updated_at": p.get("updated_at"),
    }


def _release_summary(r: dict) -> dict[str, Any]:
    return {
        "id": r.get("id"),
        "tag_name": r.get("tag_name"),
        "name": r.get("name"),
        "draft": r.get("draft"),
        "prerelease": r.get("prerelease"),
        "html_url": r.get("html_url"),
        "tarball_url": r.get("tarball_url"),
        "zipball_url": r.get("zipball_url"),
        "created_at": r.get("created_at"),
        "published_at": r.get("published_at"),
    }


def _webhook_summary(h: dict) -> dict[str, Any]:
    cfg = h.get("config") or {}
    return {
        "id": h.get("id"),
        "name": h.get("name"),
        "active": h.get("active"),
        "events": h.get("events"),
        "url": cfg.get("url"),
        "content_type": cfg.get("content_type"),
        "created_at": h.get("created_at"),
        "updated_at": h.get("updated_at"),
    }


def _deploy_key_summary(k: dict) -> dict[str, Any]:
    return {
        "id": k.get("id"),
        "title": k.get("title"),
        "key": k.get("key"),
        "read_only": k.get("read_only"),
        "verified": k.get("verified"),
        "created_at": k.get("created_at"),
        "url": k.get("url"),
    }


def _require(*pairs: tuple[str, Any]) -> None:
    missing = [name for name, val in pairs if val is None or (isinstance(val, str) and not val.strip())]
    if missing:
        raise _ConfigError("missing required parameter(s): " + ", ".join(missing))


# ---------------------------------------------------------------------------
# Action handlers
# ---------------------------------------------------------------------------


def _act_get_user(client: GitHubClient, **_kw: Any) -> dict:
    return _user_summary(client.request("GET", "/user") or {})


def _act_list_repos(
    client: GitHubClient,
    *,
    owner: str | None = None,
    visibility: str | None = None,
    affiliation: str | None = None,
    per_page: int | None = None,
    page: int | None = None,
    max_pages: int | None = None,
    **_kw: Any,
) -> dict:
    params: dict[str, Any] = {}
    if owner:
        path = f"/users/{owner}/repos"
        if visibility and visibility != "all":
            # user listing has type=all|owner|member; visibility is for /user/repos
            params["type"] = "all"
    else:
        path = "/user/repos"
        if visibility:
            params["visibility"] = visibility
        if affiliation:
            params["affiliation"] = affiliation
    repos = client.paginate(
        "GET", path, params=params, per_page=per_page, page=page, max_pages=max_pages
    )
    return {"count": len(repos), "repos": [_repo_summary(r) for r in repos if isinstance(r, dict)]}


def _act_get_repo(client: GitHubClient, *, owner: str | None = None, repo: str | None = None, **_kw: Any) -> dict:
    _require(("owner", owner), ("repo", repo))
    return _repo_summary(client.request("GET", f"/repos/{owner}/{repo}") or {})


def _act_create_repo(
    client: GitHubClient,
    *,
    name: str | None = None,
    private: Any = True,
    description: str | None = None,
    org: str | None = None,
    auto_init: Any = True,
    gitignore_template: str | None = None,
    license_template: str | None = None,
    **_kw: Any,
) -> dict:
    _require(("name", name))
    body: dict[str, Any] = {
        "name": name,
        "private": bool(private) if private is not None else True,
        "auto_init": bool(auto_init) if auto_init is not None else True,
    }
    if description is not None:
        body["description"] = description
    if gitignore_template:
        body["gitignore_template"] = gitignore_template
    if license_template:
        body["license_template"] = license_template
    if org:
        data = client.request("POST", f"/orgs/{org}/repos", json_body=body) or {}
    else:
        data = client.request("POST", "/user/repos", json_body=body) or {}
    return _repo_summary(data)


def _act_delete_repo(client: GitHubClient, *, owner: str | None = None, repo: str | None = None, **_kw: Any) -> dict:
    _require(("owner", owner), ("repo", repo))
    client.request("DELETE", f"/repos/{owner}/{repo}")
    return {"deleted": True, "full_name": f"{owner}/{repo}"}


def _act_archive_repo(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    archive: Any = True,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo))
    archived = True if archive is None else bool(archive)
    data = client.request("PATCH", f"/repos/{owner}/{repo}", json_body={"archived": archived}) or {}
    return _repo_summary(data)


def _act_add_collaborator(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    username: str | None = None,
    permission: str | None = "push",
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo), ("username", username))
    client.request(
        "PUT",
        f"/repos/{owner}/{repo}/collaborators/{username}",
        json_body={"permission": permission or "push"},
    )
    return {
        "added": True,
        "owner": owner,
        "repo": repo,
        "username": username,
        "permission": permission or "push",
    }


def _act_remove_collaborator(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    username: str | None = None,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo), ("username", username))
    client.request("DELETE", f"/repos/{owner}/{repo}/collaborators/{username}")
    return {"removed": True, "owner": owner, "repo": repo, "username": username}


def _act_list_branches(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    per_page: int | None = None,
    page: int | None = None,
    max_pages: int | None = None,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo))
    branches = client.paginate(
        "GET",
        f"/repos/{owner}/{repo}/branches",
        per_page=per_page,
        page=page,
        max_pages=max_pages,
    )
    return {
        "count": len(branches),
        "branches": [_branch_summary(b) for b in branches if isinstance(b, dict)],
    }


def _act_create_branch(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    branch: str | None = None,
    from_sha: str | None = None,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo), ("branch", branch), ("from_sha", from_sha))
    ref = branch if str(branch).startswith("refs/") else f"refs/heads/{branch}"
    data = client.request(
        "POST",
        f"/repos/{owner}/{repo}/git/refs",
        json_body={"ref": ref, "sha": from_sha},
    ) or {}
    return {
        "ref": data.get("ref"),
        "sha": (data.get("object") or {}).get("sha"),
        "url": data.get("url"),
    }


def _act_protect_branch(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    branch: str | None = None,
    options: dict | None = None,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo), ("branch", branch))
    body = dict(options or {})
    # GitHub requires several nested objects; if caller passes a full options dict, use as-is.
    data = client.request(
        "PUT",
        f"/repos/{owner}/{repo}/branches/{branch}/protection",
        json_body=body,
        headers={"Accept": "application/vnd.github+json"},
    )
    return {"protected": True, "branch": branch, "protection": data}


def _act_unprotect_branch(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    branch: str | None = None,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo), ("branch", branch))
    client.request("DELETE", f"/repos/{owner}/{repo}/branches/{branch}/protection")
    return {"unprotected": True, "branch": branch}


def _act_list_deploy_keys(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    per_page: int | None = None,
    page: int | None = None,
    max_pages: int | None = None,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo))
    keys = client.paginate(
        "GET",
        f"/repos/{owner}/{repo}/keys",
        per_page=per_page,
        page=page,
        max_pages=max_pages,
    )
    return {"count": len(keys), "keys": [_deploy_key_summary(k) for k in keys if isinstance(k, dict)]}


def _act_add_deploy_key(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    title: str | None = None,
    key: str | None = None,
    read_only: Any = True,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo), ("title", title), ("key", key))
    data = client.request(
        "POST",
        f"/repos/{owner}/{repo}/keys",
        json_body={
            "title": title,
            "key": key,
            "read_only": True if read_only is None else bool(read_only),
        },
    ) or {}
    return _deploy_key_summary(data)


def _act_delete_deploy_key(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    key_id: Any = None,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo), ("key_id", key_id))
    client.request("DELETE", f"/repos/{owner}/{repo}/keys/{key_id}")
    return {"deleted": True, "key_id": key_id}


def generate_ed25519_keypair(
    private_key_path: Path,
    *,
    run_subprocess: Any = subprocess.run,
) -> tuple[str, str]:
    """Generate an ed25519 keypair via ssh-keygen. Returns (private_path, public_key_text)."""
    private_key_path = Path(private_key_path).expanduser()
    private_key_path.parent.mkdir(parents=True, exist_ok=True)
    # Remove any pre-existing files so ssh-keygen -N '' -f won't prompt.
    if private_key_path.exists():
        private_key_path.unlink()
    pub_path = Path(str(private_key_path) + ".pub")
    if pub_path.exists():
        pub_path.unlink()

    run_subprocess(
        [
            "ssh-keygen",
            "-t",
            "ed25519",
            "-f",
            str(private_key_path),
            "-N",
            "",
            "-C",
            "aanya-deploy-key",
            "-q",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    os.chmod(private_key_path, 0o600)
    public_key = pub_path.read_text(encoding="utf-8").strip()
    return str(private_key_path), public_key


def _act_generate_deploy_key_and_add(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    title: str | None = None,
    read_only: Any = True,
    save_private_key_path: str | None = None,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo), ("title", title))
    if save_private_key_path:
        dest = Path(save_private_key_path).expanduser()
    else:
        ts = time.strftime("%Y%m%d%H%M%S")
        dest = Path.home() / ".ssh" / f"{owner}-{repo}-{ts}-ed25519"

    private_path, public_key = generate_ed25519_keypair(dest)
    added = _act_add_deploy_key(
        client,
        owner=owner,
        repo=repo,
        title=title,
        key=public_key,
        read_only=read_only,
    )
    return {
        "private_key_path": private_path,
        "deploy_key_id": added.get("id"),
        "title": title,
        "read_only": True if read_only is None else bool(read_only),
        "public_key": public_key,
    }


def _act_list_repo_secrets(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    per_page: int | None = None,
    page: int | None = None,
    max_pages: int | None = None,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo))
    # API returns {"total_count", "secrets": [...]} — paginate carefully.
    if max_pages is None:
        data = client.request(
            "GET",
            f"/repos/{owner}/{repo}/actions/secrets",
            params={"per_page": per_page or _DEFAULT_PER_PAGE, "page": page or 1},
        ) or {}
        secrets = data.get("secrets") if isinstance(data, dict) else []
    else:
        secrets = client.paginate(
            "GET",
            f"/repos/{owner}/{repo}/actions/secrets",
            per_page=per_page,
            page=page,
            max_pages=max_pages,
            list_key="secrets",
        )
    items = [
        {
            "name": s.get("name"),
            "created_at": s.get("created_at"),
            "updated_at": s.get("updated_at"),
        }
        for s in (secrets or [])
        if isinstance(s, dict)
    ]
    return {"count": len(items), "secrets": items}


def _act_set_repo_secret(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    name: str | None = None,
    value: str | None = None,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo), ("name", name), ("value", value))
    pk = client.request("GET", f"/repos/{owner}/{repo}/actions/secrets/public-key") or {}
    key_id = pk.get("key_id")
    public_key = pk.get("key")
    if not key_id or not public_key:
        raise GitHubAPIError(500, "GET", f"/repos/{owner}/{repo}/actions/secrets/public-key", "missing key_id or key")
    encrypted = encrypt_secret(str(public_key), str(value))
    client.request(
        "PUT",
        f"/repos/{owner}/{repo}/actions/secrets/{name}",
        json_body={"encrypted_value": encrypted, "key_id": key_id},
    )
    return {"set": True, "name": name, "key_id": key_id, "owner": owner, "repo": repo}


def _act_delete_repo_secret(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    name: str | None = None,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo), ("name", name))
    client.request("DELETE", f"/repos/{owner}/{repo}/actions/secrets/{name}")
    return {"deleted": True, "name": name}


def _act_list_org_secrets(
    client: GitHubClient,
    *,
    org: str | None = None,
    per_page: int | None = None,
    page: int | None = None,
    max_pages: int | None = None,
    **_kw: Any,
) -> dict:
    _require(("org", org))
    if max_pages is None:
        data = client.request(
            "GET",
            f"/orgs/{org}/actions/secrets",
            params={"per_page": per_page or _DEFAULT_PER_PAGE, "page": page or 1},
        ) or {}
        secrets = data.get("secrets") if isinstance(data, dict) else []
    else:
        secrets = client.paginate(
            "GET",
            f"/orgs/{org}/actions/secrets",
            per_page=per_page,
            page=page,
            max_pages=max_pages,
            list_key="secrets",
        )
    items = [
        {"name": s.get("name"), "created_at": s.get("created_at"), "updated_at": s.get("updated_at")}
        for s in (secrets or [])
        if isinstance(s, dict)
    ]
    return {"count": len(items), "secrets": items}


def _act_set_org_secret(
    client: GitHubClient,
    *,
    org: str | None = None,
    name: str | None = None,
    value: str | None = None,
    visibility: str | None = "all",
    **_kw: Any,
) -> dict:
    _require(("org", org), ("name", name), ("value", value))
    pk = client.request("GET", f"/orgs/{org}/actions/secrets/public-key") or {}
    key_id = pk.get("key_id")
    public_key = pk.get("key")
    if not key_id or not public_key:
        raise GitHubAPIError(500, "GET", f"/orgs/{org}/actions/secrets/public-key", "missing key_id or key")
    encrypted = encrypt_secret(str(public_key), str(value))
    body: dict[str, Any] = {
        "encrypted_value": encrypted,
        "key_id": key_id,
        "visibility": visibility or "all",
    }
    client.request("PUT", f"/orgs/{org}/actions/secrets/{name}", json_body=body)
    return {"set": True, "name": name, "org": org, "key_id": key_id, "visibility": body["visibility"]}


def _act_delete_org_secret(
    client: GitHubClient,
    *,
    org: str | None = None,
    name: str | None = None,
    **_kw: Any,
) -> dict:
    _require(("org", org), ("name", name))
    client.request("DELETE", f"/orgs/{org}/actions/secrets/{name}")
    return {"deleted": True, "name": name, "org": org}


def _act_list_webhooks(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    per_page: int | None = None,
    page: int | None = None,
    max_pages: int | None = None,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo))
    hooks = client.paginate(
        "GET",
        f"/repos/{owner}/{repo}/hooks",
        per_page=per_page,
        page=page,
        max_pages=max_pages,
    )
    return {"count": len(hooks), "webhooks": [_webhook_summary(h) for h in hooks if isinstance(h, dict)]}


def _act_create_webhook(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    config: dict | None = None,
    events: list | None = None,
    active: Any = True,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo))
    if not config or not isinstance(config, dict):
        raise _ConfigError("config is required (dict with at least 'url')")
    body = {
        "name": "web",
        "active": True if active is None else bool(active),
        "events": list(events) if events is not None else ["push"],
        "config": config,
    }
    data = client.request("POST", f"/repos/{owner}/{repo}/hooks", json_body=body) or {}
    return _webhook_summary(data)


def _act_delete_webhook(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    hook_id: Any = None,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo), ("hook_id", hook_id))
    client.request("DELETE", f"/repos/{owner}/{repo}/hooks/{hook_id}")
    return {"deleted": True, "hook_id": hook_id}


def _act_create_issue(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    title: str | None = None,
    body: str | None = None,
    assignees: list | None = None,
    labels: list | None = None,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo), ("title", title))
    payload: dict[str, Any] = {"title": title}
    if body is not None:
        payload["body"] = body
    if assignees is not None:
        payload["assignees"] = list(assignees)
    if labels is not None:
        payload["labels"] = list(labels)
    data = client.request("POST", f"/repos/{owner}/{repo}/issues", json_body=payload) or {}
    return _issue_summary(data)


def _act_list_issues(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    state: str | None = "open",
    labels: Any = None,
    assignee: str | None = None,
    per_page: int | None = None,
    page: int | None = None,
    max_pages: int | None = None,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo))
    params: dict[str, Any] = {"state": state or "open"}
    if labels is not None:
        if isinstance(labels, list):
            params["labels"] = ",".join(str(x) for x in labels)
        else:
            params["labels"] = str(labels)
    if assignee:
        params["assignee"] = assignee
    issues = client.paginate(
        "GET",
        f"/repos/{owner}/{repo}/issues",
        params=params,
        per_page=per_page,
        page=page,
        max_pages=max_pages,
    )
    # Filter out PRs that appear in the issues endpoint.
    only_issues = [i for i in issues if isinstance(i, dict) and "pull_request" not in i]
    return {"count": len(only_issues), "issues": [_issue_summary(i) for i in only_issues]}


def _act_create_pull_request(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    title: str | None = None,
    head: str | None = None,
    base: str | None = None,
    body: str | None = None,
    draft: Any = False,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo), ("title", title), ("head", head), ("base", base))
    payload: dict[str, Any] = {
        "title": title,
        "head": head,
        "base": base,
        "draft": bool(draft) if draft is not None else False,
    }
    if body is not None:
        payload["body"] = body
    data = client.request("POST", f"/repos/{owner}/{repo}/pulls", json_body=payload) or {}
    return _pr_summary(data)


def _act_merge_pull_request(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    number: Any = None,
    method: str | None = "merge",
    commit_title: str | None = None,
    commit_message: str | None = None,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo), ("number", number))
    payload: dict[str, Any] = {"merge_method": method or "merge"}
    if commit_title:
        payload["commit_title"] = commit_title
    if commit_message:
        payload["commit_message"] = commit_message
    data = client.request(
        "PUT",
        f"/repos/{owner}/{repo}/pulls/{number}/merge",
        json_body=payload,
    ) or {}
    return {
        "merged": data.get("merged"),
        "sha": data.get("sha"),
        "message": data.get("message"),
        "number": number,
    }


def _act_list_pull_requests(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    state: str | None = "open",
    head: str | None = None,
    base: str | None = None,
    per_page: int | None = None,
    page: int | None = None,
    max_pages: int | None = None,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo))
    params: dict[str, Any] = {"state": state or "open"}
    if head:
        params["head"] = head
    if base:
        params["base"] = base
    prs = client.paginate(
        "GET",
        f"/repos/{owner}/{repo}/pulls",
        params=params,
        per_page=per_page,
        page=page,
        max_pages=max_pages,
    )
    return {"count": len(prs), "pull_requests": [_pr_summary(p) for p in prs if isinstance(p, dict)]}


def _act_create_release(
    client: GitHubClient,
    *,
    owner: str | None = None,
    repo: str | None = None,
    tag_name: str | None = None,
    name: str | None = None,
    body: str | None = None,
    draft: Any = False,
    prerelease: Any = False,
    **_kw: Any,
) -> dict:
    _require(("owner", owner), ("repo", repo), ("tag_name", tag_name))
    payload: dict[str, Any] = {
        "tag_name": tag_name,
        "draft": bool(draft) if draft is not None else False,
        "prerelease": bool(prerelease) if prerelease is not None else False,
    }
    if name is not None:
        payload["name"] = name
    if body is not None:
        payload["body"] = body
    data = client.request("POST", f"/repos/{owner}/{repo}/releases", json_body=payload) or {}
    return _release_summary(data)


def _act_raw_request(
    client: GitHubClient,
    *,
    method: str | None = None,
    path: str | None = None,
    params: dict | None = None,
    body: Any = None,
    headers: dict | None = None,
    **_kw: Any,
) -> dict:
    _require(("method", method), ("path", path))
    method_u = str(method).upper()
    if method_u not in {"GET", "POST", "PATCH", "PUT", "DELETE", "HEAD"}:
        raise _ConfigError(f"unsupported method '{method}'")
    result = client.request(
        method_u,
        str(path),
        params=params,
        json_body=body,
        headers=headers,
    )
    return {"result": result}


_HANDLERS: dict[str, Any] = {
    "get_user": _act_get_user,
    "list_repos": _act_list_repos,
    "get_repo": _act_get_repo,
    "create_repo": _act_create_repo,
    "delete_repo": _act_delete_repo,
    "archive_repo": _act_archive_repo,
    "add_collaborator": _act_add_collaborator,
    "remove_collaborator": _act_remove_collaborator,
    "list_branches": _act_list_branches,
    "create_branch": _act_create_branch,
    "protect_branch": _act_protect_branch,
    "unprotect_branch": _act_unprotect_branch,
    "list_deploy_keys": _act_list_deploy_keys,
    "add_deploy_key": _act_add_deploy_key,
    "delete_deploy_key": _act_delete_deploy_key,
    "generate_deploy_key_and_add": _act_generate_deploy_key_and_add,
    "list_repo_secrets": _act_list_repo_secrets,
    "set_repo_secret": _act_set_repo_secret,
    "delete_repo_secret": _act_delete_repo_secret,
    "list_org_secrets": _act_list_org_secrets,
    "set_org_secret": _act_set_org_secret,
    "delete_org_secret": _act_delete_org_secret,
    "list_webhooks": _act_list_webhooks,
    "create_webhook": _act_create_webhook,
    "delete_webhook": _act_delete_webhook,
    "create_issue": _act_create_issue,
    "list_issues": _act_list_issues,
    "create_pull_request": _act_create_pull_request,
    "merge_pull_request": _act_merge_pull_request,
    "list_pull_requests": _act_list_pull_requests,
    "create_release": _act_create_release,
    "raw_request": _act_raw_request,
}


# ---------------------------------------------------------------------------
# Main dispatch
# ---------------------------------------------------------------------------


def _github_integration(
    action: str,
    account_name: str | None = None,
    owner: str | None = None,
    repo: str | None = None,
    name: str | None = None,
    private: Any = None,
    description: str | None = None,
    org: str | None = None,
    auto_init: Any = None,
    gitignore_template: str | None = None,
    license_template: str | None = None,
    archive: Any = None,
    username: str | None = None,
    permission: str | None = None,
    branch: str | None = None,
    from_sha: str | None = None,
    options: Any = None,
    title: str | None = None,
    key: str | None = None,
    read_only: Any = None,
    key_id: Any = None,
    save_private_key_path: str | None = None,
    value: str | None = None,
    visibility: str | None = None,
    affiliation: str | None = None,
    config: Any = None,
    events: Any = None,
    active: Any = None,
    hook_id: Any = None,
    body: Any = None,
    assignees: Any = None,
    labels: Any = None,
    state: str | None = None,
    assignee: str | None = None,
    head: str | None = None,
    base: str | None = None,
    draft: Any = None,
    number: Any = None,
    method: str | None = None,
    commit_title: str | None = None,
    commit_message: str | None = None,
    tag_name: str | None = None,
    prerelease: Any = None,
    path: str | None = None,
    params: Any = None,
    headers: Any = None,
    per_page: Any = None,
    page: Any = None,
    max_pages: Any = None,
) -> str:
    act = (action or "").strip()
    if act not in _VALID_ACTIONS:
        return _envelope(
            False,
            act,
            error="invalid action. Must be one of: " + ", ".join(sorted(_VALID_ACTIONS)),
        )

    if act == "list_accounts":
        return _envelope(True, act, data={"accounts": list_accounts()})

    try:
        label, token, base_url = resolve_credentials(account_name)
    except _ConfigError as exc:
        return _envelope(False, act, account=account_name, error=str(exc))

    client = GitHubClient(token=token, base_url=base_url)
    handler = _HANDLERS.get(act)
    if handler is None:
        return _envelope(False, act, account=label, error=f"unhandled action '{act}'")

    kwargs: dict[str, Any] = {
        "owner": owner,
        "repo": repo,
        "name": name,
        "private": True if private is None and act == "create_repo" else private,
        "description": description,
        "org": org,
        "auto_init": True if auto_init is None and act == "create_repo" else auto_init,
        "gitignore_template": gitignore_template,
        "license_template": license_template,
        "archive": True if archive is None and act == "archive_repo" else archive,
        "username": username,
        "permission": permission or ("push" if act == "add_collaborator" else permission),
        "branch": branch,
        "from_sha": from_sha,
        "options": options if isinstance(options, dict) else (options or None),
        "title": title,
        "key": key,
        "read_only": True if read_only is None and act in ("add_deploy_key", "generate_deploy_key_and_add") else read_only,
        "key_id": key_id,
        "save_private_key_path": save_private_key_path,
        "value": value,
        "visibility": visibility,
        "affiliation": affiliation,
        "config": config if isinstance(config, dict) else config,
        "events": events,
        "active": True if active is None and act == "create_webhook" else active,
        "hook_id": hook_id,
        "body": body,
        "assignees": assignees,
        "labels": labels,
        "state": state,
        "assignee": assignee,
        "head": head,
        "base": base,
        "draft": draft,
        "number": number,
        "method": method,
        "commit_title": commit_title,
        "commit_message": commit_message,
        "tag_name": tag_name,
        "prerelease": prerelease,
        "path": path,
        "params": params if isinstance(params, dict) else params,
        "headers": headers if isinstance(headers, dict) else headers,
        "per_page": int(per_page) if per_page is not None else None,
        "page": int(page) if page is not None else None,
        "max_pages": int(max_pages) if max_pages is not None else None,
    }

    try:
        data = handler(client, **kwargs)
    except _ConfigError as exc:
        return _envelope(False, act, account=label, error=str(exc))
    except GitHubRateLimitError as exc:
        return _envelope(False, act, account=label, error=str(exc))
    except GitHubAPIError as exc:
        return _envelope(False, act, account=label, error=str(exc))
    except requests.RequestException as exc:
        # Never include request headers (would leak Authorization).
        return _envelope(False, act, account=label, error=f"HTTP error: {exc.__class__.__name__}: {exc}")
    except subprocess.CalledProcessError as exc:
        return _envelope(False, act, account=label, error=f"ssh-keygen failed (exit {exc.returncode})")
    except OSError as exc:
        return _envelope(False, act, account=label, error=f"filesystem error: {exc}")
    except Exception as exc:  # noqa: BLE001 — keep tool resilient
        return _envelope(False, act, account=label, error=f"{exc.__class__.__name__}: {exc}")

    return _envelope(True, act, account=label, data=data)


register(
    Tool(
        name="github_integration",
        description=(
            "Multi-account GitHub REST API integration (repos, collaborators, branches, deploy keys, "
            "Actions secrets, webhooks, issues, PRs, releases, plus raw_request passthrough). "
            "Every action except list_accounts requires account_name, which maps to "
            "GITHUB_<ACCOUNT>_TOKEN (and optional GITHUB_<ACCOUNT>_BASE_URL). "
            "Call list_accounts first to see configured accounts. Never paste tokens into chat — "
            "read them from env. Use generate_deploy_key_and_add to create an ed25519 deploy key "
            "locally and attach it; use set_repo_secret / set_org_secret for encrypted Actions secrets."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "Operation to perform.",
                    "enum": sorted(_VALID_ACTIONS),
                },
                "account_name": {
                    "type": "string",
                    "description": (
                        "Named account (maps to GITHUB_<ACCOUNT>_TOKEN, uppercased). "
                        "Required for every action except list_accounts."
                    ),
                },
                "owner": {"type": "string", "description": "Repository owner (user or org login)."},
                "repo": {"type": "string", "description": "Repository name."},
                "name": {
                    "type": "string",
                    "description": "Repo name (create_repo) or secret name (set/delete_*_secret).",
                },
                "private": {"type": "boolean", "description": "create_repo: make the repo private (default true)."},
                "description": {"type": "string", "description": "Repo or release description/body text."},
                "org": {"type": "string", "description": "Organization login for create_repo / org secrets."},
                "auto_init": {"type": "boolean", "description": "create_repo: initialize with README (default true)."},
                "gitignore_template": {"type": "string", "description": "create_repo: gitignore template name."},
                "license_template": {"type": "string", "description": "create_repo: license template key."},
                "archive": {"type": "boolean", "description": "archive_repo: true to archive, false to unarchive."},
                "username": {"type": "string", "description": "Collaborator GitHub username."},
                "permission": {
                    "type": "string",
                    "description": "add_collaborator permission: pull/triage/push/maintain/admin (default push).",
                },
                "branch": {"type": "string", "description": "Branch name for branch actions."},
                "from_sha": {"type": "string", "description": "create_branch: commit SHA to branch from."},
                "options": {
                    "type": "object",
                    "description": "protect_branch: protection rules dict (passed through to GitHub API).",
                },
                "title": {"type": "string", "description": "Title for deploy key / issue / PR."},
                "key": {"type": "string", "description": "add_deploy_key: public SSH key text."},
                "read_only": {"type": "boolean", "description": "Deploy key read-only flag (default true)."},
                "key_id": {"type": "integer", "description": "Deploy key id for delete_deploy_key."},
                "save_private_key_path": {
                    "type": "string",
                    "description": (
                        "generate_deploy_key_and_add: where to save the private key "
                        "(default ~/.ssh/<owner>-<repo>-<timestamp>-ed25519)."
                    ),
                },
                "value": {"type": "string", "description": "Secret plaintext value for set_repo_secret / set_org_secret."},
                "visibility": {
                    "type": "string",
                    "description": "list_repos: all/public/private; set_org_secret: all/private/selected.",
                },
                "affiliation": {
                    "type": "string",
                    "description": "list_repos: comma-separated owner,collaborator,organization_member.",
                },
                "config": {
                    "type": "object",
                    "description": "create_webhook: {url, content_type, secret, insecure_ssl, ...}.",
                },
                "events": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "create_webhook: event names (default ['push']).",
                },
                "active": {"type": "boolean", "description": "create_webhook: whether the hook is active."},
                "hook_id": {"type": "integer", "description": "Webhook id for delete_webhook."},
                "body": {
                    "description": "Issue/PR/release body text, or raw_request JSON body.",
                },
                "assignees": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "create_issue: assignee logins.",
                },
                "labels": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "create_issue / list_issues labels.",
                },
                "state": {"type": "string", "description": "list_issues / list_pull_requests: open/closed/all."},
                "assignee": {"type": "string", "description": "list_issues: filter by assignee login (or 'none'/'*')."},
                "head": {"type": "string", "description": "PR head branch (create/list)."},
                "base": {"type": "string", "description": "PR base branch (create/list)."},
                "draft": {"type": "boolean", "description": "create_pull_request / create_release draft flag."},
                "number": {"type": "integer", "description": "Pull request number for merge_pull_request."},
                "method": {
                    "type": "string",
                    "description": "raw_request HTTP method, or merge_pull_request merge method (merge/squash/rebase).",
                },
                "commit_title": {"type": "string", "description": "merge_pull_request commit title."},
                "commit_message": {"type": "string", "description": "merge_pull_request commit message."},
                "tag_name": {"type": "string", "description": "create_release tag name."},
                "prerelease": {"type": "boolean", "description": "create_release prerelease flag."},
                "path": {
                    "type": "string",
                    "description": "raw_request: API path, e.g. '/repos/{owner}/{repo}' or '/rate_limit'.",
                },
                "params": {"type": "object", "description": "raw_request: query string parameters."},
                "headers": {"type": "object", "description": "raw_request: extra headers (Authorization is always set)."},
                "per_page": {"type": "integer", "description": "Pagination page size (default 30)."},
                "page": {"type": "integer", "description": "Pagination page number (1-based)."},
                "max_pages": {
                    "type": "integer",
                    "description": "When set, auto-paginate up to this many pages and merge results.",
                },
            },
            "required": ["action"],
        },
        handler=_github_integration,
    )
)
