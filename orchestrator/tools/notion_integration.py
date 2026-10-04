"""Comprehensive multi-account Notion integration via the REST API (2022-06-28).

Supports two auth modes per named account:

Internal integration (static token):
    NOTION_<ACCOUNT>_TOKEN

OAuth public integration (browser login):
    NOTION_<ACCOUNT>_CLIENT_ID
    NOTION_<ACCOUNT>_CLIENT_SECRET
    NOTION_<ACCOUNT>_REDIRECT_URI   (optional — default http://localhost:8080/callback)

OAuth tokens are cached under ~/.aanya/notion_tokens/<account>.json.
Data actions prefer a cached OAuth token when present, otherwise fall back to
NOTION_<ACCOUNT>_TOKEN.
"""

from __future__ import annotations

import http.server
import json
import os
import re
import secrets
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .base import Tool
from .. import credentials
from .registry import register

_API_BASE = "https://api.notion.com/v1"
_AUTHORIZE_URL = "https://api.notion.com/v1/oauth/authorize"
_TOKEN_URL = "https://api.notion.com/v1/oauth/token"
_NOTION_VERSION = "2022-06-28"
_TIMEOUT = 30
_MAX_PAGES = 20
_MAX_BLOCK_DEPTH = 8
_DEFAULT_REDIRECT_URI = "http://localhost:8080/callback"
_AUTH_TIMEOUT_SECONDS = 300
_TOKEN_DIR = credentials.UserDataDir("notion_tokens")  # ~/.aanya/notion_tokens for the owner; per-user in production
_TOKEN_ENV_RE = re.compile(r"^NOTION_(.+)_TOKEN$", re.IGNORECASE)
_CLIENT_ID_ENV_RE = re.compile(r"^NOTION_(.+)_CLIENT_ID$", re.IGNORECASE)

# In-process mirror of the on-disk OAuth cache (account_name -> token entry).
_token_cache: dict[str, dict[str, Any]] = credentials.UserScopedCache()  # per-user in production
_DONE_STATUSES = frozenset(
    {
        "done",
        "complete",
        "completed",
        "closed",
        "archived",
        "cancelled",
        "canceled",
        "finished",
    }
)

_VALID_ACTIONS = (
    "list_accounts",
    "login",
    "logout",
    "search",
    "get_page",
    "get_page_blocks",
    "get_block",
    "update_block",
    "delete_block",
    "get_database",
    "query_database",
    "create_page",
    "update_page",
    "archive_page",
    "append_block_children",
    "update_database",
    "list_users",
    "get_user",
    "list_comments",
    "create_comment",
)


class _ApiError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class _ConfigError(Exception):
    pass


def _clear_token_cache() -> None:
    """Test helper — wipe in-memory OAuth tokens between cases."""
    _token_cache.clear()


def _env_prefix(account_name: str) -> str:
    return f"NOTION_{account_name.upper()}"


def _discover_token_accounts(environ: dict[str, str] | None = None) -> set[str]:
    env = environ if environ is not None else os.environ
    labels: set[str] = set()
    for key, value in env.items():
        if not value or not str(value).strip():
            continue
        m = _TOKEN_ENV_RE.match(key)
        if m:
            labels.add(m.group(1).strip().lower())
    return labels


def _discover_oauth_accounts(environ: dict[str, str] | None = None) -> set[str]:
    """Accounts with NOTION_<ACCOUNT>_CLIENT_ID and matching CLIENT_SECRET."""
    env = environ if environ is not None else os.environ
    labels: set[str] = set()
    for key, value in env.items():
        if not value or not str(value).strip():
            continue
        m = _CLIENT_ID_ENV_RE.match(key)
        if not m:
            continue
        name = m.group(1).strip().lower()
        secret = _env_lookup(env, f"NOTION_{name.upper()}_CLIENT_SECRET")
        if secret:
            labels.add(name)
    return labels


def _discover_accounts(environ: dict[str, str] | None = None) -> list[str]:
    env = environ if environ is not None else os.environ
    labels = _discover_token_accounts(env) | _discover_oauth_accounts(env)
    return sorted(labels)


def _account_auth_kind(label: str, environ: dict[str, str] | None = None) -> str:
    env = environ if environ is not None else os.environ
    has_token = bool(_env_lookup(env, f"NOTION_{label.upper()}_TOKEN"))
    has_oauth = label in _discover_oauth_accounts(env)
    if has_oauth and has_token:
        return "oauth+internal"
    if has_oauth:
        return "oauth"
    return "internal"


def _load_oauth_credentials(account_name: str, environ: dict[str, str] | None = None) -> dict[str, str]:
    env = environ if environ is not None else os.environ
    label = account_name.strip().lower()
    prefix = _env_prefix(label)
    client_id = _env_lookup(env, f"{prefix}_CLIENT_ID")
    client_secret = _env_lookup(env, f"{prefix}_CLIENT_SECRET")
    if not (client_id and client_secret):
        raise _ConfigError(
            f"OAuth credentials missing for account '{label}'. Set "
            f"{prefix}_CLIENT_ID and {prefix}_CLIENT_SECRET in .env."
        )
    redirect = _env_lookup(env, f"{prefix}_REDIRECT_URI") or _DEFAULT_REDIRECT_URI
    return {
        "account_name": label,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect,
        "prefix": prefix,
    }


def _token_path(account_name: str) -> Path:
    return _TOKEN_DIR / f"{account_name.lower()}.json"


