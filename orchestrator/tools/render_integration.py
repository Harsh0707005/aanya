"""Multi-account Render REST API integration (services, deploys, datastores).

Reads API keys from env vars:

    RENDER_DEFAULT_API_KEY          → account "default"
    RENDER_<ACCOUNT>_API_KEY        → account "<account>" (lowercased label)

Uses the public API at https://api.render.com/v1. Prefer stdlib urllib.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .base import Tool
from .registry import register

_API_BASE = "https://api.render.com/v1"
_TIMEOUT_SECONDS = 30
_RETRY_BACKOFF_SECONDS = 1.5
_DEFAULT_MAX_PAGES = 5
_DEFAULT_PAGE_SIZE = 20

_ENV_KEY_RE = re.compile(r"^RENDER_(.+)_API_KEY$", re.IGNORECASE)

_VALID_ACTIONS = frozenset(
    {
        # Core (spec)
        "list_accounts",
        "list_teams",
        "list_services",
        "get_service",
        "list_deployments",
        "trigger_deploy",
        "restart_service",
        "suspend_service",
        "resume_service",
        "list_instances",
        "service_health",
        # Comprehensive coverage
        "get_deploy",
        "cancel_deploy",
        "rollback_deploy",
        "update_service",
        "delete_service",
        "scale_service",
        "list_env_vars",
        "update_env_vars",
        "list_custom_domains",
        "list_postgres",
        "get_postgres",
        "list_redis",
        "get_redis",
        "list_jobs",
        "run_job",
        "get_logs",
        "get_build_logs",
    }
)

# Actions that need a service_id up front.
_SERVICE_ID_ACTIONS = frozenset(
    {
        "get_service",
        "list_deployments",
        "trigger_deploy",
        "restart_service",
        "suspend_service",
        "resume_service",
        "list_instances",
        "service_health",
        "get_deploy",
        "cancel_deploy",
        "rollback_deploy",
        "update_service",
        "delete_service",
        "scale_service",
        "list_env_vars",
        "update_env_vars",
        "list_custom_domains",
        "list_jobs",
        "run_job",
        "get_build_logs",
    }
)


def _envelope(
    *,
    success: bool,
    action: str,
    account: str | None,
    status_code: int | None,
    data: Any = None,
    error: str | None = None,
) -> str:
    return json.dumps(
        {
            "success": success,
            "action": action,
            "account": account,
            "status_code": status_code,
            "data": data,
            "error": error,
        },
        indent=2,
    )


def _discover_accounts(environ: dict[str, str] | None = None) -> list[str]:
    """Return account labels from RENDER_*_API_KEY env vars (no secret values)."""
    env = environ if environ is not None else os.environ
    names: set[str] = set()
    for key, value in env.items():
        if not value or not str(value).strip():
            continue
        m = _ENV_KEY_RE.match(key)
        if not m:
            continue
        label = m.group(1).strip().lower()
        if label == "default":
            names.add("default")
        else:
            names.add(label)
    return sorted(names)


def _env_var_for_account(account: str) -> str:
    return f"RENDER_{account.strip().upper()}_API_KEY"


def _resolve_api_key(
    account_name: str | None = None,
    environ: dict[str, str] | None = None,
) -> tuple[str, str] | tuple[None, str]:
    """Return (account_label, api_key) or (None, error_envelope_ready_message).

    The second element of a failure is a human error string (not a full envelope).
    """
    env = environ if environ is not None else os.environ

    if account_name is not None and str(account_name).strip():
        account = str(account_name).strip().lower()
        var = _env_var_for_account(account)
        # Case-insensitive env lookup
        key = ""
        for k, v in env.items():
            if k.upper() == var.upper():
                key = (v or "").strip()
                break
        if not key:
            return None, (
                f"not_configured: no API key for account '{account}'. "
                f"Set {var} in the environment."
            )
        return account, key

    # Default account logic: prefer RENDER_DEFAULT_API_KEY, else sole configured account.
    for k, v in env.items():
        if k.upper() == "RENDER_DEFAULT_API_KEY" and (v or "").strip():
            return "default", v.strip()

    accounts = _discover_accounts(env)
    if len(accounts) == 1:
        only = accounts[0]
        var = _env_var_for_account(only)
        for k, v in env.items():
            if k.upper() == var.upper() and (v or "").strip():
                return only, v.strip()

    if not accounts:
        return None, (
            "not_configured: no Render API key found. "
            "Set RENDER_DEFAULT_API_KEY or RENDER_<ACCOUNT>_API_KEY."
        )
    return None, (
        "not_configured: multiple Render accounts configured and no account_name "
        "given; pass account_name or set RENDER_DEFAULT_API_KEY. "
        f"Available: {', '.join(accounts)}"
    )


def _parse_link_next(link_header: str | None) -> str | None:
    """Extract a next-page URL (or cursor) from a Link header if present."""
    if not link_header:
        return None
    # Format: <url>; rel="next", <url>; rel="prev"
    for part in link_header.split(","):
        if 'rel="next"' not in part and "rel=next" not in part:
            continue
        m = re.search(r"<([^>]+)>", part)
        if m:
            return m.group(1)
    return None


def _unwrap_list_items(payload: Any) -> tuple[list[Any], str | None]:
    """Unwrap Render's [{cursor, resource}, ...] lists into (items, next_cursor)."""
    if not isinstance(payload, list):
        return ([payload] if payload is not None else []), None
    if not payload:
        return [], None

    items: list[Any] = []
    last_cursor: str | None = None
    resource_keys = (
        "service",
        "deploy",
        "owner",
        "team",
        "instance",
        "postgres",
        "redis",
        "job",
        "envVar",
        "env_var",
        "customDomain",
        "custom_domain",
    )
    for entry in payload:
        if isinstance(entry, dict) and "cursor" in entry:
            last_cursor = entry.get("cursor") or last_cursor
            unwrapped = None
            for rk in resource_keys:
                if rk in entry:
                    unwrapped = entry[rk]
                    break
            if unwrapped is None:
                # Unknown wrapper — drop cursor key and keep the rest
                rest = {k: v for k, v in entry.items() if k != "cursor"}
                unwrapped = rest if rest else entry
            items.append(unwrapped)
        else:
            items.append(entry)
    return items, last_cursor


