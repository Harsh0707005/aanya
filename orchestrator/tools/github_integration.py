"""Comprehensive multi-account GitHub integration via the REST API (v3, ``2022-11-28``).

Covers repos, branches/tags, pull requests, issues/comments, webhooks, Actions
secrets, SSH deploy keys, and releases, plus a ``generic_call`` passthrough
that can reach any REST endpoint GitHub exposes.

Never asks the user for secret values (see CLAUDE.md's credential policy) —
tokens are read from environment variables at call time, never hardcoded and
never echoed back in error messages.

Multi-account / Enterprise resolution, per call:
    GITHUB_<ACCOUNT>_TOKEN      (required — <ACCOUNT> is the uppercased
                                 account_name; account_name defaults to
                                 "default" when omitted, matching
                                 GITHUB_DEFAULT_TOKEN)
    GITHUB_<ACCOUNT>_API_URL    (optional — GitHub Enterprise base REST URL;
                                 defaults to https://api.github.com)

Call action=list_accounts to discover which GITHUB_*_TOKEN accounts are
configured (no remote validation, never errors even with zero tokens set).

Example calls:
    github_integration(action="list_accounts")
    github_integration(action="get_user", account_name="work")
    github_integration(action="list_repos", account_name="work", visibility="private", all=True)
    github_integration(action="get_repo", account_name="work", owner="acme", repo="widgets")
    github_integration(action="create_repo", account_name="work", name="widgets", private=True, auto_init=True)
    github_integration(action="update_repo", account_name="work", owner="acme", repo="widgets", has_wiki=False)
    github_integration(action="add_collaborator", account_name="work", owner="acme", repo="widgets",
                        username="octocat", permission="push")
    github_integration(action="create_branch", account_name="work", owner="acme", repo="widgets",
                        branch="feature/x", from_ref="main")
    github_integration(action="protect_branch", account_name="work", owner="acme", repo="widgets",
                        branch="main", enforce_admins=True)
    github_integration(action="open_pull_request", account_name="work", owner="acme", repo="widgets",
                        title="Add feature", head="feature/x", base="main")
    github_integration(action="merge_pull_request", account_name="work", owner="acme", repo="widgets",
                        number=42, merge_method="squash")
    github_integration(action="create_issue", account_name="work", owner="acme", repo="widgets",
                        title="Bug report", body="Steps to reproduce...")
    github_integration(action="comment_issue", account_name="work", owner="acme", repo="widgets",
                        number=7, body="Looking into this.")
    github_integration(action="create_webhook", account_name="work", owner="acme", repo="widgets",
                        url="https://example.com/hook", events=["push"])
    github_integration(action="create_secret", account_name="work", owner="acme", repo="widgets",
                        name="API_KEY", value="s3cr3t")
    github_integration(action="create_secret", account_name="work", org="acme", name="API_KEY",
                        value="s3cr3t", visibility="all")
    github_integration(action="create_deploy_key", account_name="work", owner="acme", repo="widgets",
                        generate=True, read_only=True)
    github_integration(action="create_release", account_name="work", owner="acme", repo="widgets",
                        tag_name="v1.0.0", name="v1.0.0", generate_release_notes=True)
    github_integration(action="delete_release", account_name="work", owner="acme", repo="widgets",
                        release_id=123456, delete_tag=True)
    github_integration(action="generic_call", account_name="work", method="GET",
                        path="/repos/acme/widgets/commits", params={"per_page": 100}, all=True)
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import json
import os
import re
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from nacl import encoding as nacl_encoding
from nacl import public as nacl_public

try:
    from cryptography.exceptions import UnsupportedAlgorithm
except ImportError:  # pragma: no cover — always present in modern cryptography
    UnsupportedAlgorithm = Exception  # type: ignore[assignment,misc]

from .base import Tool
from .. import credentials
from .registry import register

_DEFAULT_API_BASE = "https://api.github.com"
_TIMEOUT_SECONDS = 30
_MAX_RETRIES = 2
_BACKOFF_BASE = 0.75
_TRANSIENT_STATUS = frozenset({502, 503, 504})

_TOKEN_ENV_RE = re.compile(r"^GITHUB_(.+)_TOKEN$", re.IGNORECASE)
_LINK_NEXT_RE = re.compile(r'<([^>]+)>\s*;\s*rel="next"')
_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


class _ConfigError(Exception):
    """Resolution/argument problems — always turned into a clean error, never a raise out of the tool."""


class _ApiError(Exception):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class _RateLimitError(_ApiError):
    pass


@dataclass
class _Ctx:
    account: str
    token: str
    api_base: str


# ---------------------------------------------------------------------------
# Account resolution
# ---------------------------------------------------------------------------


def _discover_accounts(environ: dict[str, str] | None = None) -> list[str]:
    env = environ if environ is not None else os.environ
    labels: set[str] = set()
    for key, value in env.items():
        if not value or not str(value).strip():
            continue
        m = _TOKEN_ENV_RE.match(key)
        if m:
            labels.add(m.group(1).strip().lower())
    return sorted(labels)


def _env_lookup(env: dict[str, str], name: str) -> str | None:
    upper = name.upper()
    for k, v in env.items():
        if k.upper() == upper and (v or "").strip():
            return v.strip()
    return None


def _resolve_account(
    account_name: str | None = None, environ: dict[str, str] | None = None
) -> tuple[str, str, str]:
    """Return (account_label, token, api_base). Raises _ConfigError on failure."""
    env = environ if environ is not None else os.environ
    label = (account_name or "default").strip().lower()
    upper = label.upper()

    token = _env_lookup(env, f"GITHUB_{upper}_TOKEN")
    if not token:
        configured = _discover_accounts(env)
        hint = f" Configured accounts: {', '.join(configured)}." if configured else ""
        raise _ConfigError(
            f"no GitHub token configured for account '{label}'. Set GITHUB_{upper}_TOKEN.{hint}"
        )

    api_base = _env_lookup(env, f"GITHUB_{upper}_API_URL") or _DEFAULT_API_BASE
    return label, token, api_base.rstrip("/")


_USER_LOOKUP_TIMEOUT_S = 4.0


def _github_account_identity(api_url: str, token: str) -> str | None:
    """Best-effort GitHub login for a status label. Never raises."""
    try:
        resp = requests.get(
            f"{api_url.rstrip('/')}/user",
            headers=_auth_headers(token),
            timeout=_USER_LOOKUP_TIMEOUT_S,
        )
        data = resp.json()
    except Exception:  # noqa: BLE001 — listing must survive a network failure
        return None
    if resp.status_code != 200 or not isinstance(data, dict):
        return None
    login = data.get("login") or data.get("name")
    if isinstance(login, str) and login.strip():
        return login.strip()
    return None


def _list_accounts() -> dict:
    accounts = _discover_accounts()
    out = []
    for label in accounts:
        upper = label.upper()
        entry = {
            "account_name": label,
            "token_env": f"GITHUB_{upper}_TOKEN",
            "api_url_env": f"GITHUB_{upper}_API_URL",
            "api_url": os.environ.get(f"GITHUB_{upper}_API_URL") or _DEFAULT_API_BASE,
        }
        token = _env_lookup(os.environ, f"GITHUB_{upper}_TOKEN")
        if token:
            try:
                identity = _github_account_identity(entry["api_url"], token)
            except Exception:  # noqa: BLE001 — listing must never raise
                identity = None
            if identity:
                entry["identity"] = identity
        out.append(entry)
    return {"accounts": out, "count": len(out)}


# ---------------------------------------------------------------------------
# Input coercion (model args may arrive as JSON strings)
# ---------------------------------------------------------------------------


def _as_list(value: Any) -> list | None:
    if value is None:
        return None
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            parsed = json.loads(s)
        except json.JSONDecodeError:
            return [p.strip() for p in s.split(",") if p.strip()]
        return parsed if isinstance(parsed, list) else [parsed]
    return [value]


def _as_dict(value: Any) -> dict | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        parsed = json.loads(s)
        if not isinstance(parsed, dict):
            raise _ConfigError(f"expected a JSON object, got: {value!r}")
        return parsed
    raise _ConfigError(f"expected a dict, got {type(value).__name__}")


def _as_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in {"1", "true", "yes", "y", "on"}:
        return True
    if s in {"0", "false", "no", "n", "off"}:
        return False
    return None


def _as_int(value: Any, default: int | None = None) -> int | None:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _need(kw: dict, name: str, action: str) -> Any:
    v = kw.get(name)
    if v is None or (isinstance(v, str) and not v.strip()):
        raise _ConfigError(f"{name} is required for {action}.")
    return v


def _owner_repo(kw: dict, action: str) -> tuple[str, str]:
    return _need(kw, "owner", action), _need(kw, "repo", action)


def _redact(text: str, *secrets: str | None) -> str:
    out = text
    for s in secrets:
        if s:
            out = out.replace(s, "***")
    return out


# ---------------------------------------------------------------------------
# HTTP plumbing: auth, retries, pagination, rate limits
# ---------------------------------------------------------------------------


def _auth_headers(token: str, extra: dict | None = None) -> dict:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if extra:
        headers.update(extra)
    return headers


def _parse_link_next(link_header: str | None) -> str | None:
    if not link_header:
        return None
    m = _LINK_NEXT_RE.search(link_header)
    return m.group(1) if m else None


def _safe_json(resp: requests.Response) -> Any:
    if not resp.content:
        return None
    try:
        return resp.json()
    except ValueError:
        return resp.text


def _extract_error_message(resp: requests.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return (resp.text or "")[:500]
    if isinstance(body, dict):
        msg = body.get("message") or ""
        errors = body.get("errors")
        if errors:
            msg = f"{msg} ({errors})" if msg else str(errors)
        return msg or json.dumps(body)[:500]
    return str(body)[:500]


def _raise_for_status(resp: requests.Response, method: str, path: str) -> None:
    if resp.ok:
        return
    if resp.status_code in (403, 429):
        remaining = resp.headers.get("X-RateLimit-Remaining")
        reset = resp.headers.get("X-RateLimit-Reset")
        if remaining == "0" and reset:
            try:
                reset_str = datetime.datetime.fromtimestamp(
                    int(reset), tz=datetime.timezone.utc
                ).isoformat()
            except (ValueError, OSError):
                reset_str = reset
            raise _RateLimitError(
                f"GitHub API rate limit exceeded for {method} {path}. "
                f"Resets at {reset_str} (UTC).",
                status_code=resp.status_code,
            )
    raise _ApiError(
        f"GitHub API error {resp.status_code} on {method} {path}: {_extract_error_message(resp)}",
        status_code=resp.status_code,
    )


def _do_http(
    method: str,
    url: str,
    headers: dict,
    params: dict | None,
    json_body: Any,
    data: Any,
    max_retries: int = _MAX_RETRIES,
) -> requests.Response:
    attempt = 0
    while True:
        try:
            resp = requests.request(
                method,
                url,
                headers=headers,
                params=params,
                json=json_body,
                data=data,
                timeout=_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            attempt += 1
            if attempt > max_retries:
                raise _ApiError(f"GitHub API request failed ({method} {url}): {exc}") from exc
            time.sleep(_BACKOFF_BASE * (2 ** (attempt - 1)))
            continue
        if resp.status_code in _TRANSIENT_STATUS and attempt < max_retries:
            attempt += 1
            time.sleep(_BACKOFF_BASE * (2 ** (attempt - 1)))
            continue
        return resp


def _call(
    method: str,
    path: str,
    token: str,
    api_base: str,
    *,
    params: dict | None = None,
    json_body: Any = None,
    data: Any = None,
    headers: dict | None = None,
) -> tuple[Any, requests.Response]:
    url = path if path.startswith("http") else f"{api_base}{path}"
    resp = _do_http(method, url, _auth_headers(token, headers), params, json_body, data)
    _raise_for_status(resp, method, path)
    return _safe_json(resp), resp


def _paginate_all(
    method: str,
    path: str,
    token: str,
    api_base: str,
    *,
    params: dict | None = None,
    headers: dict | None = None,
    unwrap_key: str | None = None,
) -> list:
    results: list = []
    url = path if path.startswith("http") else f"{api_base}{path}"
    query = dict(params or {})
    while url:
        resp = _do_http(method, url, _auth_headers(token, headers), query, None, None)
        _raise_for_status(resp, method, path)
        body = _safe_json(resp)
        if unwrap_key and isinstance(body, dict):
            results.extend(body.get(unwrap_key) or [])
        elif isinstance(body, list):
            results.extend(body)
        elif body is not None:
            results.append(body)
        url = _parse_link_next(resp.headers.get("Link"))
        query = None  # the next URL already carries the full query string
    return results


def _paged_list(
    ctx: _Ctx,
    path: str,
    kw: dict,
    extra_params: dict | None = None,
    unwrap_key: str | None = None,
) -> dict:
    params = dict(extra_params or {})
    params["per_page"] = _as_int(kw.get("per_page"), 30)
    if _as_bool(kw.get("all")):
        items = _paginate_all("GET", path, ctx.token, ctx.api_base, params=params, unwrap_key=unwrap_key)
        return {"items": items, "count": len(items)}
    params["page"] = _as_int(kw.get("page"), 1)
    data, _resp = _call("GET", path, ctx.token, ctx.api_base, params=params)
    items = (data.get(unwrap_key) or []) if (unwrap_key and isinstance(data, dict)) else data
    return {"items": items, "count": len(items) if isinstance(items, list) else None}


def _envelope(
    ok: bool,
    action: str,
    *,
    account: str | None = None,
    data: Any = None,
    error: str | None = None,
    status_code: int | None = None,
) -> str:
    body: dict[str, Any] = {"ok": ok, "action": action}
    if account is not None:
        body["account"] = account
    if data is not None:
        body["data"] = data
    if error is not None:
        body["error"] = error
    if status_code is not None:
        body["status_code"] = status_code
    return json.dumps(body, indent=2, default=str)


# ---------------------------------------------------------------------------
# SSH deploy-key generation (ED25519 preferred, RSA 4096 fallback)
# ---------------------------------------------------------------------------


def _slugify(name: str | None) -> str:
    slug = _SLUG_RE.sub("_", name.strip()) if name else ""
    return slug or f"key_{int(time.time())}"


def _generate_keypair():
    try:
        return ed25519.Ed25519PrivateKey.generate()
    except UnsupportedAlgorithm:
        return rsa.generate_private_key(public_exponent=65537, key_size=4096)


def _serialize_keypair(private_key) -> tuple[bytes, bytes]:
    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_openssh = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    )
    return priv_pem, pub_openssh


def _fingerprint_sha256(pub_openssh: bytes) -> str:
    parts = pub_openssh.decode("ascii").split()
    blob = base64.b64decode(parts[1])
    digest = hashlib.sha256(blob).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def _key_dir(account: str, repo: str) -> Path:
    return credentials.user_data_dir("github_keys") / account / repo


def _save_keypair(account: str, repo: str, base_name: str, priv_pem: bytes, pub_openssh: bytes) -> tuple[Path, Path]:
    d = _key_dir(account, repo)
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    priv_path = d / base_name
    pub_path = d / f"{base_name}.pub"
    priv_path.write_bytes(priv_pem)
    os.chmod(priv_path, 0o600)
    pub_path.write_bytes(pub_openssh + b"\n")
    os.chmod(pub_path, 0o600)
    return priv_path, pub_path


# ---------------------------------------------------------------------------
# Actions secrets encryption (PyNaCl SealedBox, GitHub's prescribed method)
# ---------------------------------------------------------------------------


def _encrypt_secret_value(public_key_b64: str, value: str) -> str:
    public_key = nacl_public.PublicKey(public_key_b64.encode("utf-8"), nacl_encoding.Base64Encoder())
    sealed_box = nacl_public.SealedBox(public_key)
    encrypted = sealed_box.encrypt(value.encode("utf-8"))
    return base64.b64encode(encrypted).decode("utf-8")


# ---------------------------------------------------------------------------
# Action handlers — each takes (ctx, **kw) -> dict, or raises _ConfigError/_ApiError
# ---------------------------------------------------------------------------


def _act_get_user(ctx: _Ctx, **kw: Any) -> dict:
    data, _resp = _call("GET", "/user", ctx.token, ctx.api_base)
    return {"user": data}


def _act_list_repos(ctx: _Ctx, **kw: Any) -> dict:
    params: dict[str, Any] = {}
    for k in ("visibility", "affiliation", "type", "sort", "direction"):
        v = kw.get(k)
        if v:
            params[k] = v
    return _paged_list(ctx, "/user/repos", kw, params)


def _act_get_repo(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "get_repo")
    data, _resp = _call("GET", f"/repos/{owner}/{repo}", ctx.token, ctx.api_base)
    return {"repo": data}


_BOOL_REPO_FIELDS = frozenset(
    {
        "private",
        "has_issues",
        "has_projects",
        "has_wiki",
        "allow_squash_merge",
        "allow_merge_commit",
        "allow_rebase_merge",
        "delete_branch_on_merge",
        "auto_init",
    }
)
_REPO_UPDATE_FIELDS = (
    "description",
    "homepage",
    "private",
    "has_issues",
    "has_projects",
    "has_wiki",
    "default_branch",
    "allow_squash_merge",
    "allow_merge_commit",
    "allow_rebase_merge",
    "delete_branch_on_merge",
)
_REPO_CREATE_ONLY_FIELDS = ("auto_init", "gitignore_template", "license_template")


def _repo_body_from_kw(kw: dict, fields: tuple) -> dict:
    body: dict[str, Any] = {}
    for f in fields:
        v = kw.get(f)
        if v is None:
            continue
        body[f] = _as_bool(v) if f in _BOOL_REPO_FIELDS else v
    topics = _as_list(kw.get("topics"))
    if topics is not None:
        body["topics"] = topics
    return body


def _act_create_repo(ctx: _Ctx, **kw: Any) -> dict:
    name = _need(kw, "name", "create_repo")
    body = {"name": name}
    body.update(_repo_body_from_kw(kw, _REPO_UPDATE_FIELDS + _REPO_CREATE_ONLY_FIELDS))
    org = kw.get("org")
    path = f"/orgs/{org}/repos" if org else "/user/repos"
    data, _resp = _call("POST", path, ctx.token, ctx.api_base, json_body=body)
    return {"repo": data}


def _act_delete_repo(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "delete_repo")
    _data, resp = _call("DELETE", f"/repos/{owner}/{repo}", ctx.token, ctx.api_base)
    return {"deleted": True, "status_code": resp.status_code}


def _act_update_repo(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "update_repo")
    body = _repo_body_from_kw(kw, _REPO_UPDATE_FIELDS)
    if not body and kw.get("topics") is None:
        raise _ConfigError("update_repo requires at least one field to update.")
    data, _resp = _call("PATCH", f"/repos/{owner}/{repo}", ctx.token, ctx.api_base, json_body=body)
    return {"repo": data}


def _act_add_collaborator(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "add_collaborator")
    username = _need(kw, "username", "add_collaborator")
    body = {"permission": kw["permission"]} if kw.get("permission") else None
    data, resp = _call(
        "PUT", f"/repos/{owner}/{repo}/collaborators/{username}", ctx.token, ctx.api_base, json_body=body
    )
    return {"invitation": data, "status_code": resp.status_code}


def _act_remove_collaborator(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "remove_collaborator")
    username = _need(kw, "username", "remove_collaborator")
    _data, resp = _call("DELETE", f"/repos/{owner}/{repo}/collaborators/{username}", ctx.token, ctx.api_base)
    return {"removed": True, "status_code": resp.status_code}


def _act_list_collaborators(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "list_collaborators")
    return _paged_list(ctx, f"/repos/{owner}/{repo}/collaborators", kw)


def _act_list_branches(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "list_branches")
    return _paged_list(ctx, f"/repos/{owner}/{repo}/branches", kw)


def _act_list_tags(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "list_tags")
    return _paged_list(ctx, f"/repos/{owner}/{repo}/tags", kw)


def _act_create_branch(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "create_branch")
    branch = _need(kw, "branch", "create_branch")
    sha = kw.get("base_sha")
    if not sha:
        from_ref = (kw.get("from_ref") or "main").strip()
        ref_lookup = from_ref[len("refs/"):] if from_ref.startswith("refs/") else f"heads/{from_ref}"
        ref_data, _resp = _call("GET", f"/repos/{owner}/{repo}/git/ref/{ref_lookup}", ctx.token, ctx.api_base)
        sha = (ref_data.get("object") or {}).get("sha") if isinstance(ref_data, dict) else None
        if not sha:
            raise _ConfigError(f"could not resolve base ref '{from_ref}' to a sha.")
    body = {"ref": f"refs/heads/{branch}", "sha": sha}
    data, _resp = _call("POST", f"/repos/{owner}/{repo}/git/refs", ctx.token, ctx.api_base, json_body=body)
    return {"ref": data}


def _act_protect_branch(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "protect_branch")
    branch = _need(kw, "branch", "protect_branch")
    enforce_admins = _as_bool(kw.get("enforce_admins"))
    body = {
        "required_status_checks": _as_dict(kw.get("required_status_checks")),
        "enforce_admins": enforce_admins if enforce_admins is not None else False,
        "required_pull_request_reviews": _as_dict(kw.get("required_pull_request_reviews")),
        "restrictions": _as_dict(kw.get("restrictions")),
    }
    data, _resp = _call(
        "PUT", f"/repos/{owner}/{repo}/branches/{branch}/protection", ctx.token, ctx.api_base, json_body=body
    )
    return {"protection": data}


def _act_list_pull_requests(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "list_pull_requests")
    params = {k: kw[k] for k in ("state", "head", "base") if kw.get(k)}
    return _paged_list(ctx, f"/repos/{owner}/{repo}/pulls", kw, params)


def _act_open_pull_request(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "open_pull_request")
    body = {
        "title": _need(kw, "title", "open_pull_request"),
        "head": _need(kw, "head", "open_pull_request"),
        "base": _need(kw, "base", "open_pull_request"),
    }
    if kw.get("body") is not None:
        body["body"] = kw["body"]
    draft = _as_bool(kw.get("draft"))
    if draft is not None:
        body["draft"] = draft
    data, _resp = _call("POST", f"/repos/{owner}/{repo}/pulls", ctx.token, ctx.api_base, json_body=body)
    return {"pull_request": data}


def _act_update_pull_request(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "update_pull_request")
    number = _need(kw, "number", "update_pull_request")
    body = {k: kw[k] for k in ("title", "body", "state", "base") if kw.get(k) is not None}
    draft = _as_bool(kw.get("draft"))
    if draft is not None:
        body["draft"] = draft
    data, _resp = _call("PATCH", f"/repos/{owner}/{repo}/pulls/{number}", ctx.token, ctx.api_base, json_body=body)
    return {"pull_request": data}


def _act_merge_pull_request(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "merge_pull_request")
    number = _need(kw, "number", "merge_pull_request")
    body = {k: kw[k] for k in ("merge_method", "commit_message", "commit_title") if kw.get(k)}
    data, _resp = _call(
        "PUT", f"/repos/{owner}/{repo}/pulls/{number}/merge", ctx.token, ctx.api_base, json_body=body
    )
    return {"merge": data}


def _act_list_issues(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = kw.get("owner"), kw.get("repo")
    params: dict[str, Any] = {}
    if kw.get("state"):
        params["state"] = kw["state"]
    labels = _as_list(kw.get("labels"))
    if labels:
        params["labels"] = ",".join(str(v) for v in labels)
    path = f"/repos/{owner}/{repo}/issues" if (owner and repo) else "/issues"
    return _paged_list(ctx, path, kw, params)


def _act_create_issue(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "create_issue")
    body: dict[str, Any] = {"title": _need(kw, "title", "create_issue")}
    if kw.get("body") is not None:
        body["body"] = kw["body"]
    assignees = _as_list(kw.get("assignees"))
    if assignees:
        body["assignees"] = assignees
    labels = _as_list(kw.get("labels"))
    if labels:
        body["labels"] = labels
    if kw.get("milestone") is not None:
        body["milestone"] = kw["milestone"]
    data, _resp = _call("POST", f"/repos/{owner}/{repo}/issues", ctx.token, ctx.api_base, json_body=body)
    return {"issue": data}


def _act_update_issue(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "update_issue")
    number = _need(kw, "number", "update_issue")
    body = {k: kw[k] for k in ("title", "body", "state", "milestone") if kw.get(k) is not None}
    assignees = _as_list(kw.get("assignees"))
    if assignees is not None:
        body["assignees"] = assignees
    labels = _as_list(kw.get("labels"))
    if labels is not None:
        body["labels"] = labels
    data, _resp = _call("PATCH", f"/repos/{owner}/{repo}/issues/{number}", ctx.token, ctx.api_base, json_body=body)
    return {"issue": data}


def _act_comment_issue(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "comment_issue")
    number = _need(kw, "number", "comment_issue")
    comment_body = _need(kw, "body", "comment_issue")
    data, _resp = _call(
        "POST", f"/repos/{owner}/{repo}/issues/{number}/comments", ctx.token, ctx.api_base,
        json_body={"body": comment_body},
    )
    return {"comment": data}


def _act_list_comments(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "list_comments")
    number = _need(kw, "number", "list_comments")
    return _paged_list(ctx, f"/repos/{owner}/{repo}/issues/{number}/comments", kw)


def _act_create_webhook(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "create_webhook")
    url = _need(kw, "url", "create_webhook")
    config: dict[str, Any] = {"url": url, "content_type": kw.get("content_type") or "json"}
    if kw.get("secret"):
        config["secret"] = kw["secret"]
    body: dict[str, Any] = {"name": "web", "config": config}
    events = _as_list(kw.get("events"))
    if events:
        body["events"] = events
    active = _as_bool(kw.get("active"))
    if active is not None:
        body["active"] = active
    data, _resp = _call("POST", f"/repos/{owner}/{repo}/hooks", ctx.token, ctx.api_base, json_body=body)
    return {"webhook": data}


def _act_list_webhooks(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "list_webhooks")
    return _paged_list(ctx, f"/repos/{owner}/{repo}/hooks", kw)


def _act_delete_webhook(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "delete_webhook")
    hook_id = _need(kw, "hook_id", "delete_webhook")
    _data, resp = _call("DELETE", f"/repos/{owner}/{repo}/hooks/{hook_id}", ctx.token, ctx.api_base)
    return {"deleted": True, "status_code": resp.status_code}


def _secret_scope(kw: dict, action: str) -> tuple[str, str, str]:
    owner, repo, org = kw.get("owner"), kw.get("repo"), kw.get("org")
    if repo:
        if not owner:
            raise _ConfigError(f"owner is required together with repo for {action}.")
        return "repo", f"/repos/{owner}/{repo}/actions/secrets", f"{owner}/{repo}"
    if org:
        return "org", f"/orgs/{org}/actions/secrets", org
    raise _ConfigError(f"either (owner and repo) or org is required for {action}.")


def _act_create_secret(ctx: _Ctx, **kw: Any) -> dict:
    name = _need(kw, "name", "create_secret")
    value = kw.get("value")
    if value is None:
        raise _ConfigError("value is required for create_secret.")
    scope_kind, base_path, scope_label = _secret_scope(kw, "create_secret")

    pk_data, _resp = _call("GET", f"{base_path}/public-key", ctx.token, ctx.api_base)
    key_id = pk_data.get("key_id") if isinstance(pk_data, dict) else None
    key_b64 = pk_data.get("key") if isinstance(pk_data, dict) else None
    if not key_id or not key_b64:
        raise _ConfigError("could not retrieve the Actions secrets public key from GitHub.")

    body: dict[str, Any] = {
        "encrypted_value": _encrypt_secret_value(key_b64, str(value)),
        "key_id": key_id,
    }
    if scope_kind == "org":
        body["visibility"] = kw.get("visibility") or "all"
        selected = _as_list(kw.get("selected_repository_ids"))
        if selected:
            body["selected_repository_ids"] = selected
    _data, resp = _call("PUT", f"{base_path}/{name}", ctx.token, ctx.api_base, json_body=body)
    return {"scope": scope_label, "name": name, "status_code": resp.status_code}


def _act_list_secrets(ctx: _Ctx, **kw: Any) -> dict:
    _kind, base_path, scope_label = _secret_scope(kw, "list_secrets")
    result = _paged_list(ctx, base_path, kw, unwrap_key="secrets")
    result["scope"] = scope_label
    return result


def _act_delete_secret(ctx: _Ctx, **kw: Any) -> dict:
    name = _need(kw, "name", "delete_secret")
    _kind, base_path, scope_label = _secret_scope(kw, "delete_secret")
    _data, resp = _call("DELETE", f"{base_path}/{name}", ctx.token, ctx.api_base)
    return {"deleted": True, "scope": scope_label, "name": name, "status_code": resp.status_code}


def _act_create_deploy_key(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "create_deploy_key")
    title = kw.get("title") or kw.get("key_name") or f"aanya-{int(time.time())}"
    read_only = _as_bool(kw.get("read_only"))
    read_only = True if read_only is None else read_only
    public_key = kw.get("public_key")

    generated: dict[str, Any] = {}
    if not public_key or _as_bool(kw.get("generate")):
        private_key = _generate_keypair()
        priv_pem, pub_openssh = _serialize_keypair(private_key)
        base_name = _slugify(kw.get("key_name") or title)
        priv_path, _pub_path = _save_keypair(ctx.account, repo, base_name, priv_pem, pub_openssh)
        public_key = pub_openssh.decode("ascii")
        generated = {
            "public_key": public_key,
            "fingerprint": _fingerprint_sha256(pub_openssh),
            "key_path": str(priv_path),
        }
    if not public_key:
        raise _ConfigError("public_key is required for create_deploy_key when generate is not set.")

    body = {"title": title, "key": public_key, "read_only": bool(read_only)}
    data, _resp = _call("POST", f"/repos/{owner}/{repo}/keys", ctx.token, ctx.api_base, json_body=body)
    return {"deploy_key": data, **generated}


def _act_list_deploy_keys(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "list_deploy_keys")
    return _paged_list(ctx, f"/repos/{owner}/{repo}/keys", kw)


def _act_delete_deploy_key(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "delete_deploy_key")
    key_id = _need(kw, "key_id", "delete_deploy_key")
    _data, resp = _call("DELETE", f"/repos/{owner}/{repo}/keys/{key_id}", ctx.token, ctx.api_base)
    return {"deleted": True, "status_code": resp.status_code}


def _act_list_releases(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "list_releases")
    return _paged_list(ctx, f"/repos/{owner}/{repo}/releases", kw)


def _act_create_release(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "create_release")
    body: dict[str, Any] = {"tag_name": _need(kw, "tag_name", "create_release")}
    for k in ("target_commitish", "name", "body"):
        v = kw.get(k)
        if v is not None:
            body[k] = v
    for flag in ("draft", "prerelease", "generate_release_notes"):
        v = _as_bool(kw.get(flag))
        if v is not None:
            body[flag] = v
    data, _resp = _call("POST", f"/repos/{owner}/{repo}/releases", ctx.token, ctx.api_base, json_body=body)
    result: dict[str, Any] = {"release": data}

    assets_in = _as_list(kw.get("assets"))
    if assets_in:
        upload_url_tmpl = (data.get("upload_url") or "") if isinstance(data, dict) else ""
        base_upload = upload_url_tmpl.split("{", 1)[0]
        uploaded = []
        for asset in assets_in:
            if not isinstance(asset, dict):
                continue
            path = asset.get("path")
            asset_name = asset.get("name") or os.path.basename(path or "")
            content_type = asset.get("content_type") or "application/octet-stream"
            if not path or not os.path.isfile(path):
                uploaded.append({"name": asset_name, "error": f"file not found: {path}"})
                continue
            with open(path, "rb") as f:
                content = f.read()
            upload_url = f"{base_upload}?name={urllib.parse.quote(asset_name)}"
            resp = _do_http(
                "POST", upload_url, _auth_headers(ctx.token, {"Content-Type": content_type}), None, None, content
            )
            _raise_for_status(resp, "POST", "upload release asset")
            uploaded.append(_safe_json(resp))
        result["uploaded_assets"] = uploaded
    return result


def _act_delete_release(ctx: _Ctx, **kw: Any) -> dict:
    owner, repo = _owner_repo(kw, "delete_release")
    release_id = _need(kw, "release_id", "delete_release")
    tag_name = None
    if _as_bool(kw.get("delete_tag")):
        rel_data, _resp = _call(
            "GET", f"/repos/{owner}/{repo}/releases/{release_id}", ctx.token, ctx.api_base
        )
        tag_name = rel_data.get("tag_name") if isinstance(rel_data, dict) else None
    _data, resp = _call("DELETE", f"/repos/{owner}/{repo}/releases/{release_id}", ctx.token, ctx.api_base)
    result = {"deleted": True, "release_id": release_id, "status_code": resp.status_code}
    if tag_name:
        _call("DELETE", f"/repos/{owner}/{repo}/git/refs/tags/{tag_name}", ctx.token, ctx.api_base)
        result["tag_deleted"] = tag_name
    return result


def _act_generic_call(ctx: _Ctx, **kw: Any) -> dict:
    method = (kw.get("method") or "GET").upper().strip()
    path = kw.get("path")
    if not path:
        raise _ConfigError("path is required for generic_call.")
    if not path.startswith("http") and not path.startswith("/"):
        path = "/" + path
    params = _as_dict(kw.get("params")) or {}
    json_body = _as_dict(kw.get("json")) if isinstance(kw.get("json"), str) else kw.get("json")
    data = kw.get("data")
    headers = _as_dict(kw.get("headers"))

    if _as_bool(kw.get("all")):
        items = _paginate_all(method, path, ctx.token, ctx.api_base, params=params, headers=headers)
        return {"result": items, "count": len(items)}
    result, resp = _call(
        method, path, ctx.token, ctx.api_base, params=params, json_body=json_body, data=data, headers=headers
    )
    return {"result": result, "status_code": resp.status_code}


_ACTION_HANDLERS: dict[str, Callable[..., dict]] = {
    "get_user": _act_get_user,
    "list_repos": _act_list_repos,
    "get_repo": _act_get_repo,
    "create_repo": _act_create_repo,
    "delete_repo": _act_delete_repo,
    "update_repo": _act_update_repo,
    "add_collaborator": _act_add_collaborator,
    "remove_collaborator": _act_remove_collaborator,
    "list_collaborators": _act_list_collaborators,
    "list_branches": _act_list_branches,
    "list_tags": _act_list_tags,
    "create_branch": _act_create_branch,
    "protect_branch": _act_protect_branch,
    "list_pull_requests": _act_list_pull_requests,
    "open_pull_request": _act_open_pull_request,
    "update_pull_request": _act_update_pull_request,
    "merge_pull_request": _act_merge_pull_request,
    "list_issues": _act_list_issues,
    "create_issue": _act_create_issue,
    "update_issue": _act_update_issue,
    "comment_issue": _act_comment_issue,
    "list_comments": _act_list_comments,
    "create_webhook": _act_create_webhook,
    "list_webhooks": _act_list_webhooks,
    "delete_webhook": _act_delete_webhook,
    "create_secret": _act_create_secret,
    "list_secrets": _act_list_secrets,
    "delete_secret": _act_delete_secret,
    "create_deploy_key": _act_create_deploy_key,
    "list_deploy_keys": _act_list_deploy_keys,
    "delete_deploy_key": _act_delete_deploy_key,
    "list_releases": _act_list_releases,
    "create_release": _act_create_release,
    "delete_release": _act_delete_release,
    "generic_call": _act_generic_call,
}

_VALID_ACTIONS = frozenset({"list_accounts"} | set(_ACTION_HANDLERS))


# ---------------------------------------------------------------------------
# Main dispatch
# ---------------------------------------------------------------------------


def _github_integration(action: str, **kwargs: Any) -> str:
    act = (action or "").strip()
    if act not in _VALID_ACTIONS:
        return _envelope(False, act, error="invalid action. Must be one of: " + ", ".join(sorted(_VALID_ACTIONS)))

    if act == "list_accounts":
        return _envelope(True, act, data=_list_accounts())

    account_name = kwargs.pop("account_name", None)
    try:
        label, token, api_base = _resolve_account(account_name)
    except _ConfigError as exc:
        return _envelope(False, act, account=(account_name or "default"), error=str(exc))

    ctx = _Ctx(account=label, token=token, api_base=api_base)
    handler = _ACTION_HANDLERS[act]
    try:
        data = handler(ctx, **kwargs)
        return _envelope(True, act, account=label, data=data)
    except _ConfigError as exc:
        return _envelope(False, act, account=label, error=str(exc))
    except _RateLimitError as exc:
        return _envelope(False, act, account=label, error=_redact(str(exc), token), status_code=exc.status_code)
    except _ApiError as exc:
        return _envelope(False, act, account=label, error=_redact(str(exc), token), status_code=exc.status_code)
    except Exception as exc:  # noqa: BLE001 — tool contract: never raise
        return _envelope(False, act, account=label, error=_redact(f"error: {exc}", token))


register(
    Tool(
        name="github_integration",
        description=(
            "Comprehensive multi-account GitHub integration: repos (create/get/update/delete, "
            "collaborators, branches, tags, branch protection), pull requests, issues/comments, "
            "webhooks, Actions secrets (repo or org, PyNaCl-encrypted), SSH deploy keys (can "
            "generate a fresh ED25519/RSA keypair), releases (with asset upload), plus a "
            "generic_call passthrough for any REST endpoint. Call list_accounts first to see "
            "which GITHUB_<ACCOUNT>_TOKEN env vars are configured — works even with none set."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "Operation to perform.", "enum": sorted(_VALID_ACTIONS)},
                "account_name": {
                    "type": "string",
                    "description": "Named account (maps to GITHUB_<ACCOUNT>_TOKEN, uppercased). Defaults to 'default' (GITHUB_DEFAULT_TOKEN).",
                },
                "owner": {"type": "string", "description": "Repository owner (user or org login)."},
                "repo": {"type": "string", "description": "Repository name (without owner)."},
                "org": {"type": "string", "description": "Organization login — for create_repo (org repo) and org-scoped secrets."},
                "name": {"type": "string", "description": "New repo name for create_repo, or secret name for create_secret/delete_secret."},
                "description": {"type": "string", "description": "Repo description for create_repo/update_repo."},
                "private": {"type": "boolean", "description": "Repo visibility for create_repo/update_repo."},
                "auto_init": {"type": "boolean", "description": "Initialize with a README for create_repo."},
                "gitignore_template": {"type": "string", "description": "gitignore template name for create_repo."},
                "license_template": {"type": "string", "description": "License template key for create_repo."},
                "default_branch": {"type": "string", "description": "Default branch for create_repo/update_repo."},
                "allow_squash_merge": {"type": "boolean", "description": "Merge setting for create_repo/update_repo."},
                "allow_merge_commit": {"type": "boolean", "description": "Merge setting for create_repo/update_repo."},
                "allow_rebase_merge": {"type": "boolean", "description": "Merge setting for create_repo/update_repo."},
                "delete_branch_on_merge": {"type": "boolean", "description": "Merge setting for create_repo/update_repo."},
                "topics": {"type": "array", "items": {"type": "string"}, "description": "Repo topics for create_repo/update_repo."},
                "homepage": {"type": "string", "description": "Repo homepage URL for create_repo/update_repo."},
                "has_issues": {"type": "boolean", "description": "Enable Issues for create_repo/update_repo."},
                "has_projects": {"type": "boolean", "description": "Enable Projects for create_repo/update_repo."},
                "has_wiki": {"type": "boolean", "description": "Enable Wiki for create_repo/update_repo."},
                "username": {"type": "string", "description": "Collaborator username for add_collaborator/remove_collaborator."},
                "permission": {"type": "string", "description": "Permission level ('pull'/'push'/'admin'/'maintain'/'triage') for add_collaborator."},
                "per_page": {"type": "integer", "description": "Page size for any list_* action (default 30)."},
                "page": {"type": "integer", "description": "Page number for any list_* action (default 1, ignored when all=true)."},
                "all": {"type": "boolean", "description": "For list_* and generic_call: auto-follow Link 'next' headers and return every page merged."},
                "sort": {"type": "string", "description": "Sort field for list_repos."},
                "direction": {"type": "string", "description": "Sort direction ('asc'/'desc') for list_repos."},
                "visibility": {"type": "string", "description": "Repo visibility filter for list_repos ('all'/'public'/'private'), or secret visibility for org create_secret ('all'/'private'/'selected')."},
                "affiliation": {"type": "string", "description": "Affiliation filter for list_repos ('owner,collaborator,organization_member')."},
                "type": {"type": "string", "description": "Repo type filter for list_repos ('all'/'owner'/'public'/'private'/'member')."},
                "branch": {"type": "string", "description": "Branch name for create_branch/protect_branch."},
                "from_ref": {"type": "string", "description": "Base branch/ref to create create_branch from (default 'main'); ignored if base_sha given."},
                "base_sha": {"type": "string", "description": "Explicit base commit sha for create_branch (overrides from_ref)."},
                "required_status_checks": {"type": "object", "description": "Branch protection field for protect_branch, e.g. {'strict': true, 'contexts': [...]}. Omit/null to disable."},
                "enforce_admins": {"type": "boolean", "description": "Branch protection field for protect_branch (default false)."},
                "required_pull_request_reviews": {"type": "object", "description": "Branch protection field for protect_branch, e.g. {'required_approving_review_count': 1}. Omit/null to disable."},
                "restrictions": {"type": "object", "description": "Branch protection field for protect_branch, e.g. {'users': [...], 'teams': [...]}. Omit/null to disable."},
                "state": {"type": "string", "description": "State filter for list_pull_requests/list_issues, or new state for update_pull_request/update_issue ('open'/'closed')."},
                "head": {"type": "string", "description": "Head branch for list_pull_requests filter or open_pull_request (e.g. 'my-branch' or 'owner:branch')."},
                "base": {"type": "string", "description": "Base branch for list_pull_requests filter, open_pull_request, or update_pull_request."},
                "title": {"type": "string", "description": "Title for open_pull_request/update_pull_request/create_issue/update_issue, or deploy key title for create_deploy_key."},
                "body": {"type": "string", "description": "Body text for open_pull_request/update_pull_request/create_issue/update_issue, or comment text for comment_issue."},
                "draft": {"type": "boolean", "description": "Draft flag for open_pull_request/update_pull_request."},
                "number": {"type": "integer", "description": "PR or issue number for update_pull_request/merge_pull_request/update_issue/comment_issue/list_comments."},
                "merge_method": {"type": "string", "description": "Merge method for merge_pull_request ('merge'/'squash'/'rebase')."},
                "commit_message": {"type": "string", "description": "Merge commit message for merge_pull_request."},
                "commit_title": {"type": "string", "description": "Merge commit title for merge_pull_request."},
                "labels": {"type": "array", "items": {"type": "string"}, "description": "Labels for list_issues filter, create_issue, or update_issue."},
                "assignees": {"type": "array", "items": {"type": "string"}, "description": "Assignee usernames for create_issue/update_issue."},
                "milestone": {"type": "integer", "description": "Milestone number for create_issue/update_issue."},
                "url": {"type": "string", "description": "Payload URL for create_webhook."},
                "content_type": {"type": "string", "description": "Webhook delivery content type for create_webhook ('json'/'form', default 'json')."},
                "secret": {"type": "string", "description": "Webhook signing secret for create_webhook."},
                "events": {"type": "array", "items": {"type": "string"}, "description": "Event names to subscribe to for create_webhook (default ['push'])."},
                "active": {"type": "boolean", "description": "Whether the webhook is active for create_webhook (default true)."},
                "hook_id": {"type": "integer", "description": "Webhook id for delete_webhook."},
                "value": {"type": "string", "description": "Plaintext secret value for create_secret (encrypted client-side before sending)."},
                "selected_repository_ids": {"type": "array", "items": {"type": "integer"}, "description": "Repo ids for create_secret when org visibility='selected'."},
                "key_name": {"type": "string", "description": "Filesystem-safe name for a generated deploy key's files under ~/.aanya/github_keys/<account>/<repo>/, for create_deploy_key."},
                "generate": {"type": "boolean", "description": "For create_deploy_key: force generating a fresh keypair even if public_key is given."},
                "public_key": {"type": "string", "description": "Existing OpenSSH public key string for create_deploy_key. Omit to auto-generate one."},
                "read_only": {"type": "boolean", "description": "Read-only flag for create_deploy_key (default true)."},
                "key_id": {"type": "integer", "description": "Deploy key id for delete_deploy_key."},
                "tag_name": {"type": "string", "description": "Tag name for create_release."},
                "target_commitish": {"type": "string", "description": "Commit/branch to tag for create_release (default: repo default branch)."},
                "prerelease": {"type": "boolean", "description": "Prerelease flag for create_release."},
                "generate_release_notes": {"type": "boolean", "description": "Auto-generate release notes for create_release."},
                "assets": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Assets to upload for create_release: [{name, content_type, path}, ...] (path is a local file path).",
                },
                "release_id": {"type": "integer", "description": "Release id for delete_release."},
                "delete_tag": {"type": "boolean", "description": "For delete_release: also delete the release's associated git tag."},
                "method": {"type": "string", "description": "HTTP method for generic_call (GET/POST/PUT/PATCH/DELETE)."},
                "path": {"type": "string", "description": "REST path for generic_call, e.g. '/repos/{owner}/{repo}/commits' (or an absolute URL)."},
                "params": {"type": "object", "description": "Query string parameters for generic_call."},
                "json": {"type": "object", "description": "JSON request body for generic_call."},
                "data": {"type": "string", "description": "Raw request body for generic_call (used instead of json)."},
                "headers": {"type": "object", "description": "Extra request headers for generic_call."},
            },
            "required": ["action"],
        },
        handler=_github_integration,
    )
)