def _load_cached_tokens(account_name: str) -> dict[str, Any] | None:
    label = account_name.lower()
    if label in _token_cache:
        return _token_cache[label]
    path = _token_path(label)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not data.get("access_token"):
        return None
    _token_cache[label] = data
    return data


def _persist_tokens(account_name: str, entry: dict[str, Any]) -> None:
    label = account_name.lower()
    _token_cache[label] = entry
    path = _token_path(label)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entry, indent=2), encoding="utf-8")
        os.chmod(path, 0o600)
    except OSError:
        pass


def _delete_cached_tokens(account_name: str) -> None:
    label = account_name.lower()
    _token_cache.pop(label, None)
    path = _token_path(label)
    try:
        if path.is_file():
            path.unlink()
    except OSError:
        pass


def _oauth_authenticated(account_name: str) -> bool:
    cached = _load_cached_tokens(account_name)
    return bool(cached and cached.get("access_token"))


def _env_lookup(env: dict[str, str], name: str) -> str | None:
    upper = name.upper()
    for k, v in env.items():
        if k.upper() == upper and (v or "").strip():
            return v.strip()
    return None


def _resolve_account(
    account_name: str = "", environ: dict[str, str] | None = None
) -> tuple[str, str, str]:
    """Return (label, access_token, auth_kind). auth_kind is oauth or internal."""
    env = environ if environ is not None else os.environ
    configured = _discover_accounts(env)
    label = (account_name or "").strip().lower()
    if not label:
        if "default" in configured:
            label = "default"
        elif len(configured) == 1:
            label = configured[0]
        elif not configured:
            raise _ConfigError(
                "no Notion account configured. Add NOTION_<ACCOUNT>_TOKEN for an "
                "internal integration, or NOTION_<ACCOUNT>_CLIENT_ID + "
                "NOTION_<ACCOUNT>_CLIENT_SECRET for OAuth, then call list_accounts."
            )
        else:
            raise _ConfigError(
                "multiple Notion accounts configured; pass account_name. "
                f"Configured: {', '.join(configured)}."
            )

    if label not in configured:
        hint = f" Configured accounts: {', '.join(configured)}." if configured else ""
        raise _ConfigError(f"Notion account '{label}' not found.{hint}")

    cached = _load_cached_tokens(label)
    if cached and cached.get("access_token"):
        return label, str(cached["access_token"]), "oauth"

    env_token = _env_lookup(env, f"NOTION_{label.upper()}_TOKEN")
    if env_token:
        return label, env_token, "internal"

    if label in _discover_oauth_accounts(env):
        raise _ConfigError(
            f"Notion OAuth account '{label}' is not authenticated. "
            f"Run action='login' with account_name='{label}' to sign in via browser."
        )

    raise _ConfigError(
        f"no Notion credentials for account '{label}'. Set NOTION_{label.upper()}_TOKEN "
        "or OAuth client credentials plus login."
    )


def _normalize_id(value: str) -> str:
    return (value or "").strip().replace(" ", "")


def _parse_json(value: Any, name: str) -> Any:
    if value is None or value == "":
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError as exc:
            raise _ConfigError(f"invalid JSON for {name}: {exc}") from exc
    raise _ConfigError(f"{name} must be a JSON object/array or JSON string")


def _rich_text(items: Any) -> str:
    if not isinstance(items, list):
        return ""
    parts: list[str] = []
    for item in items:
        if isinstance(item, dict):
            parts.append(str(item.get("plain_text") or item.get("text", {}).get("content") or ""))
    return "".join(parts)


def _title_from_object(obj: dict[str, Any]) -> str:
    if obj.get("object") == "database" or "title" in obj and isinstance(obj.get("title"), list):
        text = _rich_text(obj.get("title") or [])
        if text:
            return text
    icon = obj.get("icon") or {}
    props = obj.get("properties") or {}
    if isinstance(props, dict):
        for prop in props.values():
            if isinstance(prop, dict) and prop.get("type") == "title":
                text = _rich_text(prop.get("title") or [])
                if text:
                    return text
        for name, prop in props.items():
            if isinstance(prop, dict) and name.lower() in {"title", "name"}:
                text = _prop_value(prop)
                if text:
                    return text
    if icon.get("emoji"):
        return str(icon["emoji"])
    return "(untitled)"