def _epoch_to_rfc3339(ts: int) -> str:
    """Render's Logs API requires startTime/endTime as RFC3339, not epoch."""
    return (
        datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


_RFC3339_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:\d{2})?$"
)


def _rfc3339_to_epoch(value: str | None) -> int | None:
    """Parse a Render RFC3339 timestamp (often nanosecond precision) to epoch seconds."""
    if not value:
        return None
    m = _RFC3339_RE.match(value.strip())
    if not m:
        return None
    base, frac, tz = m.groups()
    frac = frac[:7] if frac else ""  # cap sub-second digits at microseconds
    tz = "+00:00" if (tz is None or tz == "Z") else tz
    try:
        return int(datetime.datetime.fromisoformat(base + frac + tz).timestamp())
    except ValueError:
        return None


def _format_log_entries(payload: Any) -> list[str]:
    """Parse a Render Logs API response into readable 'timestamp  message' lines."""
    entries = payload
    if isinstance(payload, dict):
        entries = payload.get("logs")
    if not isinstance(entries, list):
        return []
    lines: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            lines.append(str(entry))
            continue
        ts = entry.get("timestamp") or ""
        msg = entry.get("message") or ""
        line = f"{ts}  {msg}".strip()
        lines.append(line if line else json.dumps(entry))
    return lines


class _ApiError(Exception):
    def __init__(self, message: str, status_code: int | None = None, body: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def _http_request(
    method: str,
    path: str,
    *,
    api_key: str,
    query: dict[str, Any] | None = None,
    json_body: Any | None = None,
    absolute_url: str | None = None,
) -> tuple[int, Any, dict[str, str]]:
    """Perform one HTTP call. Returns (status, parsed_body, response_headers)."""
    if absolute_url:
        url = absolute_url
    else:
        qs = ""
        if query:
            filtered = {
                k: v
                for k, v in query.items()
                if v is not None and v != "" and v != []
            }
            if filtered:
                encoded = {
                    k: v if isinstance(v, (list, tuple)) else str(v)
                    for k, v in filtered.items()
                }
                qs = "?" + urllib.parse.urlencode(encoded, doseq=True)
        url = f"{_API_BASE}{path}{qs}"

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }
    body_bytes: bytes | None = None
    if json_body is not None:
        body_bytes = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)

    def _do() -> tuple[int, Any, dict[str, str]]:
        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT_SECONDS) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = getattr(resp, "status", None) or resp.getcode()
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            status = exc.code
            resp_headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
            parsed: Any
            try:
                parsed = json.loads(raw) if raw.strip() else None
            except json.JSONDecodeError:
                parsed = raw
            raise _ApiError(
                f"Render API HTTP {status}: {raw[:500]}",
                status_code=status,
                body=parsed,
            ) from exc
        except urllib.error.URLError as exc:
            raise _ApiError(f"Render API request failed: {exc.reason}") from exc

        if not raw.strip():
            return int(status), None, resp_headers
        try:
            return int(status), json.loads(raw), resp_headers
        except json.JSONDecodeError:
            return int(status), raw, resp_headers

    try:
        return _do()
    except _ApiError as exc:
        if exc.status_code in {429, 500, 502, 503, 504}:
            time.sleep(_RETRY_BACKOFF_SECONDS)
            return _do()
        raise


