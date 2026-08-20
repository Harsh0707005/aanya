"""Comprehensive multi-account Notion integration via the REST API (2022-06-28)."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .base import Tool
from .registry import register

_API_BASE = "https://api.notion.com/v1"
_NOTION_VERSION = "2022-06-28"
_TIMEOUT = 30
_MAX_PAGES = 20
_MAX_BLOCK_DEPTH = 8
_TOKEN_ENV_RE = re.compile(r"^NOTION_(.+)_TOKEN$", re.IGNORECASE)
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


def _resolve_account(account_name: str = "", environ: dict[str, str] | None = None) -> tuple[str, str]:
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
                "no Notion token configured. Add NOTION_<ACCOUNT>_TOKEN "
                "(e.g. NOTION_ORDERLY_TOKEN) to .env, then call list_accounts."
            )
        else:
            raise _ConfigError(
                "multiple Notion accounts configured; pass account_name. "
                f"Configured: {', '.join(configured)}."
            )

    token = _env_lookup(env, f"NOTION_{label.upper()}_TOKEN")
    if not token:
        hint = f" Configured accounts: {', '.join(configured)}." if configured else ""
        raise _ConfigError(
            f"no Notion token for account '{label}'. Set NOTION_{label.upper()}_TOKEN.{hint}"
        )
    return label, token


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
        msg = _http_error_message(exc.code, detail)
        raise _ApiError(msg, status=exc.code) from exc
    except urllib.error.URLError as exc:
        raise _ApiError(f"Notion API request failed: {exc.reason}") from exc
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"raw": raw}


def _http_error_message(code: int, detail: str) -> str:
    parsed: dict[str, Any] = {}
    try:
        parsed = json.loads(detail) if detail else {}
    except json.JSONDecodeError:
        parsed = {}
    api_msg = parsed.get("message") or detail.strip() or "(no body)"
    if code in (401, 403):
        return (
            f"Notion API HTTP {code}: token invalid or the integration lacks permission. {api_msg}"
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
            data = _http(token, "GET", path, query=q)
        else:
            if page_size:
                payload["page_size"] = page_size
            if cursor:
                payload["start_cursor"] = cursor
            data = _http(token, method, path, body=payload)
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


def _fetch_children(token: str, block_id: str, depth: int = 0) -> list[dict[str, Any]]:
    bid = _normalize_id(block_id)
    kids = _paginate(token, "GET", f"/blocks/{bid}/children", page_size=100)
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
                node["_children"] = _fetch_children(token, str(cid), depth + 1)
        out.append(node)
    return out


def _list_accounts_action() -> str:
    labels = _discover_accounts()
    if not labels:
        return (
            "Notion accounts: 0 configured.\n"
            "Add NOTION_<ACCOUNT>_TOKEN to .env (e.g. NOTION_ORDERLY_TOKEN) "
            "and share pages/databases with the integration."
        )
    lines = [f"Notion accounts: {len(labels)} configured."]
    for label in labels:
        token = _env_lookup(os.environ, f"NOTION_{label.upper()}_TOKEN") or ""
        env_name = f"NOTION_{label.upper()}_TOKEN"
        try:
            me = _http(token, "GET", "/users/me")
            name = (me.get("name") or me.get("bot", {}).get("owner", {}).get("user", {}).get("name") or "")
            bot = me.get("type") or "bot"
            who = name or me.get("id") or "ok"
            lines.append(f"- {label}  env={env_name}  type={bot}  me={who}  status=ok")
        except _ApiError as exc:
            lines.append(f"- {label}  env={env_name}  status=error  {exc}")
    return "\n".join(lines)


def _search(token: str, query: str, object_type: str, page_size: int | None) -> str:
    body: dict[str, Any] = {"query": query or ""}
    ot = (object_type or "").strip().lower()
    if ot in {"page", "database"}:
        body["filter"] = {"value": ot, "property": "object"}
    elif ot and ot not in {"", "all"}:
        return "error: object_type must be page, database, or all"
    results = _paginate(token, "POST", "/search", body=body, page_size=page_size or 100)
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


def _resolve_database_id(token: str, database_id: str, database_name: str) -> str:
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
) -> str:
    did = _resolve_database_id(token, database_id, database_name)
    body: dict[str, Any] = {}
    parsed_filter = _parse_json(filter_value, "filter")
    parsed_sorts = _parse_json(sorts, "sorts")
    if parsed_filter:
        body["filter"] = parsed_filter
    if parsed_sorts:
        body["sorts"] = parsed_sorts
    rows = _paginate(token, "POST", f"/databases/{did}/query", body=body, page_size=page_size or 100)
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

        _label, token = _resolve_account(account_name)

        if act == "search":
            return _search(token, query, object_type, page_size)

        if act == "get_page":
            pid = _normalize_id(page_id)
            if not pid:
                return "error: page_id is required for get_page"
            return _format_page(_http(token, "GET", f"/pages/{pid}"))

        if act == "get_page_blocks":
            bid = _normalize_id(block_id or page_id)
            if not bid:
                return "error: page_id or block_id is required for get_page_blocks"
            tree = _fetch_children(token, bid)
            if not tree:
                return f"Blocks for {bid}: (empty)"
            return f"Blocks for {bid}:\n{_render_blocks(tree)}"

        if act == "get_block":
            bid = _normalize_id(block_id)
            if not bid:
                return "error: block_id is required for get_block"
            block = _http(token, "GET", f"/blocks/{bid}")
            return f"Block {bid} ({block.get('type')}):\n{_block_plain(block)}"

        if act == "update_block":
            bid = _normalize_id(block_id)
            if not bid:
                return "error: block_id is required for update_block"
            payload = _parse_json(properties, "properties") or {}
            if not payload:
                return "error: properties JSON (block payload) is required for update_block"
            block = _http(token, "PATCH", f"/blocks/{bid}", body=payload)
            return f"Updated block {block.get('id')} ({block.get('type')}):\n{_block_plain(block)}"

        if act == "delete_block":
            bid = _normalize_id(block_id)
            if not bid:
                return "error: block_id is required for delete_block"
            block = _http(token, "DELETE", f"/blocks/{bid}")
            return f"Deleted (archived) block {block.get('id')} type={block.get('type')} archived={block.get('archived')}"

        if act == "get_database":
            did = _resolve_database_id(token, database_id, database_name)
            return _format_database(_http(token, "GET", f"/databases/{did}"))

        if act == "query_database":
            return _query_database(
                token, database_id, database_name, filter, sorts, page_size, bool(open_only)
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
            page = _http(token, "POST", "/pages", body=body)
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
            page = _http(token, "PATCH", f"/pages/{pid}", body=body)
            return "Updated " + _format_page(page)

        if act == "archive_page":
            pid = _normalize_id(page_id)
            if not pid:
                return "error: page_id is required for archive_page"
            page = _http(token, "PATCH", f"/pages/{pid}", body={"archived": True})
            return f"Archived page {page.get('id')} title={_title_from_object(page)} archived={page.get('archived')}"

        if act == "append_block_children":
            bid = _normalize_id(block_id or page_id)
            if not bid:
                return "error: block_id or page_id is required for append_block_children"
            kids = _parse_json(children, "children")
            if not kids:
                return "error: children JSON array is required for append_block_children"
            data = _http(token, "POST", f"/blocks/{bid}/children", body={"children": kids})
            results = data.get("results") if isinstance(data, dict) else None
            n = len(results) if isinstance(results, list) else 0
            return f"Appended {n} block(s) to {bid}."

        if act == "update_database":
            did = _resolve_database_id(token, database_id, database_name)
            body = {}
            if title:
                body["title"] = [{"type": "text", "text": {"content": title}}]
            props = _parse_json(properties, "properties")
            if props:
                body["properties"] = props
            if not body:
                return "error: title or properties is required for update_database"
            db = _http(token, "PATCH", f"/databases/{did}", body=body)
            return "Updated " + _format_database(db)

        if act == "list_users":
            users = _paginate(token, "GET", "/users", page_size=page_size or 100)
            return _format_users(users)

        if act == "get_user":
            uid = _normalize_id(user_id) or "me"
            path = "/users/me" if uid == "me" else f"/users/{uid}"
            u = _http(token, "GET", path)
            return _format_users([u])

        if act == "list_comments":
            bid = _normalize_id(block_id or page_id)
            if not bid:
                return "error: page_id or block_id is required for list_comments"
            comments = _paginate(
                token, "GET", "/comments", query={"block_id": bid}, page_size=page_size or 100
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
            c = _http(token, "POST", "/comments", body=body)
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
            "across multiple named accounts. Supports listing configured accounts (each from a "
            "NOTION_<ACCOUNT>_TOKEN env var, e.g. NOTION_ORDERLY_TOKEN), searching the workspace, "
            "reading pages and databases (full block trees, database schemas, querying databases "
            "with filters/sorts), creating/updating/archiving pages, appending blocks, and listing "
            "users and comments. Use for anything about the user's Notion pages, databases, boards, "
            "or projects."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(_VALID_ACTIONS),
                    "description": (
                        "Operation to run. list_accounts shows configured NOTION_<ACCOUNT>_TOKEN "
                        "accounts (never errors when none). search lists pages/databases the "
                        "integration can see (empty query = everything shared). query_database "
                        "reads a board/database; set open_only=true for incomplete tasks. "
                        "Resolve a board by database_name if you don't have the id."
                    ),
                },
                "account_name": {
                    "type": "string",
                    "description": (
                        "Named account matching NOTION_<ACCOUNT>_TOKEN (e.g. orderly). "
                        "Optional if only one account is configured or NOTION_DEFAULT_TOKEN exists."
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