def _prop_value(prop: Any) -> str:
    if not isinstance(prop, dict):
        return str(prop) if prop is not None else ""
    t = prop.get("type")
    if t == "title":
        return _rich_text(prop.get("title") or [])
    if t == "rich_text":
        return _rich_text(prop.get("rich_text") or [])
    if t == "number":
        return "" if prop.get("number") is None else str(prop.get("number"))
    if t == "select":
        sel = prop.get("select") or {}
        return str(sel.get("name") or "")
    if t == "status":
        st = prop.get("status") or {}
        return str(st.get("name") or "")
    if t == "multi_select":
        return ", ".join(
            str(x.get("name") or "") for x in (prop.get("multi_select") or []) if isinstance(x, dict)
        )
    if t == "date":
        d = prop.get("date") or {}
        if not d:
            return ""
        start = d.get("start") or ""
        end = d.get("end")
        return f"{start} → {end}" if end else str(start)
    if t == "checkbox":
        return "yes" if prop.get("checkbox") else "no"
    if t == "url":
        return str(prop.get("url") or "")
    if t == "email":
        return str(prop.get("email") or "")
    if t == "phone_number":
        return str(prop.get("phone_number") or "")
    if t == "people":
        names = []
        for p in prop.get("people") or []:
            if isinstance(p, dict):
                names.append((p.get("name") or p.get("id") or "").strip())
        return ", ".join(n for n in names if n)
    if t == "files":
        names = []
        for f in prop.get("files") or []:
            if isinstance(f, dict):
                names.append(str(f.get("name") or f.get("file", {}).get("url") or f.get("external", {}).get("url") or ""))
        return ", ".join(n for n in names if n)
    if t == "formula":
        return _prop_value(prop.get("formula") or {})
    if t == "relation":
        ids = [str(r.get("id")) for r in (prop.get("relation") or []) if isinstance(r, dict)]
        return ", ".join(ids)
    if t == "rollup":
        roll = prop.get("rollup") or {}
        rt = roll.get("type")
        if rt == "array":
            return "; ".join(_prop_value(x) for x in (roll.get("array") or []) if isinstance(x, dict))
        if rt == "number":
            return "" if roll.get("number") is None else str(roll.get("number"))
        if rt == "date":
            d = roll.get("date") or {}
            return str(d.get("start") or "")
        return str(roll.get(rt) or "")
    if t == "created_time" or t == "last_edited_time":
        return str(prop.get(t) or "")
    if t == "created_by" or t == "last_edited_by":
        u = prop.get(t) or {}
        return str(u.get("name") or u.get("id") or "")
    if t == "unique_id":
        uid = prop.get("unique_id") or {}
        prefix = uid.get("prefix") or ""
        number = uid.get("number")
        return f"{prefix}-{number}" if prefix else str(number or "")
    if t in prop and not isinstance(prop.get(t), (dict, list)):
        val = prop.get(t)
        return "" if val is None else str(val)
    return ""


def _page_is_open(page: dict[str, Any]) -> bool:
    if page.get("archived"):
        return False
    props = page.get("properties") or {}
    if not isinstance(props, dict):
        return True
    saw_status = False
    for name, prop in props.items():
        if not isinstance(prop, dict):
            continue
        t = prop.get("type")
        n = name.lower()
        if t == "status":
            saw_status = True
            val = (prop.get("status") or {}).get("name") or ""
            if str(val).strip().lower() in _DONE_STATUSES:
                return False
        elif t == "select" and n in {"status", "state", "stage"}:
            saw_status = True
            val = (prop.get("select") or {}).get("name") or ""
            if str(val).strip().lower() in _DONE_STATUSES:
                return False
        elif t == "checkbox" and n in {"done", "complete", "completed", "closed"}:
            saw_status = True
            if prop.get("checkbox"):
                return False
    return True


def _format_properties(props: Any) -> str:
    if not isinstance(props, dict) or not props:
        return "  (no properties)"
    lines = []
    for name, prop in props.items():
        val = _prop_value(prop) if isinstance(prop, dict) else str(prop)
        ptype = prop.get("type") if isinstance(prop, dict) else ""
        extra = f" [{ptype}]" if ptype else ""
        lines.append(f"  {name}{extra}: {val or '—'}")
    return "\n".join(lines)


def _format_schema(props: Any) -> str:
    if not isinstance(props, dict) or not props:
        return "  (no schema)"
    lines = []
    for name, spec in props.items():
        if not isinstance(spec, dict):
            lines.append(f"  {name}: {spec}")
            continue
        ptype = spec.get("type") or "unknown"
        extra = ""
        inner = spec.get(ptype) if isinstance(spec.get(ptype), dict) else {}
        if ptype in {"select", "multi_select", "status"} and inner:
            opts = inner.get("options") or inner.get("groups") or []
            names = [str(o.get("name")) for o in opts if isinstance(o, dict) and o.get("name")]
            if names:
                extra = f" options={', '.join(names)}"
        lines.append(f"  {name}: {ptype}{extra}")
    return "\n".join(lines)


def _block_plain(block: dict[str, Any]) -> str:
    btype = block.get("type") or "unknown"
    payload = block.get(btype) if isinstance(block.get(btype), dict) else {}
    text = _rich_text(payload.get("rich_text") or payload.get("text") or [])
    if btype == "child_page":
        text = payload.get("title") or text
    elif btype == "child_database":
        text = payload.get("title") or text
    elif btype == "to_do":
        checked = "x" if payload.get("checked") else " "
        text = f"[{checked}] {text}"
    elif btype == "code":
        lang = payload.get("language") or ""
        text = f"```{lang}\n{text}\n```"
    elif btype == "bookmark" or btype == "embed" or btype == "link_preview":
        text = payload.get("url") or text
    elif btype == "image" or btype == "file" or btype == "pdf" or btype == "video":
        file = payload.get("file") or payload.get("external") or {}
        text = file.get("url") or payload.get("caption") and _rich_text(payload.get("caption")) or text
    elif btype == "equation":
        text = payload.get("expression") or text
    elif btype == "unsupported":
        text = "(unsupported block)"
    prefix = {
        "heading_1": "# ",
        "heading_2": "## ",
        "heading_3": "### ",
        "bulleted_list_item": "- ",
        "numbered_list_item": "1. ",
        "quote": "> ",
        "callout": "! ",
        "divider": "---",
    }.get(btype, "")
    if btype == "divider":
        return "---"
    return f"{prefix}{text}".rstrip() or f"[{btype}]"


def _render_blocks(blocks: list[dict[str, Any]], indent: int = 0) -> str:
    lines: list[str] = []
    pad = "  " * indent
    for block in blocks:
        lines.append(f"{pad}{_block_plain(block)}")
        kids = block.get("_children") or []
        if kids:
            lines.append(_render_blocks(kids, indent + 1))
    return "\n".join(line for line in lines if line is not None)