def _paginate(
    path: str,
    *,
    api_key: str,
    query: dict[str, Any] | None = None,
    page_size: int | None = None,
    cursor: str | None = None,
    fetch_all: bool = False,
    max_pages: int = _DEFAULT_MAX_PAGES,
) -> tuple[list[Any], int]:
    """Fetch one page or follow cursor/Link pagination. Returns (items, last_status)."""
    collected: list[Any] = []
    next_cursor = cursor
    next_absolute: str | None = None
    pages = 0
    last_status = 200
    base_query = dict(query or {})
    limit = page_size if page_size is not None else _DEFAULT_PAGE_SIZE
    if limit is not None:
        base_query["limit"] = int(limit)

    while True:
        pages += 1
        if next_absolute:
            status, payload, headers = _http_request(
                "GET", path, api_key=api_key, absolute_url=next_absolute
            )
        else:
            q = dict(base_query)
            if next_cursor:
                q["cursor"] = next_cursor
            status, payload, headers = _http_request(
                "GET", path, api_key=api_key, query=q
            )
        last_status = status
        items, last_item_cursor = _unwrap_list_items(payload)
        collected.extend(items)

        if not fetch_all or pages >= max_pages:
            break

        link_next = _parse_link_next(headers.get("link"))
        if link_next:
            next_absolute = link_next
            next_cursor = None
            continue

        next_absolute = None
        if not last_item_cursor or not items:
            break
        if len(items) < int(limit or _DEFAULT_PAGE_SIZE):
            break
        next_cursor = last_item_cursor

    return collected, last_status


def _require_service_id(service_id: str | None) -> str | None:
    sid = (service_id or "").strip()
    return sid or None


def _boolish(value: Any) -> bool | None:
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


def _list_accounts_action() -> str:
    accounts = _discover_accounts()
    return _envelope(
        success=True,
        action="list_accounts",
        account=None,
        status_code=None,
        data={"accounts": accounts},
    )


def _service_health(api_key: str, service_id: str) -> tuple[int, dict[str, Any]]:
    status, service, _ = _http_request(
        "GET", f"/services/{service_id}", api_key=api_key
    )
    if isinstance(service, dict) and "service" in service and len(service) <= 2:
        service = service["service"]

    latest_deploy = None
    try:
        deploys, _ = _paginate(
            f"/services/{service_id}/deploys",
            api_key=api_key,
            page_size=1,
            fetch_all=False,
        )
        if deploys:
            latest_deploy = deploys[0]
    except _ApiError:
        latest_deploy = None

    instances_healthy: bool | None = None
    issues: list[str] = []
    try:
        instances, _ = _paginate(
            f"/services/{service_id}/instances",
            api_key=api_key,
            fetch_all=True,
            max_pages=3,
        )
        if instances:
            unhealthy = []
            for inst in instances:
                if not isinstance(inst, dict):
                    continue
                st = str(inst.get("status") or inst.get("state") or "").lower()
                if st and st not in {"running", "active", "healthy", "live"}:
                    unhealthy.append(st or "unknown")
            instances_healthy = len(unhealthy) == 0
            if unhealthy:
                issues.append(
                    f"{len(unhealthy)} instance(s) not healthy: {', '.join(unhealthy[:5])}"
                )
        else:
            instances_healthy = None
    except _ApiError as exc:
        instances_healthy = None
        if exc.status_code not in {404, 400}:
            issues.append(f"could not fetch instances: {exc}")

    svc = service if isinstance(service, dict) else {}
    suspended = svc.get("suspended")
    svc_status = svc.get("status") or (
        "suspended" if suspended and suspended != "not_suspended" else "active"
    )
    if suspended and suspended not in (False, "not_suspended", "NOT_SUSPENDED"):
        issues.append(f"service suspended ({suspended})")

    deploy_summary = None
    if isinstance(latest_deploy, dict):
        deploy_status = latest_deploy.get("status")
        deploy_summary = {
            "id": latest_deploy.get("id"),
            "status": deploy_status,
            "createdAt": latest_deploy.get("createdAt"),
        }
        if deploy_status and str(deploy_status).lower() in {
            "build_failed",
            "update_failed",
            "canceled",
            "cancelled",
            "deactivated",
        }:
            issues.append(f"latest deploy status: {deploy_status}")

    summary = {
        "serviceId": svc.get("id") or service_id,
        "name": svc.get("name"),
        "type": svc.get("type"),
        "status": svc_status,
        "latestDeploy": deploy_summary,
        "instancesHealthy": instances_healthy,
        "issues": issues,
    }
    return status, summary


