"""GoDaddy Domains API v1 — DNS record management (API key/secret only).

Authenticate with ``Authorization: sso-key <KEY>:<SECRET>`` from env vars
``GODADDY_API_KEY`` / ``GODADDY_API_SECRET``, or a named account via
``account_name`` → ``GODADDY_<ACCOUNT>_API_KEY`` / ``GODADDY_<ACCOUNT>_API_SECRET``.
Never uses browser cookies or session data.

Example invocations (handler returns a JSON string):

    # Show every domain in the account
    godaddy_dns(action="list_domains")

    # Domains matching a substring
    godaddy_dns(action="list_domains", search="aanya")

    # Domain detail
    godaddy_dns(action="get_domain", domain="doitaanya.com")

    # All DNS records / filter by type / type+name
    godaddy_dns(action="list_records", domain="doitaanya.com")
    godaddy_dns(action="list_records", domain="doitaanya.com", type="MX")
    godaddy_dns(action="list_records", domain="doitaanya.com", type="TXT", name="@")

    # Add an A record (api.doitaanya.com → 203.0.113.10)
    godaddy_dns(
        action="add_record",
        domain="doitaanya.com",
        type="A",
        name="api",
        data="203.0.113.10",
    )

    # Point www at an IP (A record)
    godaddy_dns(
        action="add_record",
        domain="doitaanya.com",
        type="A",
        name="www",
        data="203.0.113.11",
    )

    # Replace all A records on the apex (@)
    godaddy_dns(
        action="replace_records",
        domain="examplecorp.com",
        type="A",
        name="@",
        records=[{"data": "203.0.113.10", "ttl": 600}],
    )

    # Delete a TXT record (name e.g. "@" or "_acme-challenge")
    godaddy_dns(
        action="delete_record",
        domain="doitaanya.com",
        type="TXT",
        name="@",
    )

    # Dry-run a write (no network call)
    godaddy_dns(
        action="add_record",
        domain="doitaanya.com",
        type="TXT",
        name="_acme-challenge",
        data="verify-token",
        dry_run=True,
    )

    # Inventory of configured accounts (from env)
    godaddy_dns(action="list_accounts")
"""

from __future__ import annotations

import html
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .base import Tool
from .registry import register

_API_BASE = "https://api.godaddy.com"
_TIMEOUT = 30
_DEFAULT_TTL = 600

# Common GoDaddy DNS types — unfamiliar types are still sent to the API.
_KNOWN_TYPES = frozenset(
    {"A", "AAAA", "CNAME", "MX", "NS", "SOA", "SRV", "TXT", "CAA", "PTR", "DS"}
)

_VALID_ACTIONS = (
    "list_accounts",
    "list_domains",
    "get_domain",
    "list_records",
    "add_record",
    "replace_records",
    "replace_records_by_type",
    "replace_all_records",
    "delete_record",
)

_WRITE_ACTIONS = frozenset(
    {
        "add_record",
        "replace_records",
        "replace_records_by_type",
        "replace_all_records",
        "delete_record",
    }
)

_ACCOUNT_KEY_RE = re.compile(r"^GODADDY_(.+)_API_KEY$", re.IGNORECASE)
_ACCOUNT_SECRET_RE = re.compile(r"^GODADDY_(.+)_API_SECRET$", re.IGNORECASE)


def _result(
    *,
    ok: bool,
    action: str,
    summary: str,
    data: Any = None,
    error: str | None = None,
    status_code: int | None = None,
    dry_run: dict[str, Any] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "ok": ok,
        "action": action,
        "summary": summary,
        "data": data,
    }
    if error is not None:
        payload["error"] = error
    if status_code is not None:
        payload["status_code"] = status_code
    if dry_run is not None:
        payload["dry_run"] = dry_run
    return json.dumps(payload, indent=2, default=str)