def _http(
    token: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    query: dict[str, str] | None = None,
    *,
    auth_kind: str = "internal",
) -> Any:
    path = path if path.startswith("/") else f"/{path}"
    url = f"{_API_BASE}{path}"
    if query:
        url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
    data = None
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": _NOTION_VERSION,
        "User-Agent": "aanya-notion-integration",
    }
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        msg = _http_error_message(exc.code, detail, auth_kind=auth_kind)
        raise _ApiError(msg, status=exc.code) from exc
    except urllib.error.URLError as exc:
        raise _ApiError(f"Notion API request failed: {exc.reason}") from exc
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"raw": raw}


def _http_error_message(code: int, detail: str, *, auth_kind: str = "internal") -> str:
    parsed: dict[str, Any] = {}
    try:
        parsed = json.loads(detail) if detail else {}
    except json.JSONDecodeError:
        parsed = {}
    api_msg = parsed.get("message") or detail.strip() or "(no body)"
    if code == 401:
        if auth_kind == "oauth":
            return (
                "Notion API HTTP 401: not authenticated — OAuth token invalid or revoked. "
                "Run action='login' for this account to sign in again."
            )
        return (
            f"Notion API HTTP 401: token invalid or the integration lacks permission. {api_msg}"
        )
    if code == 403:
        return (
            f"Notion API HTTP 403: token invalid or the integration lacks permission. {api_msg}"
        )
    if code == 404:
        return (
            f"Notion API HTTP 404: not found. If this page or database exists, it must be "
            f"shared with the integration in Notion (Notion returns 404 for unshared pages). {api_msg}"
        )
    return f"Notion API HTTP {code}: {api_msg}"


def _paginate(
    token: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    query: dict[str, str] | None = None,
    page_size: int | None = None,
    *,
    auth_kind: str = "internal",
) -> list[Any]:
    results: list[Any] = []
    cursor: str | None = None
    for _ in range(_MAX_PAGES):
        payload = dict(body or {})
        q = dict(query or {})
        if method.upper() == "GET":
            if page_size:
                q["page_size"] = str(page_size)
            if cursor:
                q["start_cursor"] = cursor
            data = _http(token, "GET", path, query=q, auth_kind=auth_kind)
        else:
            if page_size:
                payload["page_size"] = page_size
            if cursor:
                payload["start_cursor"] = cursor
            data = _http(token, method, path, body=payload, auth_kind=auth_kind)
        chunk = data.get("results") if isinstance(data, dict) else None
        if isinstance(chunk, list):
            results.extend(chunk)
        else:
            return [data]
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
        if not cursor:
            break
    return results


def _fetch_children(
    token: str, block_id: str, depth: int = 0, *, auth_kind: str = "internal"
) -> list[dict[str, Any]]:
    bid = _normalize_id(block_id)
    kids = _paginate(token, "GET", f"/blocks/{bid}/children", page_size=100, auth_kind=auth_kind)
    if depth >= _MAX_BLOCK_DEPTH:
        return kids
    out: list[dict[str, Any]] = []
    for child in kids:
        if not isinstance(child, dict):
            continue
        node = dict(child)
        if child.get("has_children"):
            cid = child.get("id")
            if cid:
                node["_children"] = _fetch_children(
                    token, str(cid), depth + 1, auth_kind=auth_kind
                )
        out.append(node)
    return out


def _parse_redirect_uri(redirect_uri: str) -> tuple[str, int, str]:
    parsed = urlparse(redirect_uri)
    host = parsed.hostname or "localhost"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    return host, port, path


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


def _build_authorize_url(creds: dict[str, str], *, state: str) -> str:
    params = {
        "client_id": creds["client_id"],
        "redirect_uri": creds["redirect_uri"],
        "response_type": "code",
        "owner": "user",
        "state": state,
    }
    return _AUTHORIZE_URL + "?" + urllib.parse.urlencode(params)


def _exchange_code(creds: dict[str, str], *, code: str) -> dict[str, Any]:
    form = {
        "grant_type": "authorization_code",
        "client_id": creds["client_id"],
        "client_secret": creds["client_secret"],
        "code": code,
        "redirect_uri": creds["redirect_uri"],
    }
    data = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(
        _TOKEN_URL,
        data=data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Notion-Version": _NOTION_VERSION,
            "User-Agent": "aanya-notion-integration",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"OAuth token exchange failed (HTTP {exc.code}): {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"OAuth token exchange failed: {exc.reason}") from exc
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"OAuth token exchange returned invalid JSON: {raw[:200]}") from exc
    if not isinstance(payload, dict) or not payload.get("access_token"):
        raise RuntimeError(f"OAuth token response missing access_token: {payload}")
    return payload


def _run_auth_code_flow(creds: dict[str, str]) -> dict[str, Any]:
    """Open the browser, capture the auth code, exchange it for tokens."""
    host, port, path = _parse_redirect_uri(creds["redirect_uri"])
    bind_host = "127.0.0.1" if host in ("localhost", "127.0.0.1") else host

    state = secrets.token_urlsafe(24)
    authorize_url = _build_authorize_url(creds, state=state)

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
        webbrowser.open(authorize_url)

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

        return _exchange_code(creds, code=code)
    finally:
        done.set()
        thread.join(timeout=3)
        try:
            server.server_close()
        except Exception:  # noqa: BLE001
            pass