def _render_integration(
    action: str,
    account_name: str | None = None,
    team_id: str | None = None,
    service_id: str | None = None,
    service_type: str | None = None,
    deploy_id: str | None = None,
    clear_cache: bool | str | None = None,
    page_size: int | str | None = None,
    cursor: str | None = None,
    all: bool | str | None = False,  # noqa: A002 — matches tool schema name
    max_pages: int | str | None = None,
    num_instances: int | str | None = None,
    postgres_id: str | None = None,
    redis_id: str | None = None,
    start_command: str | None = None,
    env_vars: list | dict | str | None = None,
    patch: dict | str | None = None,
    resource_id: str | None = None,
    limit: int | str | None = None,
    start_time: int | str | None = None,
    end_time: int | str | None = None,
) -> str:
    try:
        act = (action or "").strip()
        if act not in _VALID_ACTIONS:
            return _envelope(
                success=False,
                action=act or "",
                account=None,
                status_code=None,
                error=(
                    "invalid action. Must be one of: "
                    + ", ".join(sorted(_VALID_ACTIONS))
                ),
            )

        if act == "list_accounts":
            return _list_accounts_action()

        resolved = _resolve_api_key(account_name)
        if resolved[0] is None:
            return _envelope(
                success=False,
                action=act,
                account=(account_name or "").strip().lower() or None,
                status_code=None,
                error=resolved[1],
            )
        account, api_key = resolved  # type: ignore[misc]

        fetch_all = _boolish(all) or False
        ps = _as_int(page_size, None)
        mp = _as_int(max_pages, _DEFAULT_MAX_PAGES) or _DEFAULT_MAX_PAGES
        if fetch_all and ps is None:
            ps = _DEFAULT_PAGE_SIZE

        sid = _require_service_id(service_id)
        if act in _SERVICE_ID_ACTIONS and not sid:
            return _envelope(
                success=False,
                action=act,
                account=account,
                status_code=None,
                error=f"service_id is required for action '{act}'",
            )

        # --- teams / owners (Render renamed teams → owners; type includes team) ---
        if act == "list_teams":
            # Prefer /owners (current API). Fall back to /teams if present.
            try:
                items, status = _paginate(
                    "/owners",
                    api_key=api_key,
                    page_size=ps,
                    cursor=cursor,
                    fetch_all=fetch_all,
                    max_pages=mp,
                )
            except _ApiError as exc:
                if exc.status_code == 404:
                    items, status = _paginate(
                        "/teams",
                        api_key=api_key,
                        page_size=ps,
                        cursor=cursor,
                        fetch_all=fetch_all,
                        max_pages=mp,
                    )
                else:
                    raise
            return _envelope(
                success=True,
                action=act,
                account=account,
                status_code=status,
                data=items,
            )

        if act == "list_services":
            query: dict[str, Any] = {}
            owner = (team_id or "").strip()
            if owner:
                query["ownerId"] = owner
            # API also accepts type= filter; still apply client-side for safety
            type_filter = (service_type or "").strip()
            if type_filter:
                query["type"] = type_filter
            items, status = _paginate(
                "/services",
                api_key=api_key,
                query=query,
                page_size=ps,
                cursor=cursor,
                fetch_all=fetch_all,
                max_pages=mp,
            )
            if type_filter:
                items = [
                    s
                    for s in items
                    if isinstance(s, dict)
                    and str(s.get("type", "")).lower() == type_filter.lower()
                ]
            return _envelope(
                success=True,
                action=act,
                account=account,
                status_code=status,
                data=items,
            )

        if act == "get_service":
            status, data, _ = _http_request(
                "GET", f"/services/{sid}", api_key=api_key
            )
            if isinstance(data, dict) and "service" in data and "id" not in data:
                data = data["service"]
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=data
            )

        if act == "list_deployments":
            items, status = _paginate(
                f"/services/{sid}/deploys",
                api_key=api_key,
                page_size=ps,
                cursor=cursor,
                fetch_all=fetch_all,
                max_pages=mp,
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=items
            )

        if act == "trigger_deploy":
            body: dict[str, Any] = {}
            cc = _boolish(clear_cache)
            if cc is True:
                body["clearCache"] = "clear"
            elif cc is False:
                body["clearCache"] = "do_not_clear"
            elif isinstance(clear_cache, str) and clear_cache.strip():
                # Allow passthrough of API enum values
                body["clearCache"] = clear_cache.strip()
            status, data, _ = _http_request(
                "POST",
                f"/services/{sid}/deploys",
                api_key=api_key,
                json_body=body if body else {},
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=data
            )

        if act == "restart_service":
            status, data, _ = _http_request(
                "POST", f"/services/{sid}/restart", api_key=api_key, json_body={}
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=data
            )

        if act == "suspend_service":
            status, data, _ = _http_request(
                "POST", f"/services/{sid}/suspend", api_key=api_key, json_body={}
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=data
            )

        if act == "resume_service":
            status, data, _ = _http_request(
                "POST", f"/services/{sid}/resume", api_key=api_key, json_body={}
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=data
            )

        if act == "list_instances":
            # Current API: GET /services/{id}/instances
            # Spec mentioned GET /instances?serviceId= — try primary, fall back.
            try:
                items, status = _paginate(
                    f"/services/{sid}/instances",
                    api_key=api_key,
                    page_size=ps,
                    cursor=cursor,
                    fetch_all=fetch_all,
                    max_pages=mp,
                )
            except _ApiError as exc:
                if exc.status_code == 404:
                    items, status = _paginate(
                        "/instances",
                        api_key=api_key,
                        query={"serviceId": sid},
                        page_size=ps,
                        cursor=cursor,
                        fetch_all=fetch_all,
                        max_pages=mp,
                    )
                else:
                    raise
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=items
            )

        if act == "service_health":
            status, summary = _service_health(api_key, sid)  # type: ignore[arg-type]
            return _envelope(
                success=True,
                action=act,
                account=account,
                status_code=status,
                data=summary,
            )

        # --- comprehensive extras ---
        if act == "get_deploy":
            did = (deploy_id or "").strip()
            if not did:
                return _envelope(
                    success=False,
                    action=act,
                    account=account,
                    status_code=None,
                    error="deploy_id is required for action 'get_deploy'",
                )
            status, data, _ = _http_request(
                "GET",
                f"/services/{sid}/deploys/{did}",
                api_key=api_key,
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=data
            )

        if act == "cancel_deploy":
            did = (deploy_id or "").strip()
            if not did:
                return _envelope(
                    success=False,
                    action=act,
                    account=account,
                    status_code=None,
                    error="deploy_id is required for action 'cancel_deploy'",
                )
            status, data, _ = _http_request(
                "POST",
                f"/services/{sid}/deploys/{did}/cancel",
                api_key=api_key,
                json_body={},
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=data
            )

        if act == "rollback_deploy":
            did = (deploy_id or "").strip()
            if not did:
                return _envelope(
                    success=False,
                    action=act,
                    account=account,
                    status_code=None,
                    error="deploy_id is required for action 'rollback_deploy'",
                )
            status, data, _ = _http_request(
                "POST",
                f"/services/{sid}/rollback",
                api_key=api_key,
                json_body={"deployId": did},
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=data
            )

        if act == "update_service":
            body = patch
            if isinstance(body, str):
                try:
                    body = json.loads(body)
                except json.JSONDecodeError:
                    return _envelope(
                        success=False,
                        action=act,
                        account=account,
                        status_code=None,
                        error="patch must be a JSON object (or JSON string)",
                    )
            if not isinstance(body, dict) or not body:
                return _envelope(
                    success=False,
                    action=act,
                    account=account,
                    status_code=None,
                    error="patch (object) is required for action 'update_service'",
                )
            status, data, _ = _http_request(
                "PATCH",
                f"/services/{sid}",
                api_key=api_key,
                json_body=body,
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=data
            )

        if act == "delete_service":
            status, data, _ = _http_request(
                "DELETE", f"/services/{sid}", api_key=api_key
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=data
            )

        if act == "scale_service":
            n = _as_int(num_instances, None)
            if n is None:
                return _envelope(
                    success=False,
                    action=act,
                    account=account,
                    status_code=None,
                    error="num_instances is required for action 'scale_service'",
                )
            status, data, _ = _http_request(
                "POST",
                f"/services/{sid}/scale",
                api_key=api_key,
                json_body={"numInstances": n},
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=data
            )

        if act == "list_env_vars":
            items, status = _paginate(
                f"/services/{sid}/env-vars",
                api_key=api_key,
                page_size=ps,
                cursor=cursor,
                fetch_all=fetch_all,
                max_pages=mp,
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=items
            )

        if act == "update_env_vars":
            body = env_vars
            if isinstance(body, str):
                try:
                    body = json.loads(body)
                except json.JSONDecodeError:
                    return _envelope(
                        success=False,
                        action=act,
                        account=account,
                        status_code=None,
                        error="env_vars must be JSON (list of {key, value} or object map)",
                    )
            if isinstance(body, dict):
                body = [{"key": k, "value": v} for k, v in body.items()]
            if not isinstance(body, list) or not body:
                return _envelope(
                    success=False,
                    action=act,
                    account=account,
                    status_code=None,
                    error="env_vars (list or object) is required for action 'update_env_vars'",
                )
            status, data, _ = _http_request(
                "PUT",
                f"/services/{sid}/env-vars",
                api_key=api_key,
                json_body=body,
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=data
            )

        if act == "list_custom_domains":
            items, status = _paginate(
                f"/services/{sid}/custom-domains",
                api_key=api_key,
                page_size=ps,
                cursor=cursor,
                fetch_all=fetch_all,
                max_pages=mp,
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=items
            )

        if act == "list_postgres":
            query = {}
            owner = (team_id or "").strip()
            if owner:
                query["ownerId"] = owner
            items, status = _paginate(
                "/postgres",
                api_key=api_key,
                query=query,
                page_size=ps,
                cursor=cursor,
                fetch_all=fetch_all,
                max_pages=mp,
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=items
            )

        if act == "get_postgres":
            pid = (postgres_id or "").strip()
            if not pid:
                return _envelope(
                    success=False,
                    action=act,
                    account=account,
                    status_code=None,
                    error="postgres_id is required for action 'get_postgres'",
                )
            status, data, _ = _http_request(
                "GET", f"/postgres/{pid}", api_key=api_key
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=data
            )

        if act == "list_redis":
            query = {}
            owner = (team_id or "").strip()
            if owner:
                query["ownerId"] = owner
            items, status = _paginate(
                "/redis",
                api_key=api_key,
                query=query,
                page_size=ps,
                cursor=cursor,
                fetch_all=fetch_all,
                max_pages=mp,
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=items
            )

        if act == "get_redis":
            rid = (redis_id or "").strip()
            if not rid:
                return _envelope(
                    success=False,
                    action=act,
                    account=account,
                    status_code=None,
                    error="redis_id is required for action 'get_redis'",
                )
            status, data, _ = _http_request(
                "GET", f"/redis/{rid}", api_key=api_key
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=data
            )

        if act == "list_jobs":
            items, status = _paginate(
                f"/services/{sid}/jobs",
                api_key=api_key,
                page_size=ps,
                cursor=cursor,
                fetch_all=fetch_all,
                max_pages=mp,
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=items
            )

        if act == "run_job":
            cmd = (start_command or "").strip()
            if not cmd:
                return _envelope(
                    success=False,
                    action=act,
                    account=account,
                    status_code=None,
                    error="start_command is required for action 'run_job'",
                )
            status, data, _ = _http_request(
                "POST",
                f"/services/{sid}/jobs",
                api_key=api_key,
                json_body={"startCommand": cmd},
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=data
            )

        if act == "get_logs":
            # Prefer explicit resource_id; fall back to service_id as the resource.
            rid = (resource_id or "").strip() or (sid or "").strip()
            if not rid:
                return _envelope(
                    success=False,
                    action=act,
                    account=account,
                    status_code=None,
                    error="resource_id or service_id is required for action 'get_logs'",
                )
            lim = _as_int(limit, 50) or 50
            # Render List Logs: ownerId + resource (array) + limit
            # https://api-docs.render.com/reference/list-logs
            query: dict[str, Any] = {"resource": rid, "limit": lim}
            owner = (team_id or "").strip()
            if owner:
                query["ownerId"] = owner
            status, data, _ = _http_request(
                "GET",
                "/logs",
                api_key=api_key,
                query=query,
            )
            return _envelope(
                success=True, action=act, account=account, status_code=status, data=data
            )

        if act == "get_build_logs":
            did = (deploy_id or "").strip()
            if not did:
                return _envelope(
                    success=False,
                    action=act,
                    account=account,
                    status_code=None,
                    error="deploy_id is required for action 'get_build_logs'",
                )

            owner_id = (team_id or "").strip()
            if not owner_id:
                # Look up the service to find its ownerId (team/workspace).
                _svc_status, svc_data, _ = _http_request(
                    "GET", f"/services/{sid}", api_key=api_key
                )
                svc = svc_data
                if isinstance(svc, dict) and "service" in svc and "id" not in svc:
                    svc = svc["service"]
                owner_id = (svc or {}).get("ownerId") if isinstance(svc, dict) else None
                if not owner_id:
                    return _envelope(
                        success=False,
                        action=act,
                        account=account,
                        status_code=None,
                        error=(
                            f"could not determine ownerId from service '{sid}'; "
                            "pass team_id explicitly"
                        ),
                    )

            # The Logs API's `resource` filter only matches service/datastore ids,
            # not individual deploy ids — a deploy id is syntactically accepted
            # but silently matches nothing. To scope results to this one
            # deployment's build, bound the query to the deploy's own build
            # window (with a small pad) unless the caller gave explicit times.
            st = _as_int(start_time, None)
            et = _as_int(end_time, None)
            if st is None or et is None:
                try:
                    _d_status, deploy_data, _ = _http_request(
                        "GET", f"/services/{sid}/deploys/{did}", api_key=api_key
                    )
                except _ApiError as exc:
                    return _envelope(
                        success=False,
                        action=act,
                        account=account,
                        status_code=exc.status_code,
                        error=f"could not look up deploy '{did}': {exc}",
                    )
                deploy_info = deploy_data if isinstance(deploy_data, dict) else {}
                if st is None:
                    started = _rfc3339_to_epoch(
                        deploy_info.get("startedAt") or deploy_info.get("createdAt")
                    )
                    st = started - 60 if started is not None else None
                if et is None:
                    finished = _rfc3339_to_epoch(
                        deploy_info.get("finishedAt") or deploy_info.get("updatedAt")
                    )
                    et = finished + 60 if finished is not None else None

            lim = _as_int(limit, 100) or 100
            log_query: dict[str, Any] = {
                "ownerId": owner_id,
                "resource": [sid],
                "type": ["build"],
                "direction": "backward",
                "limit": lim,
            }
            if st is not None:
                log_query["startTime"] = _epoch_to_rfc3339(st)
            if et is not None:
                log_query["endTime"] = _epoch_to_rfc3339(et)

            status, data, _ = _http_request(
                "GET", "/logs", api_key=api_key, query=log_query
            )
            lines = _format_log_entries(data)
            return _envelope(
                success=True,
                action=act,
                account=account,
                status_code=status,
                data={
                    "ownerId": owner_id,
                    "serviceId": sid,
                    "deployId": did,
                    "lineCount": len(lines),
                    "logs": lines,
                },
            )

        return _envelope(
            success=False,
            action=act,
            account=account,
            status_code=None,
            error=f"unhandled action '{act}'",
        )

    except _ApiError as exc:
        return _envelope(
            success=False,
            action=(action or "").strip(),
            account=(account_name or "").strip().lower() or None,
            status_code=exc.status_code,
            data=exc.body,
            error=str(exc),
        )
    except Exception as exc:  # noqa: BLE001 — tool contract: never raise
        return _envelope(
            success=False,
            action=(action or "").strip(),
            account=(account_name or "").strip().lower() or None,
            status_code=None,
            error=f"error: {exc}",
        )