def _error(
    action: str,
    message: str,
    *,
    status_code: int | None = None,
    data: Any = None,
) -> str:
    """Return an error:…-prefixed string that also embeds structured JSON."""
    body = _result(
        ok=False,
        action=action,
        summary=message,
        data=data,
        error=message,
        status_code=status_code,
    )
    return f"error: {message}\n{body}"


def _env_lookup(env: dict[str, str], name: str) -> str:
    target = name.upper()
    for k, v in env.items():
        if k.upper() == target:
            return (v or "").strip()
    return ""


def _discover_accounts(environ: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Discover named + default GoDaddy credential pairs from the environment."""
    env = environ if environ is not None else os.environ
    accounts: list[dict[str, Any]] = []

    default_key = _env_lookup(env, "GODADDY_API_KEY")
    default_secret = _env_lookup(env, "GODADDY_API_SECRET")
    if default_key and default_secret:
        accounts.append(
            {
                "account_name": "default",
                "key_env": "GODADDY_API_KEY",
                "secret_env": "GODADDY_API_SECRET",
                "configured": True,
            }
        )

    keys_by_label: dict[str, str] = {}
    secrets_by_label: dict[str, str] = {}
    for k, v in env.items():
        if not (v or "").strip():
            continue
        mk = _ACCOUNT_KEY_RE.match(k)
        if mk:
            label = mk.group(1).strip().lower()
            if label == "api":
                # GODADDY_API_KEY matched as label "api" — skip; handled as default.
                continue
            keys_by_label[label] = k
        ms = _ACCOUNT_SECRET_RE.match(k)
        if ms:
            label = ms.group(1).strip().lower()
            if label == "api":
                continue
            secrets_by_label[label] = k

    for label in sorted(set(keys_by_label) | set(secrets_by_label)):
        key_var = f"GODADDY_{label.upper()}_API_KEY"
        secret_var = f"GODADDY_{label.upper()}_API_SECRET"
        has_both = bool(_env_lookup(env, key_var) and _env_lookup(env, secret_var))
        accounts.append(
            {
                "account_name": label,
                "key_env": key_var,
                "secret_env": secret_var,
                "configured": has_both,
            }
        )
    return accounts


def _resolve_credentials(
    account_name: str | None = None,
    environ: dict[str, str] | None = None,
) -> tuple[str, str] | str:
    """Return (key, secret) or an error message string naming the missing vars."""
    env = environ if environ is not None else os.environ

    if account_name is not None and str(account_name).strip():
        label = str(account_name).strip().lower()
        if label == "default":
            key = _env_lookup(env, "GODADDY_API_KEY")
            secret = _env_lookup(env, "GODADDY_API_SECRET")
            if key and secret:
                return key, secret
            missing = []
            if not key:
                missing.append("GODADDY_API_KEY")
            if not secret:
                missing.append("GODADDY_API_SECRET")
            return (
                f"Missing credentials: {' and '.join(missing)} are not set. "
                f"Add them to your .env file."
            )
        key_var = f"GODADDY_{label.upper()}_API_KEY"
        secret_var = f"GODADDY_{label.upper()}_API_SECRET"
        key = _env_lookup(env, key_var)
        secret = _env_lookup(env, secret_var)
        if key and secret:
            return key, secret
        missing = []
        if not key:
            missing.append(key_var)
        if not secret:
            missing.append(secret_var)
        return (
            f"Missing credentials: {' and '.join(missing)} are not set for "
            f"account '{label}'. Add them to your .env file."
        )

    key = _env_lookup(env, "GODADDY_API_KEY")
    secret = _env_lookup(env, "GODADDY_API_SECRET")
    if key and secret:
        return key, secret
    missing = []
    if not key:
        missing.append("GODADDY_API_KEY")
    if not secret:
        missing.append("GODADDY_API_SECRET")
    return (
        f"Missing credentials: {' and '.join(missing)} are not set. "
        f"Add them to your .env file."
    )


def _path_seg(value: str) -> str:
    """URL-encode a path segment, keeping DNS-common characters readable."""
    return urllib.parse.quote(str(value), safe="@*._-")


def _normalize_type(record_type: str) -> str:
    return str(record_type).strip().upper()


def _display_name(name: str) -> str:
    n = str(name)
    if n == "@":
        return "@ (apex/root)"
    return n


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=False)


def _parse_records_arg(records: Any) -> list[dict[str, Any]] | str:
    """Normalize records to a list of dicts, or return an error message."""
    if records is None:
        return "records is required (list of record objects or a JSON string)"
    if isinstance(records, str):
        text = records.strip()
        if not text:
            return "records is empty"
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            return f"records is not valid JSON: {exc}"
        records = parsed
    if not isinstance(records, list):
        return "records must be a list of record objects"
    out: list[dict[str, Any]] = []
    for i, item in enumerate(records):
        if not isinstance(item, dict):
            return f"records[{i}] must be an object"
        out.append(dict(item))
    return out


def _mask_secrets(text: str, key: str, secret: str) -> str:
    """Never surface raw secret values in error bodies."""
    out = text
    if secret:
        out = out.replace(secret, "***")
    if key and len(key) > 4:
        out = out.replace(key, key[:2] + "***")
    return out


def _read_http_body(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read()
        if isinstance(raw, bytes):
            return raw.decode("utf-8", errors="replace")
        return str(raw or "")
    except Exception:
        return ""


def _godaddy_message(body: str) -> str:
    if not body:
        return ""
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return body.strip()
    if isinstance(parsed, dict):
        parts = []
        for field in ("message", "code", "fields"):
            if field in parsed and parsed[field] not in (None, "", []):
                parts.append(f"{field}={parsed[field]!r}")
        if parts:
            return "; ".join(parts)
        return json.dumps(parsed)
    return str(parsed)


def _map_http_error(
    action: str,
    status: int,
    body: str,
    *,
    key: str = "",
    secret: str = "",
) -> str:
    msg = _mask_secrets(_godaddy_message(body) or body or "(empty body)", key, secret)
    if status in (401, 403):
        return _error(
            action,
            f"authentication failure (HTTP {status}): invalid/expired API key "
            f"or secret, or key not authorized for this domain. "
            f"GoDaddy said: {msg or 'unauthorized'}",
            status_code=status,
            data={"body": msg} if msg else None,
        )
    if status == 404:
        return _error(
            action,
            f"not found (HTTP 404): domain not found in this account, or the "
            f"record/domain path does not exist. GoDaddy said: {msg or 'not found'}",
            status_code=status,
            data={"body": msg} if msg else None,
        )
    if status == 422:
        return _error(
            action,
            f"validation error (HTTP 422): {msg or 'invalid request'}",
            status_code=status,
            data={"body": msg} if msg else None,
        )
    if status == 429:
        return _error(
            action,
            f"rate limited (HTTP 429): GoDaddy throttles requests; retry later. "
            f"GoDaddy said: {msg or 'too many requests'}",
            status_code=status,
            data={"body": msg} if msg else None,
        )
    if status >= 500:
        return _error(
            action,
            f"transient upstream failure (HTTP {status}): {msg or 'server error'}",
            status_code=status,
            data={"body": msg} if msg else None,
        )
    return _error(
        action,
        f"GoDaddy API error (HTTP {status}): {msg or 'request failed'}",
        status_code=status,
        data={"body": msg} if msg else None,
    )


def _request(
    method: str,
    path: str,
    *,
    key: str,
    secret: str,
    body: Any = None,
    dry_run: bool = False,
    action: str = "",
) -> tuple[Any, int] | str:
    """Perform an HTTP call. On dry_run, return a dry-run result string.

    Success → (parsed_json_or_None, status_code).
    Failure → error string (already formatted).
    """
    url = f"{_API_BASE}{path}"
    headers = {
        "Authorization": f"sso-key {key}:{secret}",
        "Accept": "application/json",
    }
    data_bytes: bytes | None = None
    if body is not None:
        data_bytes = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    if dry_run:
        return _result(
            ok=True,
            action=action,
            summary=(
                f"dry_run: would {method.upper()} {url}"
                + (f" with body {json.dumps(body)}" if body is not None else " (no body)")
            ),
            data=None,
            dry_run={
                "method": method.upper(),
                "url": url,
                "headers": {
                    "Authorization": "sso-key ***:***",
                    "Accept": "application/json",
                    **(
                        {"Content-Type": "application/json"}
                        if body is not None
                        else {}
                    ),
                },
                "body": body,
            },
        )

    req = urllib.request.Request(
        url, data=data_bytes, headers=headers, method=method.upper()
    )
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            raw = resp.read()
            if not raw:
                return None, int(status)
            try:
                return json.loads(raw.decode("utf-8")), int(status)
            except json.JSONDecodeError:
                text = raw.decode("utf-8", errors="replace")
                return text, int(status)
    except urllib.error.HTTPError as exc:
        body_text = _read_http_body(exc)
        return _map_http_error(
            action, int(exc.code), body_text, key=key, secret=secret
        )
    except urllib.error.URLError as exc:
        reason = _mask_secrets(str(exc.reason), key, secret)
        return _error(
            action,
            f"network error talking to GoDaddy: {reason}",
        )
    except Exception as exc:  # noqa: BLE001 — tool handlers must not raise
        return _error(
            action,
            f"unexpected error talking to GoDaddy: "
            f"{_mask_secrets(type(exc).__name__ + ': ' + str(exc), key, secret)}",
        )


def _summarize_domains(domains: list[Any], search: str | None = None) -> tuple[list[Any], str]:
    items = domains if isinstance(domains, list) else []
    if search:
        needle = search.lower()
        filtered = []
        for d in items:
            if isinstance(d, dict):
                name = str(d.get("domain") or d.get("fqdn") or "")
            else:
                name = str(d)
            if needle in name.lower():
                filtered.append(d)
        items = filtered
    names = []
    for d in items:
        if isinstance(d, dict):
            names.append(str(d.get("domain") or d.get("fqdn") or "?"))
        else:
            names.append(str(d))
    if not items:
        if search:
            summary = f"0 domains matching {_esc(search)!r}."
        else:
            summary = "0 domains in this GoDaddy account."
    else:
        preview = ", ".join(_esc(n) for n in names[:20])
        more = f" (+{len(names) - 20} more)" if len(names) > 20 else ""
        summary = f"{len(names)} domain(s): {preview}{more}."
    return items, summary


def _summarize_records(records: list[Any], domain: str, search: str | None = None) -> tuple[list[Any], str]:
    items = records if isinstance(records, list) else []
    if search:
        needle = search.lower()
        filtered = []
        for r in items:
            if not isinstance(r, dict):
                continue
            blob = " ".join(
                str(r.get(k, "")) for k in ("type", "name", "data", "priority")
            ).lower()
            if needle in blob:
                filtered.append(r)
        items = filtered

    if not items:
        if search:
            summary = (
                f"{_esc(domain)}: 0 records matching {_esc(search)!r} "
                f"(empty successful result — not an error)."
            )
        else:
            summary = (
                f"{_esc(domain)}: 0 records "
                f"(empty successful result — not an error)."
            )
        return items, summary

    bits = []
    for r in items[:30]:
        if not isinstance(r, dict):
            continue
        rtype = r.get("type", "?")
        name = _display_name(str(r.get("name", "?")))
        data = r.get("data", "")
        ttl = r.get("ttl", "")
        extra = ""
        if r.get("priority") is not None:
            extra += f" prio {r['priority']}"
        bits.append(f"{rtype} {name} -> {data} (ttl {ttl}{extra})")
    more = f" … (+{len(items) - 30} more)" if len(items) > 30 else ""
    summary = f"{_esc(domain)}: {len(items)} record(s). " + "; ".join(bits) + more
    return items, summary


def _require_domain(domain: str | None) -> str | None:
    if domain is None or not str(domain).strip():
        return "domain is required"
    return None


def _act_list_accounts() -> str:
    accounts = _discover_accounts()
    configured = [a for a in accounts if a.get("configured")]
    if not accounts:
        summary = (
            "No GoDaddy credentials found. Set GODADDY_API_KEY and "
            "GODADDY_API_SECRET (or GODADDY_<ACCOUNT>_API_KEY / "
            "GODADDY_<ACCOUNT>_API_SECRET) in your .env file."
        )
    else:
        labels = [a["account_name"] for a in configured]
        summary = (
            f"{len(configured)} configured GoDaddy account(s): "
            f"{', '.join(labels) if labels else '(none fully configured)'}."
        )
    return _result(
        ok=True,
        action="list_accounts",
        summary=summary,
        data={"accounts": accounts},
    )


def _with_creds(
    action: str,
    account_name: str | None,
    environ: dict[str, str] | None,
) -> tuple[str, str] | str:
    creds = _resolve_credentials(account_name, environ)
    if isinstance(creds, str):
        return _error(action, creds)
    return creds


def _godaddy_dns(
    action: str,
    domain: str | None = None,
    type: str | None = None,  # noqa: A002 — matches API / schema name
    name: str | None = None,
    data: str | None = None,
    ttl: int | None = None,
    priority: int | None = None,
    port: int | None = None,
    weight: int | None = None,
    protocol: str | None = None,
    service: str | None = None,
    records: Any = None,
    search: str | None = None,
    account_name: str | None = None,
    dry_run: bool = False,
    environ: dict[str, str] | None = None,
) -> str:
    """Dispatch GoDaddy DNS actions. Returns a JSON (or error:) string."""
    try:
        act = (action or "").strip().lower()
        if act not in _VALID_ACTIONS:
            return _error(
                action or "unknown",
                f"unknown action {action!r}; choose one of: "
                + ", ".join(_VALID_ACTIONS),
            )

        if act == "list_accounts":
            return _act_list_accounts()

        if dry_run and act not in _WRITE_ACTIONS:
            return _error(
                act,
                f"dry_run is only supported on write actions "
                f"({', '.join(sorted(_WRITE_ACTIONS))})",
            )

        creds = _with_creds(act, account_name, environ)
        if isinstance(creds, str):
            return creds
        key, secret = creds

        if act == "list_domains":
            out = _request("GET", "/v1/domains", key=key, secret=secret, action=act)
            if isinstance(out, str):
                return out
            payload, status = out
            items, summary = _summarize_domains(
                payload if isinstance(payload, list) else [], search
            )
            return _result(
                ok=True,
                action=act,
                summary=summary,
                data=items,
                status_code=status,
            )

        if act == "get_domain":
            err = _require_domain(domain)
            if err:
                return _error(act, err)
            d = str(domain).strip()
            out = _request(
                "GET",
                f"/v1/domains/{_path_seg(d)}",
                key=key,
                secret=secret,
                action=act,
            )
            if isinstance(out, str):
                return out
            payload, status = out
            status_label = ""
            if isinstance(payload, dict):
                status_label = str(payload.get("status") or "")
            summary = (
                f"Domain {_esc(d)}"
                + (f" status={_esc(status_label)}" if status_label else "")
                + "."
            )
            return _result(
                ok=True,
                action=act,
                summary=summary,
                data=payload,
                status_code=status,
            )

        if act == "list_records":
            err = _require_domain(domain)
            if err:
                return _error(act, err)
            d = str(domain).strip()
            path = f"/v1/domains/{_path_seg(d)}/records"
            if type:
                rtype = _normalize_type(type)
                path += f"/{_path_seg(rtype)}"
                if name is not None and str(name) != "":
                    path += f"/{_path_seg(str(name))}"
            elif name is not None and str(name) != "":
                return _error(
                    act,
                    "name requires type — pass type when filtering by name",
                )
            out = _request("GET", path, key=key, secret=secret, action=act)
            if isinstance(out, str):
                return out
            payload, status = out
            items, summary = _summarize_records(
                payload if isinstance(payload, list) else [], d, search
            )
            return _result(
                ok=True,
                action=act,
                summary=summary,
                data=items,
                status_code=status,
            )

        if act == "add_record":
            err = _require_domain(domain)
            if err:
                return _error(act, err)
            if not type:
                return _error(act, "type is required for add_record")
            if name is None or str(name) == "":
                return _error(act, "name is required for add_record (use '@' for apex)")
            if data is None or str(data) == "":
                return _error(act, "data is required for add_record")
            rtype = _normalize_type(type)
            record: dict[str, Any] = {
                "type": rtype,
                "name": str(name),
                "data": str(data),
                "ttl": int(ttl) if ttl is not None else _DEFAULT_TTL,
            }
            if priority is not None:
                record["priority"] = int(priority)
            if port is not None:
                record["port"] = int(port)
            if weight is not None:
                record["weight"] = int(weight)
            if protocol is not None and str(protocol) != "":
                record["protocol"] = str(protocol)
            if service is not None and str(service) != "":
                record["service"] = str(service)
            body = [record]
            d = str(domain).strip()
            path = f"/v1/domains/{_path_seg(d)}/records"
            out = _request(
                "PATCH",
                path,
                key=key,
                secret=secret,
                body=body,
                dry_run=bool(dry_run),
                action=act,
            )
            if isinstance(out, str):
                return out
            _payload, status = out
            summary = (
                f"Added {rtype} record {_esc(_display_name(str(name)))} on "
                f"{_esc(d)} -> {_esc(data)} (ttl {record['ttl']}). "
                f"HTTP {status}."
            )
            return _result(
                ok=True,
                action=act,
                summary=summary,
                data={"submitted": body, "response": _payload},
                status_code=status,
            )

        if act == "replace_records":
            err = _require_domain(domain)
            if err:
                return _error(act, err)
            if not type:
                return _error(act, "type is required for replace_records")
            if name is None or str(name) == "":
                return _error(
                    act, "name is required for replace_records (use '@' for apex)"
                )
            parsed = _parse_records_arg(records)
            if isinstance(parsed, str):
                return _error(act, parsed)
            rtype = _normalize_type(type)
            # Ensure each record has sensible defaults; do not invent type/name
            # into the body beyond what GoDaddy expects for PUT type/name.
            normalized: list[dict[str, Any]] = []
            for item in parsed:
                rec = {k: v for k, v in item.items() if v is not None}
                if "ttl" not in rec:
                    rec["ttl"] = _DEFAULT_TTL
                if "data" not in rec:
                    return _error(act, "each record in records must include 'data'")
                normalized.append(rec)
            d = str(domain).strip()
            path = (
                f"/v1/domains/{_path_seg(d)}/records/"
                f"{_path_seg(rtype)}/{_path_seg(str(name))}"
            )
            out = _request(
                "PUT",
                path,
                key=key,
                secret=secret,
                body=normalized,
                dry_run=bool(dry_run),
                action=act,
            )
            if isinstance(out, str):
                return out
            _payload, status = out
            summary = (
                f"Replaced ALL {rtype} records named {_esc(_display_name(str(name)))} "
                f"on {_esc(d)} with {len(normalized)} record(s). "
                f"This replaces the entire type+name set. HTTP {status}."
            )
            return _result(
                ok=True,
                action=act,
                summary=summary,
                data={"submitted": normalized, "response": _payload},
                status_code=status,
            )

        if act == "replace_records_by_type":
            err = _require_domain(domain)
            if err:
                return _error(act, err)
            if not type:
                return _error(act, "type is required for replace_records_by_type")
            parsed = _parse_records_arg(records)
            if isinstance(parsed, str):
                return _error(act, parsed)
            rtype = _normalize_type(type)
            normalized = []
            for item in parsed:
                rec = {k: v for k, v in item.items() if v is not None}
                if "ttl" not in rec:
                    rec["ttl"] = _DEFAULT_TTL
                if "data" not in rec:
                    return _error(act, "each record in records must include 'data'")
                if "name" not in rec:
                    return _error(
                        act,
                        "each record in records must include 'name' when replacing by type",
                    )
                normalized.append(rec)
            d = str(domain).strip()
            path = f"/v1/domains/{_path_seg(d)}/records/{_path_seg(rtype)}"
            out = _request(
                "PUT",
                path,
                key=key,
                secret=secret,
                body=normalized,
                dry_run=bool(dry_run),
                action=act,
            )
            if isinstance(out, str):
                return out
            _payload, status = out
            summary = (
                f"Replaced ALL {rtype} records on {_esc(d)} with "
                f"{len(normalized)} record(s). HTTP {status}."
            )
            return _result(
                ok=True,
                action=act,
                summary=summary,
                data={"submitted": normalized, "response": _payload},
                status_code=status,
            )

        if act == "replace_all_records":
            err = _require_domain(domain)
            if err:
                return _error(act, err)
            parsed = _parse_records_arg(records)
            if isinstance(parsed, str):
                return _error(act, parsed)
            normalized = []
            for item in parsed:
                rec = {k: v for k, v in item.items() if v is not None}
                if "ttl" not in rec:
                    rec["ttl"] = _DEFAULT_TTL
                for need in ("type", "name", "data"):
                    if need not in rec:
                        return _error(
                            act,
                            f"each record in records must include '{need}' "
                            f"when replacing the entire zone",
                        )
                rec["type"] = _normalize_type(str(rec["type"]))
                normalized.append(rec)
            d = str(domain).strip()
            path = f"/v1/domains/{_path_seg(d)}/records"
            out = _request(
                "PUT",
                path,
                key=key,
                secret=secret,
                body=normalized,
                dry_run=bool(dry_run),
                action=act,
            )
            if isinstance(out, str):
                return out
            _payload, status = out
            summary = (
                f"Replaced ALL DNS records on {_esc(d)} with "
                f"{len(normalized)} record(s). HTTP {status}."
            )
            return _result(
                ok=True,
                action=act,
                summary=summary,
                data={"submitted": normalized, "response": _payload},
                status_code=status,
            )

        if act == "delete_record":
            err = _require_domain(domain)
            if err:
                return _error(act, err)
            if not type:
                return _error(act, "type is required for delete_record")
            if name is None or str(name) == "":
                return _error(
                    act, "name is required for delete_record (use '@' for apex)"
                )
            rtype = _normalize_type(type)
            d = str(domain).strip()
            path = (
                f"/v1/domains/{_path_seg(d)}/records/"
                f"{_path_seg(rtype)}/{_path_seg(str(name))}"
            )
            out = _request(
                "DELETE",
                path,
                key=key,
                secret=secret,
                dry_run=bool(dry_run),
                action=act,
            )
            if isinstance(out, str):
                return out
            _payload, status = out
            summary = (
                f"Deleted {rtype} record(s) named {_esc(_display_name(str(name)))} "
                f"on {_esc(d)}. HTTP {status}."
            )
            return _result(
                ok=True,
                action=act,
                summary=summary,
                data={"response": _payload},
                status_code=status,
            )

        return _error(act, f"unhandled action {act!r}")
    except Exception as exc:  # noqa: BLE001
        return _error(
            action or "godaddy_dns",
            f"unexpected error: {type(exc).__name__}: {exc}",
        )


register(
    Tool(
        name="godaddy_dns",
        description=(
            "Manage DNS records for domains hosted at GoDaddy via GoDaddy's "
            "official Domains API v1 (base https://api.godaddy.com), authenticated "
            "ONLY with an API key/secret from environment variables. Use this for "
            "anything about the user's GoDaddy DNS: listing domains in the account, "
            "reading a domain's DNS records, adding/updating/replacing records "
            "(A, AAAA, CNAME, TXT, MX, NS, SRV, CAA...), or deleting records. "
            "Never uses browser session cookies. If credentials are missing it "
            "returns a clear error naming the exact env vars to set. "
            "Actions: list_accounts, list_domains, get_domain, list_records, "
            "add_record, replace_records, replace_records_by_type, "
            "replace_all_records, delete_record. "
            "Credentials: GODADDY_API_KEY + GODADDY_API_SECRET, or "
            "account_name → GODADDY_<ACCOUNT>_API_KEY/_API_SECRET. "
            "name='@' means the apex/root. Write actions support dry_run=true."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(_VALID_ACTIONS),
                    "description": (
                        "Operation to perform. list_accounts inventories configured "
                        "credential pairs from the environment. list_domains lists "
                        "domains (optional search filter). get_domain fetches one "
                        "domain. list_records reads DNS (optional type/name/search). "
                        "add_record PATCHes a new record. replace_records PUTs the "
                        "full set for type+name. replace_records_by_type / "
                        "replace_all_records replace broader sets. delete_record "
                        "removes type+name."
                    ),
                },
                "domain": {
                    "type": "string",
                    "description": "Domain name, e.g. doitaanya.com.",
                },
                "type": {
                    "type": "string",
                    "description": (
                        "DNS record type (A, AAAA, CNAME, TXT, MX, NS, SRV, CAA…). "
                        "Case-insensitive; uppercased before use."
                    ),
                },
                "name": {
                    "type": "string",
                    "description": (
                        "Record host name relative to the domain. Use '@' for the "
                        "apex/root (GoDaddy convention). Examples: 'api', 'www', "
                        "'_acme-challenge'."
                    ),
                },
                "data": {
                    "type": "string",
                    "description": (
                        "Record value (IP for A/AAAA, hostname for CNAME, text for "
                        "TXT, mail host for MX, etc.)."
                    ),
                },
                "ttl": {
                    "type": "integer",
                    "description": "TTL in seconds (default 600; GoDaddy minimum is 600).",
                },
                "priority": {
                    "type": "integer",
                    "description": "MX/SRV priority — only sent when provided.",
                },
                "port": {
                    "type": "integer",
                    "description": "SRV port — only sent when provided.",
                },
                "weight": {
                    "type": "integer",
                    "description": "SRV weight — only sent when provided.",
                },
                "protocol": {
                    "type": "string",
                    "description": "SRV protocol (e.g. _tcp) — only sent when provided.",
                },
                "service": {
                    "type": "string",
                    "description": "SRV service (e.g. _sip) — only sent when provided.",
                },
                "records": {
                    "description": (
                        "For replace_* actions: list of record objects "
                        '(e.g. [{"data":"1.2.3.4","ttl":600}]) or a JSON string '
                        "of that list."
                    ),
                },
                "search": {
                    "type": "string",
                    "description": (
                        "Optional client-side substring filter for list_domains "
                        "(domain name) or list_records (type/name/data)."
                    ),
                },
                "account_name": {
                    "type": "string",
                    "description": (
                        "Optional named account. Reads GODADDY_<ACCOUNT>_API_KEY and "
                        "GODADDY_<ACCOUNT>_API_SECRET. Use 'default' for the "
                        "unprefixed pair. If set and prefixed vars are missing, "
                        "errors without falling back."
                    ),
                },
                "dry_run": {
                    "type": "boolean",
                    "description": (
                        "If true on a write action, return the exact method + URL + "
                        "JSON body that would be sent without calling the API."
                    ),
                },
            },
            "required": ["action"],
        },
        handler=_godaddy_dns,
    )
)