def _store_oauth_token(account_name: str, payload: dict[str, Any]) -> None:
    entry: dict[str, Any] = {
        "access_token": payload["access_token"],
        "token_type": payload.get("token_type") or "bearer",
    }
    for key in ("workspace_id", "workspace_name", "workspace_icon", "bot_id", "owner"):
        if key in payload:
            entry[key] = payload[key]
    _persist_tokens(account_name, entry)


def _login(account_name: str) -> str:
    creds = _load_oauth_credentials(account_name)
    payload = _run_auth_code_flow(creds)
    _store_oauth_token(account_name, payload)
    workspace = payload.get("workspace_name") or payload.get("workspace_id") or ""
    who = f" workspace={workspace}" if workspace else ""
    return (
        f"Signed in to Notion OAuth account '{account_name}'.{who} "
        "Access token cached for reuse under ~/.aanya/notion_tokens/."
    )


def _logout(account_name: str) -> str:
    label = account_name.strip().lower()
    if not label:
        raise _ConfigError("account_name is required for logout")
    had = _oauth_authenticated(label)
    _delete_cached_tokens(label)
    if had:
        return f"Cleared cached OAuth token for Notion account '{label}'."
    return f"No cached OAuth token for Notion account '{label}' (already logged out)."


def _list_accounts_action() -> str:
    labels = _discover_accounts()
    if not labels:
        return (
            "Notion accounts: 0 configured.\n"
            "Internal integration: add NOTION_<ACCOUNT>_TOKEN to .env.\n"
            "OAuth public integration: add NOTION_<ACCOUNT>_CLIENT_ID and "
            "NOTION_<ACCOUNT>_CLIENT_SECRET (optional NOTION_<ACCOUNT>_REDIRECT_URI), "
            "then run action='login'."
        )
    lines = [f"Notion accounts: {len(labels)} configured."]
    for label in labels:
        kind = _account_auth_kind(label)
        prefix = _env_prefix(label)
        if kind in {"oauth", "oauth+internal"}:
            authenticated = _oauth_authenticated(label)
            auth_status = "authenticated" if authenticated else "not authenticated"
            redirect = _env_lookup(os.environ, f"{prefix}_REDIRECT_URI") or _DEFAULT_REDIRECT_URI
            line = (
                f"- {label}  type=oauth  env={prefix}_CLIENT_ID  "
                f"redirect={redirect}  auth={auth_status}"
            )
            if kind == "oauth+internal":
                line += f"  fallback={prefix}_TOKEN"
            if authenticated:
                cached = _load_cached_tokens(label) or {}
                workspace = cached.get("workspace_name") or cached.get("workspace_id") or ""
                if workspace:
                    line += f"  workspace={workspace}"
                try:
                    me = _http(
                        str(cached["access_token"]),
                        "GET",
                        "/users/me",
                        auth_kind="oauth",
                    )
                    name = me.get("name") or ""
                    if name:
                        line += f"  me={name}"
                except _ApiError as exc:
                    line += f"  api_check=error  {exc}"
            lines.append(line)
            continue

        env_name = f"{prefix}_TOKEN"
        token = _env_lookup(os.environ, env_name) or ""
        try:
            me = _http(token, "GET", "/users/me", auth_kind="internal")
            name = (me.get("name") or me.get("bot", {}).get("owner", {}).get("user", {}).get("name") or "")
            bot = me.get("type") or "bot"
            who = name or me.get("id") or "ok"
            lines.append(f"- {label}  type=internal  env={env_name}  bot={bot}  me={who}  status=ok")
        except _ApiError as exc:
            lines.append(f"- {label}  type=internal  env={env_name}  status=error  {exc}")
    return "\n".join(lines)


def _search(
    token: str,
    query: str,
    object_type: str,
    page_size: int | None,
    *,
    auth_kind: str = "internal",
) -> str:
    body: dict[str, Any] = {"query": query or ""}
    ot = (object_type or "").strip().lower()
    if ot in {"page", "database"}:
        body["filter"] = {"value": ot, "property": "object"}
    elif ot and ot not in {"", "all"}:
        return "error: object_type must be page, database, or all"
    results = _paginate(
        token, "POST", "/search", body=body, page_size=page_size or 100, auth_kind=auth_kind
    )
    if not results:
        return "No pages or databases found. Share them with the integration in Notion, then retry."
    pages = [r for r in results if isinstance(r, dict) and r.get("object") == "page"]
    dbs = [r for r in results if isinstance(r, dict) and r.get("object") == "database"]
    lines = [f"Workspace search: {len(results)} result(s) ({len(pages)} pages, {len(dbs)} databases)."]
    for obj in results:
        if not isinstance(obj, dict):
            continue
        kind = obj.get("object") or "?"
        oid = obj.get("id") or ""
        title = _title_from_object(obj)
        url = obj.get("url") or ""
        archived = " [archived]" if obj.get("archived") else ""
        lines.append(f"- [{kind}] {title}{archived}  id={oid}  {url}".rstrip())
    return "\n".join(lines)


def _format_page(page: dict[str, Any]) -> str:
    title = _title_from_object(page)
    pid = page.get("id") or ""
    url = page.get("url") or ""
    parent = page.get("parent") or {}
    archived = page.get("archived")
    lines = [
        f"Page: {title}",
        f"id: {pid}",
        f"url: {url}",
        f"archived: {archived}",
        f"parent: {json.dumps(parent, default=str)}",
        "properties:",
        _format_properties(page.get("properties")),
    ]
    return "\n".join(lines)