register(
    Tool(
        name="render_integration",
        description=(
            "Manage Render services via the Render REST API across multiple "
            "accounts. Supports listing teams and services, getting service "
            "details and deployments, triggering and managing deploys, and "
            "summarizing service health. Reads API keys from env vars per account."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": (
                        "Operation to perform. One of: list_accounts, list_teams, "
                        "list_services, get_service, list_deployments, trigger_deploy, "
                        "restart_service, suspend_service, resume_service, "
                        "list_instances, service_health, get_deploy, cancel_deploy, "
                        "rollback_deploy, update_service, delete_service, "
                        "scale_service, list_env_vars, update_env_vars, "
                        "list_custom_domains, list_postgres, get_postgres, "
                        "list_redis, get_redis, list_jobs, run_job, get_logs, "
                        "get_build_logs. "
                        "Call list_accounts when the user asks which accounts exist."
                    ),
                    "enum": sorted(_VALID_ACTIONS),
                },
                "account_name": {
                    "type": "string",
                    "description": (
                        "Which Render account to use. API key from "
                        "RENDER_<ACCOUNT>_API_KEY (or RENDER_DEFAULT_API_KEY when "
                        "omitted / 'default')."
                    ),
                },
                "team_id": {
                    "type": "string",
                    "description": (
                        "Owner/team id filter for list_services / list_postgres / "
                        "list_redis / get_logs / get_build_logs (maps to ownerId; "
                        "for get_build_logs it's looked up automatically from "
                        "service_id if omitted)."
                    ),
                },
                "service_id": {
                    "type": "string",
                    "description": (
                        "Render service id (e.g. srv-abc123). For get_build_logs, "
                        "used to look up the deploy's team/ownerId (unless team_id "
                        "is passed explicitly)."
                    ),
                },
                "service_type": {
                    "type": "string",
                    "description": (
                        "Optional service type filter for list_services "
                        "(web_service, static_site, private_service, "
                        "background_worker, cron_job)."
                    ),
                },
                "deploy_id": {
                    "type": "string",
                    "description": (
                        "Deploy id for get_deploy / cancel_deploy / rollback_deploy / "
                        "get_build_logs."
                    ),
                },
                "clear_cache": {
                    "type": "boolean",
                    "description": (
                        "For trigger_deploy: if true, clear build cache before deploy."
                    ),
                },
                "page_size": {
                    "type": "integer",
                    "description": "Page size (API limit) for list actions.",
                },
                "cursor": {
                    "type": "string",
                    "description": "Pagination cursor for list actions.",
                },
                "all": {
                    "type": "boolean",
                    "description": (
                        "If true, follow pagination until exhausted (capped by max_pages)."
                    ),
                },
                "max_pages": {
                    "type": "integer",
                    "description": "Max pages to fetch when all=true (default 5).",
                },
                "num_instances": {
                    "type": "integer",
                    "description": "Target instance count for scale_service.",
                },
                "postgres_id": {
                    "type": "string",
                    "description": "Postgres instance id for get_postgres.",
                },
                "redis_id": {
                    "type": "string",
                    "description": "Redis instance id for get_redis.",
                },
                "start_command": {
                    "type": "string",
                    "description": "Command to run for run_job (one-off job).",
                },
                "env_vars": {
                    "description": (
                        "For update_env_vars: list of {key, value} or a key→value object. "
                        "Replaces the service env var set (PUT)."
                    ),
                },
                "patch": {
                    "type": "object",
                    "description": "Partial service fields for update_service (PATCH body).",
                },
                "resource_id": {
                    "type": "string",
                    "description": "Resource id for get_logs (defaults to service_id).",
                },
                "limit": {
                    "type": "integer",
                    "description": (
                        "Log line limit for get_logs (default 50) or get_build_logs "
                        "(default 100)."
                    ),
                },
                "start_time": {
                    "type": "integer",
                    "description": (
                        "Optional Unix/epoch timestamp: start of the range for "
                        "get_build_logs."
                    ),
                },
                "end_time": {
                    "type": "integer",
                    "description": (
                        "Optional Unix/epoch timestamp: end of the range for "
                        "get_build_logs."
                    ),
                },
            },
            "required": ["action"],
        },
        handler=_render_integration,
    )
)