def _format_database(db: dict[str, Any]) -> str:
    title = _title_from_object(db)
    lines = [
        f"Database: {title}",
        f"id: {db.get('id') or ''}",
        f"url: {db.get('url') or ''}",
        f"archived: {db.get('archived')}",
        "schema:",
        _format_schema(db.get("properties")),
    ]
    desc = _rich_text(db.get("description") or [])
    if desc:
        lines.insert(4, f"description: {desc}")
    return "\n".join(lines)


def _format_page_row(page: dict[str, Any]) -> str:
    title = _title_from_object(page)
    pid = page.get("id") or ""
    props = page.get("properties") or {}
    extras = []
    if isinstance(props, dict):
        for name, prop in props.items():
            if not isinstance(prop, dict) or prop.get("type") == "title":
                continue
            val = _prop_value(prop)
            if val:
                extras.append(f"{name}={val}")
    extra = f"  ({'; '.join(extras)})" if extras else ""
    archived = " [archived]" if page.get("archived") else ""
    return f"- {title}{archived}  id={pid}{extra}"


def _resolve_database_id(
    token: str,
    database_id: str,
    database_name: str,
    *,
    auth_kind: str = "internal",
) -> str:
    did = _normalize_id(database_id)
    if did:
        return did
    name = (database_name or "").strip()
    if not name:
        raise _ConfigError("database_id or database_name is required")
    results = _paginate(
        token,
        "POST",
        "/search",
        body={"query": name, "filter": {"value": "database", "property": "object"}},
        page_size=100,
        auth_kind=auth_kind,
    )
    needle = name.lower()
    exact: list[dict[str, Any]] = []
    partial: list[dict[str, Any]] = []
    for obj in results:
        if not isinstance(obj, dict):
            continue
        title = _title_from_object(obj).lower()
        if title == needle:
            exact.append(obj)
        elif needle in title:
            partial.append(obj)
    match = (exact or partial)
    if not match:
        raise _ConfigError(
            f"database not found: {database_name}. Search the workspace or share it with the integration."
        )
    return str(match[0].get("id") or "")


def _query_database(
    token: str,
    database_id: str,
    database_name: str,
    filter_value: Any,
    sorts: Any,
    page_size: int | None,
    open_only: bool,
    *,
    auth_kind: str = "internal",
) -> str:
    did = _resolve_database_id(token, database_id, database_name, auth_kind=auth_kind)
    body: dict[str, Any] = {}
    parsed_filter = _parse_json(filter_value, "filter")
    parsed_sorts = _parse_json(sorts, "sorts")
    if parsed_filter:
        body["filter"] = parsed_filter
    if parsed_sorts:
        body["sorts"] = parsed_sorts
    rows = _paginate(
        token,
        "POST",
        f"/databases/{did}/query",
        body=body,
        page_size=page_size or 100,
        auth_kind=auth_kind,
    )
    if open_only:
        rows = [r for r in rows if isinstance(r, dict) and _page_is_open(r)]
    label = database_name or did
    if not rows:
        hint = " (open_only filtered everything out)" if open_only else ""
        return f"Database {label} ({did}): 0 rows{hint}."
    kind = "open tasks" if open_only else "rows"
    lines = [f"Database {label} ({did}): {len(rows)} {kind}."]
    for row in rows:
        if isinstance(row, dict):
            lines.append(_format_page_row(row))
    return "\n".join(lines)


def _default_title_properties(title: str) -> dict[str, Any]:
    return {"title": {"title": [{"type": "text", "text": {"content": title}}]}}


def _format_users(users: list[Any]) -> str:
    if not users:
        return "Users: 0."
    lines = [f"Users: {len(users)}."]
    for u in users:
        if not isinstance(u, dict):
            continue
        lines.append(
            f"- {u.get('name') or '(no name)'}  type={u.get('type')}  id={u.get('id')}  "
            f"email={(u.get('person') or {}).get('email') or ''}".rstrip()
        )
    return "\n".join(lines)


def _format_comments(comments: list[Any]) -> str:
    if not comments:
        return "Comments: 0."
    lines = [f"Comments: {len(comments)}."]
    for c in comments:
        if not isinstance(c, dict):
            continue
        text = _rich_text(c.get("rich_text") or [])
        who = (c.get("created_by") or {}).get("id") or ""
        lines.append(f"- {text}  id={c.get('id')}  by={who}  at={c.get('created_time') or ''}")
    return "\n".join(lines)


def _notion_integration(
    action: str,
    account_name: str = "",
    query: str = "",
    object_type: str = "",
    page_id: str = "",
    database_id: str = "",
    database_name: str = "",
    block_id: str = "",
    user_id: str = "",
    filter: str = "",
    sorts: str = "",
    page_size: int | None = None,
    properties: str = "",
    children: str = "",
    title: str = "",
    parent_page_id: str = "",
    parent_database_id: str = "",
    archived: bool | None = None,
    open_only: bool = False,
    comment: str = "",
    discussion_id: str = "",
) -> str:
    try:
        act = (action or "").strip()
        if act not in _VALID_ACTIONS:
            return "error: invalid action. Must be one of: " + ", ".join(_VALID_ACTIONS)

        if act == "list_accounts":
            return _list_accounts_action()

        if act == "login":
            label = (account_name or "").strip().lower()
            if not label:
                oauth_accounts = _discover_oauth_accounts()
                if len(oauth_accounts) == 1:
                    label = next(iter(oauth_accounts))
                elif not oauth_accounts:
                    return (
                        "error: no OAuth Notion accounts configured. Set "
                        "NOTION_<ACCOUNT>_CLIENT_ID and NOTION_<ACCOUNT>_CLIENT_SECRET."
                    )
                else:
                    return (
                        "error: account_name is required for login. "
                        f"OAuth accounts: {', '.join(oauth_accounts)}."
                    )
            if label not in _discover_oauth_accounts():
                return f"error: OAuth credentials not configured for account '{label}'."
            return _login(label)

        if act == "logout":
            label = (account_name or "").strip().lower()
            if not label:
                return "error: account_name is required for logout"
            return _logout(label)

        _label, token, auth_kind = _resolve_account(account_name)

        if act == "search":
            return _search(token, query, object_type, page_size, auth_kind=auth_kind)

        if act == "get_page":
            pid = _normalize_id(page_id)
            if not pid:
                return "error: page_id is required for get_page"
            return _format_page(_http(token, "GET", f"/pages/{pid}", auth_kind=auth_kind))

        if act == "get_page_blocks":
            bid = _normalize_id(block_id or page_id)
            if not bid:
                return "error: page_id or block_id is required for get_page_blocks"
            tree = _fetch_children(token, bid, auth_kind=auth_kind)
            if not tree:
                return f"Blocks for {bid}: (empty)"
            return f"Blocks for {bid}:\n{_render_blocks(tree)}"

        if act == "get_block":
            bid = _normalize_id(block_id)
            if not bid:
                return "error: block_id is required for get_block"
            block = _http(token, "GET", f"/blocks/{bid}", auth_kind=auth_kind)
            return f"Block {bid} ({block.get('type')}):\n{_block_plain(block)}"

        if act == "update_block":
            bid = _normalize_id(block_id)
            if not bid:
                return "error: block_id is required for update_block"
            payload = _parse_json(properties, "properties") or {}
            if not payload:
                return "error: properties JSON (block payload) is required for update_block"
            block = _http(token, "PATCH", f"/blocks/{bid}", body=payload, auth_kind=auth_kind)
            return f"Updated block {block.get('id')} ({block.get('type')}):\n{_block_plain(block)}"

        if act == "delete_block":
            bid = _normalize_id(block_id)
            if not bid:
                return "error: block_id is required for delete_block"
            block = _http(token, "DELETE", f"/blocks/{bid}", auth_kind=auth_kind)
            return f"Deleted (archived) block {block.get('id')} type={block.get('type')} archived={block.get('archived')}"

        if act == "get_database":
            did = _resolve_database_id(token, database_id, database_name, auth_kind=auth_kind)
            return _format_database(_http(token, "GET", f"/databases/{did}", auth_kind=auth_kind))

        if act == "query_database":
            return _query_database(
                token,
                database_id,
                database_name,
                filter,
                sorts,
                page_size,
                bool(open_only),
                auth_kind=auth_kind,
            )

        if act == "create_page":
            parent_db = _normalize_id(parent_database_id or database_id)
            parent_pg = _normalize_id(parent_page_id or page_id)
            if parent_db:
                parent = {"database_id": parent_db}
            elif parent_pg:
                parent = {"page_id": parent_pg}
            else:
                return "error: parent_database_id or parent_page_id is required for create_page"
            props = _parse_json(properties, "properties")
            if not props:
                if not title:
                    return "error: properties or title is required for create_page"
                props = _default_title_properties(title)
            elif title and isinstance(props, dict) and "title" not in props:
                props = {**props, **_default_title_properties(title)}
            body: dict[str, Any] = {"parent": parent, "properties": props}
            kids = _parse_json(children, "children")
            if kids:
                body["children"] = kids
            page = _http(token, "POST", "/pages", body=body, auth_kind=auth_kind)
            return "Created " + _format_page(page)

        if act == "update_page":
            pid = _normalize_id(page_id)
            if not pid:
                return "error: page_id is required for update_page"
            body = {}
            props = _parse_json(properties, "properties")
            if props:
                body["properties"] = props
            if archived is not None:
                body["archived"] = bool(archived)
            if title:
                body.setdefault("properties", {})
                if isinstance(body["properties"], dict):
                    body["properties"] = {**body["properties"], **_default_title_properties(title)}
            if not body:
                return "error: provide properties, title, and/or archived for update_page"
            page = _http(token, "PATCH", f"/pages/{pid}", body=body, auth_kind=auth_kind)
            return "Updated " + _format_page(page)

        if act == "archive_page":
            pid = _normalize_id(page_id)
            if not pid:
                return "error: page_id is required for archive_page"
            page = _http(token, "PATCH", f"/pages/{pid}", body={"archived": True}, auth_kind=auth_kind)
            return f"Archived page {page.get('id')} title={_title_from_object(page)} archived={page.get('archived')}"

        if act == "append_block_children":
            bid = _normalize_id(block_id or page_id)
            if not bid:
                return "error: block_id or page_id is required for append_block_children"
            kids = _parse_json(children, "children")
            if not kids:
                return "error: children JSON array is required for append_block_children"
            data = _http(
                token, "POST", f"/blocks/{bid}/children", body={"children": kids}, auth_kind=auth_kind
            )
            results = data.get("results") if isinstance(data, dict) else None
            n = len(results) if isinstance(results, list) else 0
            return f"Appended {n} block(s) to {bid}."

        if act == "update_database":
            did = _resolve_database_id(token, database_id, database_name, auth_kind=auth_kind)
            body = {}
            if title:
                body["title"] = [{"type": "text", "text": {"content": title}}]
            props = _parse_json(properties, "properties")
            if props:
                body["properties"] = props
            if not body:
                return "error: title or properties is required for update_database"
            db = _http(token, "PATCH", f"/databases/{did}", body=body, auth_kind=auth_kind)
            return "Updated " + _format_database(db)

        if act == "list_users":
            users = _paginate(token, "GET", "/users", page_size=page_size or 100, auth_kind=auth_kind)
            return _format_users(users)

        if act == "get_user":
            uid = _normalize_id(user_id) or "me"
            path = "/users/me" if uid == "me" else f"/users/{uid}"
            u = _http(token, "GET", path, auth_kind=auth_kind)
            return _format_users([u])

        if act == "list_comments":
            bid = _normalize_id(block_id or page_id)
            if not bid:
                return "error: page_id or block_id is required for list_comments"
            comments = _paginate(
                token,
                "GET",
                "/comments",
                query={"block_id": bid},
                page_size=page_size or 100,
                auth_kind=auth_kind,
            )
            return _format_comments(comments)

        if act == "create_comment":
            text = (comment or "").strip()
            if not text:
                return "error: comment text is required for create_comment"
            body = {"rich_text": [{"type": "text", "text": {"content": text}}]}
            disc = (discussion_id or "").strip()
            pid = _normalize_id(page_id)
            if disc:
                body["discussion_id"] = disc
            elif pid:
                body["parent"] = {"page_id": pid}
            else:
                return "error: page_id or discussion_id is required for create_comment"
            c = _http(token, "POST", "/comments", body=body, auth_kind=auth_kind)
            return "Created " + _format_comments([c])

        return f"error: unhandled action {act}"
    except (_ApiError, _ConfigError) as exc:
        return f"error: {exc}"
    except Exception as exc:  # noqa: BLE001 — tool contract: never raise
        return f"error: {exc}"


register(
    Tool(
        name="notion_integration",
        description=(
            "Comprehensive Notion integration for reading and managing Notion workspaces "
            "across multiple named accounts. Auth: internal integrations use "
            "NOTION_<ACCOUNT>_TOKEN; OAuth public integrations use NOTION_<ACCOUNT>_CLIENT_ID "
            "and NOTION_<ACCOUNT>_CLIENT_SECRET (action login/logout). Supports searching, "
            "reading pages and databases (full block trees, database schemas, querying databases "
            "with filters/sorts), creating/updating/archiving pages, appending blocks, and "
            "listing users and comments. Use for anything about the user's Notion pages, "
            "databases, boards, or projects."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(_VALID_ACTIONS),
                    "description": (
                        "Operation to run. list_accounts shows internal-token and OAuth accounts "
                        "(never errors when none). login/logout manage OAuth browser sign-in. "
                        "search lists pages/databases the integration can see (empty query = "
                        "everything shared). query_database reads a board/database; set "
                        "open_only=true for incomplete tasks. Resolve a board by database_name "
                        "if you don't have the id."
                    ),
                },
                "account_name": {
                    "type": "string",
                    "description": (
                        "Named account (e.g. orderly). Matches NOTION_<ACCOUNT>_TOKEN for "
                        "internal integrations or NOTION_<ACCOUNT>_CLIENT_ID for OAuth. "
                        "Optional if only one account is configured."
                    ),
                },
                "query": {
                    "type": "string",
                    "description": "Search query (empty = all shared pages/databases).",
                },
                "object_type": {
                    "type": "string",
                    "description": "search filter: page, database, or all (default).",
                },
                "page_id": {
                    "type": "string",
                    "description": "Page id (with or without dashes).",
                },
                "database_id": {
                    "type": "string",
                    "description": "Database id (with or without dashes).",
                },
                "database_name": {
                    "type": "string",
                    "description": "Resolve a database/board by title via search (e.g. Orderly work board).",
                },
                "block_id": {
                    "type": "string",
                    "description": "Block id for block/comment operations (page id works for children).",
                },
                "user_id": {
                    "type": "string",
                    "description": "User id, or 'me' for the bot user.",
                },
                "filter": {
                    "type": "string",
                    "description": "JSON object for database query filter (Notion filter schema).",
                },
                "sorts": {
                    "type": "string",
                    "description": "JSON array of Notion sort objects.",
                },
                "page_size": {
                    "type": "integer",
                    "description": "Page size for paginated endpoints (default 100).",
                },
                "properties": {
                    "type": "string",
                    "description": "JSON object of Notion properties (create/update page or database) or block payload (update_block).",
                },
                "children": {
                    "type": "string",
                    "description": "JSON array of Notion block objects (create_page / append_block_children).",
                },
                "title": {
                    "type": "string",
                    "description": "Page or database title shortcut.",
                },
                "parent_page_id": {
                    "type": "string",
                    "description": "Parent page id for create_page.",
                },
                "parent_database_id": {
                    "type": "string",
                    "description": "Parent database id for create_page.",
                },
                "archived": {
                    "type": "boolean",
                    "description": "Set archived true/false on update_page.",
                },
                "open_only": {
                    "type": "boolean",
                    "description": "query_database: keep rows that are not Done/Complete/Closed.",
                },
                "comment": {
                    "type": "string",
                    "description": "Comment body for create_comment.",
                },
                "discussion_id": {
                    "type": "string",
                    "description": "Existing discussion id for create_comment (alternative to page_id).",
                },
            },
            "required": ["action"],
        },
        handler=_notion_integration,
    )
)
