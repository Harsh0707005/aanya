"""Save and replay Acme Reports storefront samples.

Mechanical half of a brand-recon pass: issue one captured request (through the
automation browser's live page, or over plain HTTP), write the trimmed body,
response headers, and a gzipped raw copy under docs/brands/samples/<slug>/,
scaffold the recon doc from _TEMPLATE.md, or list what is already there.

Never edits source, the database, or the brand registry. Request-header
*values* (cookies, tokens) are not written; the headers file records names
only, and secret response-header values are redacted.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .base import Tool
from .registry import register

_DEFAULT_REPO = "/Users/harshmaster/Desktop/Projects/Acme Reports"
_DEFAULT_CDP = "http://localhost:9222"
# A current desktop Chrome UA. Plain HTTP is the probe that answers "does this
# endpoint actually need a browser?" — Python-urllib's default UA gets blocked
# for the wrong reason, so the probe has to look like a normal browser.
_DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_ACTIONS = ("fetch", "replay", "save_text", "scaffold", "list")
_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD")
_MODES = ("browser", "plain")
_KINDS = ("brand", "retailer")
_BODY_EXTS = (".json", ".html", ".txt")
_HTML_TRIM = 200 * 1024
_ARRAY_KEEP = 3
_ARRAY_LARGE = 8
_PREVIEW = 300
_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,180}$")
_SECRET_HEADER = re.compile(
    r"(cookie|authorization|api[-_]?key|csrf|x-auth|proxy-authorization|token|secret|session)",
    re.I,
)
_BOT_MARKERS = (
    "bot",
    "captcha",
    "akamai",
    "cloudflare",
    "just a moment",
    "access denied",
    "pxf",
    "incident id",
    "interstitial",
)
# Headers fetch() rejects or that would override the page's own browser identity.
_FORBIDDEN_BROWSER_HEADERS = {
    "accept-charset",
    "accept-encoding",
    "connection",
    "content-length",
    "cookie",
    "cookie2",
    "date",
    "dnt",
    "expect",
    "host",
    "keep-alive",
    "origin",
    "referer",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "user-agent",
    "via",
}
_SECRET_QUERY = {"key", "api_key", "apikey", "access_token", "auth", "sig", "signature"}
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# Injected into an already-open page via Runtime.evaluate. fetch() does not
# change the page URL — there is deliberately no navigation here.
_BROWSER_FETCH_JS = """
(async () => {
  const spec = __SPEC__;
  const opts = {
    method: spec.method,
    credentials: "include",
    redirect: "follow",
    headers: spec.headers || {},
  };
  if (spec.body != null && spec.method !== "GET" && spec.method !== "HEAD") {
    opts.body = spec.body;
  }
  const timer = setTimeout(() => {}, 0);
  clearTimeout(timer);
  const ctrl = new AbortController();
  const killer = setTimeout(() => ctrl.abort(), spec.timeoutMs);
  opts.signal = ctrl.signal;
  try {
    const res = await fetch(spec.url, opts);
    const buf = await res.arrayBuffer();
    const bytes = new Uint8Array(buf);
    let binary = "";
    const step = 8192;
    for (let i = 0; i < bytes.length; i += step) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + step));
    }
    const hdrs = {};
    res.headers.forEach((v, k) => { hdrs[k] = v; });
    return { status: res.status, url: res.url, headers: hdrs, body_b64: btoa(binary) };
  } finally {
    clearTimeout(killer);
  }
})()
""".strip()


class _ToolError(Exception):
    pass


class _Fetched:
    """One HTTP result, from either the browser page or plain urllib."""

    def __init__(self, status: int, headers: dict, body: bytes, final_url: str):
        self.status = int(status)
        self.headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        self.body = body if isinstance(body, (bytes, bytearray)) else str(body).encode("utf-8")
        self.body = bytes(self.body)
        self.final_url = final_url or ""


def _fail(message: str) -> None:
    raise _ToolError(message if message.startswith("error:") else f"error: {message}")


def _as_bool(value, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return bool(value)


def _safe_component(value: str, label: str) -> str:
    text = (value or "").strip()
    if not _SAFE.fullmatch(text):
        _fail(
            f"{label} must be a safe filename token (letters, digits, '.', '_', '-'); got {value!r}"
        )
    return text


def _cdp_base() -> str:
    raw = os.environ.get("AANYA_BROWSER_CDP", "").strip()
    return (raw or _DEFAULT_CDP).rstrip("/")


def _browser_reachable(timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(f"{_cdp_base()}/json/version", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _origin(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not parts.scheme or not host:
        _fail(f"url must be an absolute http(s) URL; got {url!r}")
    port = parts.port
    default = (parts.scheme == "https" and port in (None, 443)) or (
        parts.scheme == "http" and port in (None, 80)
    )
    if default:
        return f"{parts.scheme}://{host}"
    return f"{parts.scheme}://{host}:{port}"


def _check_url(url: str) -> str:
    text = (url or "").strip()
    parts = urlsplit(text)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        _fail(f"url must be an absolute http(s) URL; got {url!r}")
    return text


def _redact_url(url: str) -> str:
    """Drop secret query values before a URL is written to disk or the report."""
    parts = urlsplit(url)
    if not parts.query:
        return url
    kept = []
    for pair in parts.query.split("&"):
        name, _, _value = pair.partition("=")
        if _SECRET_HEADER.search(name) or name.lower() in _SECRET_QUERY:
            kept.append(f"{name}=[redacted]")
        else:
            kept.append(pair)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "&".join(kept), parts.fragment))


def _secret_values(headers: dict[str, str]) -> list[str]:
    found: list[str] = []
    for key, value in headers.items():
        if not value or not _SECRET_HEADER.search(str(key)):
            continue
        if len(value) >= 8:
            found.append(value)
        if value.lower().startswith("bearer "):
            token = value.split(None, 1)[1]
            if len(token) >= 8:
                found.append(token)
    found.sort(key=len, reverse=True)
    return found


def _scrub_text(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, "[redacted]")
    return text


def _scrub_bytes(raw: bytes, secrets: list[str]) -> bytes:
    for secret in secrets:
        raw = raw.replace(secret.encode("utf-8", "replace"), b"[redacted]")
    return raw


def _flatten_headers(message) -> dict[str, str]:
    out: dict[str, str] = {}
    if message is None:
        return out
    for key, value in message.items():
        name = str(key).lower()
        if name in out:
            out[name] = out[name] + ", " + str(value)
        else:
            out[name] = str(value)
    return out


def _content_type(headers: dict[str, str]) -> str:
    raw = headers.get("content-type", "")
    return raw.split(";", 1)[0].strip().lower()


def _parse_json(raw: bytes):
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def _extension(ctype: str, raw: bytes) -> str:
    if "html" in ctype:
        return ".html"
    parsed = _parse_json(raw)
    if "json" in ctype:
        return ".json" if parsed is not None else ".txt"
    if parsed is not None and ctype in {"", "text/plain", "application/octet-stream"}:
        return ".json"
    head = raw.lstrip()[:64].lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
        return ".html"
    return ".txt"


def _trim_json(value):
    """Pretty-printable value plus a `_trimmed` count for any large array."""
    trimmed: dict[str, int] = {}

    def walk(node, path: str):
        if isinstance(node, list):
            if len(node) > _ARRAY_LARGE:
                trimmed[path] = len(node)
                return [walk(item, f"{path}[{i}]") for i, item in enumerate(node[:_ARRAY_KEEP])]
            return [walk(item, f"{path}[{i}]") for i, item in enumerate(node)]
        if isinstance(node, dict):
            return {key: walk(child, f"{path}.{key}") for key, child in node.items()}
        return node

    out = walk(value, "$")
    if not trimmed:
        return out
    if isinstance(out, list):
        return {"items": out, "_trimmed": trimmed}
    if isinstance(out, dict):
        merged = dict(out)
        previous = merged.get("_trimmed")
        if isinstance(previous, dict):
            merged["_trimmed"] = {**previous, **trimmed}
        else:
            merged["_trimmed"] = trimmed
        return merged
    return {"value": out, "_trimmed": trimmed}


def _render_body(raw: bytes, ext: str, trim: bool) -> str:
    if ext == ".json":
        parsed = _parse_json(raw)
        if parsed is None:
            text = raw.decode("utf-8", "replace")
        else:
            rendered = _trim_json(parsed) if trim else parsed
            text = json.dumps(rendered, indent=2, ensure_ascii=False)
    else:
        text = raw.decode("utf-8", "replace")
        if trim and len(text) > _HTML_TRIM:
            extra = len(text) - _HTML_TRIM
            text = text[:_HTML_TRIM] + f"\n... [trimmed, {extra} more characters]"
    if not text.endswith("\n"):
        text += "\n"
    return text


def _belongs(filename: str, stem: str) -> bool:
    if filename == f"{stem}.headers":
        return True
    for ext in _BODY_EXTS:
        if filename in {f"{stem}{ext}", f"{stem}.raw{ext}.gz"}:
            return True
    return False


def _stem_taken(directory: Path, stem: str) -> bool:
    if not directory.is_dir():
        return False
    return any(p.is_file() and _belongs(p.name, stem) for p in directory.iterdir())


def _clear_stem(directory: Path, stem: str) -> None:
    if not directory.is_dir():
        return
    for path in directory.iterdir():
        if path.is_file() and _belongs(path.name, stem):
            path.unlink()


def _free_stem(directory: Path, name: str, force: bool) -> tuple[str, bool]:
    if force or not _stem_taken(directory, name):
        if force:
            _clear_stem(directory, name)
        return name, False
    n = 2
    while _stem_taken(directory, f"{name}-{n}"):
        n += 1
        if n > 50:
            _fail(f"too many existing samples named {name}")
    return f"{name}-{n}", True


def _bot_hits(text: str) -> list[str]:
    lowered = text.lower()
    return [marker for marker in _BOT_MARKERS if marker in lowered]


def _headers_file(
    status: int,
    resp_headers: dict[str, str],
    method: str,
    url: str,
    request_names: list[str],
    secrets: list[str],
) -> str:
    lines = [f"HTTP {status}"]
    for key in sorted(resp_headers):
        value = "[redacted]" if _SECRET_HEADER.search(key) else resp_headers[key]
        lines.append(f"{key}: {value}")
    lines.append("")
    lines.append(f"REQUEST {method} {_redact_url(url)}")
    lines.append("request-header-names: " + ", ".join(sorted(request_names)))
    return _scrub_text("\n".join(lines) + "\n", secrets)


def _append_log(directory: Path, mode: str, method: str, url: str, status: int, nbytes: int, filename: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"{stamp} {mode} {method} {_redact_url(url)} {status} {nbytes} {filename}\n"
    with (directory / "REQUESTS.txt").open("a", encoding="utf-8") as handle:
        handle.write(line)


def _coerce_headers(headers) -> dict[str, str]:
    if headers is None:
        return {}
    if isinstance(headers, str):
        try:
            headers = json.loads(headers)
        except json.JSONDecodeError as exc:
            _fail(f"headers must be an object; {exc}")
    if not isinstance(headers, dict):
        _fail("headers must be an object of string values")
    out: dict[str, str] = {}
    for key, value in headers.items():
        if value is None:
            continue
        out[str(key)] = value if isinstance(value, str) else json.dumps(value)
    return out


def _coerce_body(body) -> str | None:
    if body is None:
        return None
    if isinstance(body, (dict, list)):
        return json.dumps(body)
    if isinstance(body, str):
        return body
    _fail("body must be a string")
    return None


def _coerce_timeout(timeout) -> float:
    try:
        value = float(timeout)
    except (TypeError, ValueError):
        _fail("timeout must be a number of seconds")
    if not (0 < value <= 600):
        _fail("timeout must be between 1 and 600 seconds")
    return value


def _fetch_plain(url: str, method: str, headers: dict, body: str | None, timeout: float) -> _Fetched:
    data = None
    if body is not None and method not in {"GET", "HEAD"}:
        data = body.encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=dict(headers), method=method)
    try:
        with _NO_PROXY.open(request, timeout=timeout) as resp:
            return _Fetched(
                getattr(resp, "status", None) or resp.getcode(),
                _flatten_headers(resp.headers),
                resp.read(),
                resp.geturl(),
            )
    except urllib.error.HTTPError as err:
        final = getattr(err, "url", None) or url
        payload = err.read() if err.fp is not None else b""
        err.close()
        return _Fetched(err.code, _flatten_headers(err.headers), payload, final)
    except TimeoutError:
        _fail(f"plain HTTP timed out after {timeout:.0f}s: {_redact_url(url)}")
    except urllib.error.URLError as err:
        reason = getattr(err, "reason", err)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
            _fail(f"plain HTTP timed out after {timeout:.0f}s: {_redact_url(url)}")
        _fail(f"plain HTTP request failed: {reason}")
    return _Fetched(0, {}, b"", url)


def _page_targets() -> list[dict]:
    try:
        with urllib.request.urlopen(f"{_cdp_base()}/json", timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        _fail(f"could not list automation-browser tabs at {_cdp_base()}/json: {exc}")
    pages = []
    for target in data if isinstance(data, list) else []:
        if target.get("type") != "page":
            continue
        page_url = target.get("url") or ""
        if not page_url.startswith("http"):
            continue
        if not target.get("webSocketDebuggerUrl"):
            continue
        pages.append(target)
    return pages


def _browser_expression(url: str, method: str, headers: dict, body: str | None, timeout: float) -> str:
    spec = {
        "url": url,
        "method": method,
        "headers": headers,
        "body": body,
        "timeoutMs": int(timeout * 1000),
    }
    return _BROWSER_FETCH_JS.replace("__SPEC__", json.dumps(spec))


async def _cdp_eval(ws_url: str, expression: str, timeout: float) -> dict:
    try:
        import websockets
    except Exception as exc:
        _fail(f"websockets is required for browser mode: {exc}")
    try:
        async with websockets.connect(
            ws_url, max_size=64 * 1024 * 1024, open_timeout=min(15.0, timeout)
        ) as ws:
            await ws.send(json.dumps({
                "id": 1,
                "method": "Runtime.evaluate",
                "params": {
                    "expression": expression,
                    "awaitPromise": True,
                    "returnByValue": True,
                },
            }))
            deadline = time.monotonic() + timeout + 5
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _fail(f"browser fetch timed out after {timeout:.0f}s")
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                except asyncio.TimeoutError:
                    _fail(f"browser fetch timed out after {timeout:.0f}s")
                message = json.loads(raw)
                if message.get("id") != 1:
                    continue
                if "error" in message:
                    _fail(f"browser fetch failed: {message['error']}")
                result = message.get("result") or {}
                details = result.get("exceptionDetails")
                if details:
                    exc = details.get("exception") or {}
                    desc = exc.get("description") or details.get("text") or str(details)
                    _fail(f"browser fetch failed: {desc}")
                value = (result.get("result") or {}).get("value")
                if not isinstance(value, dict):
                    _fail("browser fetch returned no result")
                return value
    except _ToolError:
        raise
    except Exception as exc:
        _fail(f"could not attach to the automation-browser tab: {exc}")


def _run_async(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box: dict = {}

    def _thread():
        try:
            box["value"] = asyncio.run(coro)
        except Exception as exc:
            box["error"] = exc

    import threading

    thread = threading.Thread(target=_thread, daemon=True)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _fetch_browser(url: str, method: str, headers: dict, body: str | None, timeout: float) -> _Fetched:
    if not _browser_reachable():
        _fail(
            f"automation browser is not reachable at {_cdp_base()} "
            f"(expected {_DEFAULT_CDP}). Call browser_connect to start or connect it. "
            "Not falling back to plain HTTP."
        )
    origin = _origin(url)
    match = None
    for target in _page_targets():
        try:
            if _origin(target.get("url") or "") == origin:
                match = target
                break
        except _ToolError:
            continue
    if match is None:
        _fail(
            f"no automation-browser tab is open on {origin}. "
            "This tool will not navigate away from the current page. "
            f"Open {origin} in the automation browser first, then retry. "
            "If the browser itself is down, call browser_connect."
        )
    sent = {k: v for k, v in headers.items() if k.lower() not in _FORBIDDEN_BROWSER_HEADERS}
    expression = _browser_expression(url, method, sent, body, timeout)
    value = _run_async(_cdp_eval(match["webSocketDebuggerUrl"], expression, timeout))
    try:
        raw = base64.b64decode(value.get("body_b64") or "")
    except Exception as exc:
        _fail(f"browser fetch returned an unreadable body: {exc}")
    resp_headers = value.get("headers") or {}
    if not isinstance(resp_headers, dict):
        resp_headers = {}
    return _Fetched(int(value.get("status") or 0), resp_headers, raw, value.get("url") or url)


def _sample_dir(root: Path, slug: str) -> Path:
    return root / "docs" / "brands" / "samples" / slug


def _title_from_slug(slug: str) -> str:
    return slug.replace("-", " ").replace("_", " ").title()


def _write_sample(
    *,
    action: str,
    mode: str,
    root: Path,
    slug: str,
    name: str,
    method: str,
    url: str,
    fetched: _Fetched | None,
    raw: bytes,
    req_headers: dict[str, str],
    trim: bool,
    gzip_raw: bool,
    force: bool,
    log: bool,
) -> str:
    directory = _sample_dir(root, slug)
    directory.mkdir(parents=True, exist_ok=True)
    if fetched is not None:
        resp_headers = fetched.headers
        ctype = _content_type(resp_headers)
    else:
        resp_headers = {}
        ctype = _content_type({key.lower(): value for key, value in req_headers.items()})
    ext = _extension(ctype, raw)
    stem, renamed = _free_stem(directory, name, force)
    secrets = _secret_values(req_headers)
    secrets.extend(_secret_values(resp_headers))
    # Longest first so a full token is removed before a shorter slice of it.
    secrets = sorted(set(secrets), key=len, reverse=True)
    stored_raw = _scrub_bytes(raw, secrets)
    text = _scrub_text(_render_body(stored_raw, ext, trim), secrets)
    body_path = directory / f"{stem}{ext}"
    body_path.write_text(text, encoding="utf-8")
    status = fetched.status if fetched is not None else 0
    final_url = (fetched.final_url if fetched is not None else "") or url
    headers_path = directory / f"{stem}.headers"
    if fetched is not None:
        headers_path.write_text(
            _headers_file(status, resp_headers, method, url, list(req_headers), secrets),
            encoding="utf-8",
        )
    raw_path = directory / f"{stem}.raw{ext}.gz"
    if gzip_raw:
        # Gzip of the response bytes (secrets substituted). Trim never applies here.
        raw_path.write_bytes(gzip.compress(stored_raw))
    if log and fetched is not None:
        _append_log(directory, mode, method, url, status, len(raw), body_path.name)

    shown_url = _redact_url(final_url or url)
    lines = [f"action: {action}", f"mode: {mode}"]
    if fetched is not None:
        lines.extend([
            f"url: {shown_url}",
            f"status: {status}",
            f"content-type: {ctype or '(none)'}",
        ])
    lines.extend([
        f"bytes: {len(raw)}",
        f"body: {body_path.resolve()}",
        f"headers: {headers_path.resolve() if fetched is not None else '(none)'}",
        f"raw: {raw_path.resolve() if gzip_raw else '(not written)'}",
    ])
    if renamed:
        lines.append(f"note: {name}{ext} already existed; wrote {stem}{ext} instead")
    if mode == "plain":
        if status >= 400:
            lines.append(f"plain HTTP: BLOCKED (HTTP {status})")
        else:
            lines.append("plain HTTP: OK")
        hits = _bot_hits(stored_raw.decode("utf-8", "replace"))
        if hits:
            lines.append("bot page: yes (" + ", ".join(hits) + ")")
        else:
            lines.append("bot page: no")
    preview = text[:_PREVIEW].replace("\n", " ")
    lines.append(f"preview: {preview}")
    return "\n".join(lines) + "\n"


def _capture(action: str, mode: str, url: str, method: str, headers: dict, body: str | None, timeout: float, **rest) -> str:
    ignored = ""
    if body and method in {"GET", "HEAD"}:
        ignored = "note: request body ignored for GET/HEAD\n"
        body = None
    if mode == "browser":
        # Browser identity comes from the page. Do not inject a plain-HTTP UA.
        sent = {k: v for k, v in headers.items() if k.lower() != "user-agent"}
        fetched = _fetch_browser(url, method, sent, body, timeout)
    elif mode == "plain":
        fetched = _fetch_plain(url, method, headers, body, timeout)
    else:
        _fail(f"mode must be one of {', '.join(_MODES)}; got {mode!r}")
    report = _write_sample(
        action=action,
        mode=mode,
        fetched=fetched,
        raw=fetched.body,
        method=method,
        url=url,
        req_headers=headers,
        **rest,
    )
    return ignored + report


def _save_text(**rest) -> str:
    raw = (rest.pop("text_body") or "").encode("utf-8")
    headers = rest.pop("req_headers")
    # No HTTP exchange — don't invent a status line. Content-Type on `headers`
    # still selects .json/.html/.txt. REQUESTS.txt is only for issued calls.
    return _write_sample(
        action="save_text",
        mode="save_text",
        fetched=None,
        raw=raw,
        method="SAVE",
        url="",
        req_headers=headers,
        log=False,
        **rest,
    )


def _rewrite_template(text: str, title: str, kind: str | None, notes: str | None) -> str:
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.startswith("# "):
            lines[index] = f"# {title} \u2014 reverse-engineering notes\n"
            break
    rewritten = "".join(lines)
    rewritten = re.sub(
        r"^Status:.*$",
        "Status: **recon in progress**",
        rewritten,
        count=1,
        flags=re.M,
    )
    if kind:
        rewritten = re.sub(
            r"^Storefront kind:.*$",
            f"Storefront kind: `{kind}`",
            rewritten,
            count=1,
            flags=re.M,
        )
    if notes and notes.strip():
        out = rewritten.splitlines(keepends=True)
        insert_at = 0
        for index, line in enumerate(out):
            if line.startswith("Storefront kind:"):
                insert_at = index + 1
                break
        block = notes.strip() + "\n"
        if insert_at < len(out) and out[insert_at].strip():
            block = "\n" + block + "\n"
        else:
            block = "\n" + block
        out.insert(insert_at, block)
        rewritten = "".join(out)
    return rewritten


def _scaffold(root: Path, slug: str, title: str | None, kind: str | None, notes: str | None, force: bool) -> str:
    brands = root / "docs" / "brands"
    template = brands / "_TEMPLATE.md"
    if not template.is_file():
        _fail(f"template not found: {template}")
    if kind is not None:
        kind = str(kind).strip().lower()
        if kind not in _KINDS:
            _fail(f"kind must be one of {', '.join(_KINDS)}; got {kind!r}")
    heading = (title or "").strip() or _title_from_slug(slug)
    dest = brands / f"{slug}.md"
    if dest.exists() and not force:
        return (
            f"action: scaffold\n"
            f"slug: {slug}\n"
            f"doc already exists (not overwritten): {dest.resolve()}\n"
            f"pass force=true to overwrite\n"
        )
    dest.write_text(
        _rewrite_template(template.read_text(encoding="utf-8"), heading, kind, notes),
        encoding="utf-8",
    )
    kind_shown = kind or "(unchanged)"
    return (
        f"action: scaffold\n"
        f"slug: {slug}\n"
        f"kind: {kind_shown}\n"
        f"title: {heading}\n"
        f"doc: {dest.resolve()}\n"
    )


def _list(root: Path, slug: str) -> str:
    directory = _sample_dir(root, slug)
    if not directory.is_dir():
        return (
            f"action: list\n"
            f"slug: {slug}\n"
            f"no samples yet: directory does not exist: {directory}\n"
            f"count: 0\n"
        )
    files = sorted(p for p in directory.iterdir() if p.is_file())
    lines = [
        "action: list",
        f"slug: {slug}",
        f"dir: {directory.resolve()}",
        f"count: {len(files)}",
    ]
    if not files:
        lines.append("no sample files in this directory yet")
    for path in files:
        lines.append(f"- {path.name} ({path.stat().st_size} bytes)")
    return "\n".join(lines) + "\n"


def _repo(repo_root: str, must_exist: bool) -> Path:
    root = Path(repo_root or _DEFAULT_REPO).expanduser()
    if must_exist and not root.is_dir():
        _fail(f"repo_root is not a directory: {root}")
    return root


def _run(
    action: str,
    slug: str,
    repo_root: str,
    url: str | None,
    method: str,
    name: str | None,
    headers,
    body,
    mode: str,
    trim: bool,
    gzip_raw: bool,
    user_agent: str | None,
    timeout,
    title: str | None,
    kind: str | None,
    notes: str | None,
    force: bool,
) -> str:
    action = (action or "").strip().lower()
    if action not in _ACTIONS:
        _fail(f"action must be one of {', '.join(_ACTIONS)}; got {action!r}")
    slug_text = _safe_component(str(slug).strip().lower(), "slug")
    if action == "list":
        return _list(_repo(repo_root, must_exist=False), slug_text)

    root = _repo(repo_root, must_exist=True)
    if action == "scaffold":
        return _scaffold(root, slug_text, title, kind, notes, force)

    sample_name = _safe_component(str(name or "").strip(), "name")
    if sample_name.upper() == "REQUESTS":
        _fail("name 'REQUESTS' is reserved for the sample log")
    req_headers = _coerce_headers(headers)
    text_body = _coerce_body(body)
    seconds = _coerce_timeout(timeout if timeout is not None else 60)
    common = dict(
        root=root,
        slug=slug_text,
        name=sample_name,
        trim=trim,
        gzip_raw=gzip_raw,
        force=force,
    )
    if action == "save_text":
        if text_body is None:
            _fail("body is required for save_text")
        return _save_text(text_body=text_body, req_headers=req_headers, **common)

    target = _check_url(url or "")
    verb = (method or "GET").strip().upper()
    if verb not in _METHODS:
        _fail(f"method must be one of {', '.join(_METHODS)}; got {method!r}")
    which = (mode or "browser").strip().lower()
    if which not in _MODES:
        _fail(f"mode must be one of {', '.join(_MODES)}; got {mode!r}")
    if which == "plain":
        ua = (user_agent or "").strip() or _DEFAULT_UA
        req_headers = {k: v for k, v in req_headers.items() if k.lower() != "user-agent"}
        req_headers["User-Agent"] = ua
    return _capture(
        action=action,
        mode=which,
        url=target,
        method=verb,
        headers=req_headers,
        body=text_body,
        timeout=seconds,
        log=True,
        **common,
    )


def _recon_sampler(
    action: str,
    slug: str,
    repo_root: str = _DEFAULT_REPO,
    url: str | None = None,
    method: str = "GET",
    name: str | None = None,
    headers: dict | None = None,
    body: str | None = None,
    mode: str = "browser",
    trim: bool = True,
    gzip_raw: bool = True,
    user_agent: str | None = None,
    timeout: int = 60,
    title: str | None = None,
    kind: str | None = None,
    notes: str | None = None,
    force: bool = False,
) -> str:
    try:
        return _run(
            action=action,
            slug=slug,
            repo_root=repo_root,
            url=url,
            method=method,
            name=name,
            headers=headers,
            body=body,
            mode=mode,
            trim=_as_bool(trim, True),
            gzip_raw=_as_bool(gzip_raw, True),
            user_agent=user_agent,
            timeout=timeout,
            title=title,
            kind=kind,
            notes=notes,
            force=_as_bool(force, False),
        )
    except _ToolError as exc:
        message = str(exc)
        return message if message.startswith("error:") else f"error: {message}"
    except Exception as exc:
        return f"error: {type(exc).__name__}: {exc}"


register(
    Tool(
        name="recon_sampler",
        # Browser fetch drives one shared tab, and sample names are allocated
        # by checking the directory then writing — concurrent calls can clobber
        # that read-modify-write, so a batch containing this tool stays serial.
        parallel_safe=False,
        description=(
            "Save and replay storefront API calls for Acme Reports brand recon. "
            "Fetch a URL either through the automation browser's live signed-in "
            "session (same-origin cookies, bypasses CDN bot walls) or over plain "
            "HTTP (to establish whether a browser is actually required), then write "
            "the trimmed body, the response headers, and a gzipped raw copy into "
            "docs/brands/samples/<slug>/ with a consistent naming scheme. Also "
            "scaffolds docs/brands/<slug>.md from the repo's _TEMPLATE.md and lists "
            "what has been captured for a slug. Use during any reverse-engineering "
            "recon pass instead of hand-writing curl commands, copy-pasting "
            "responses, or hand-creating sample directories."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(_ACTIONS),
                    "description": (
                        "fetch: issue the URL and save the response (default mode is the "
                        "live browser). replay: same save path, used to re-issue a known "
                        "endpoint — pass mode=plain to see whether it 403s without a "
                        "browser. save_text: write a response body you already have, no "
                        "network call. scaffold: create docs/brands/<slug>.md from "
                        "_TEMPLATE.md. list: filenames and sizes already captured for the slug."
                    ),
                },
                "slug": {
                    "type": "string",
                    "description": (
                        "Brand slug, e.g. harrods. Also the sample subdirectory name and "
                        "the recon-doc filename stem. Required for every action."
                    ),
                },
                "repo_root": {
                    "type": "string",
                    "description": (
                        "Acme Reports repo path. Default "
                        "/Users/harshmaster/Desktop/Projects/Acme Reports. "
                        "Samples go to <repo_root>/docs/brands/samples/<slug>/, "
                        "the doc to <repo_root>/docs/brands/<slug>.md."
                    ),
                },
                "url": {
                    "type": "string",
                    "description": "Absolute http(s) URL. Required for fetch and replay.",
                },
                "method": {
                    "type": "string",
                    "enum": list(_METHODS),
                    "description": "HTTP method. Default GET.",
                },
                "name": {
                    "type": "string",
                    "description": (
                        "Sample filename stem, e.g. category-wall-page-1, "
                        "pdp-product-display, country-switch-call. Required for "
                        "fetch, replay, and save_text."
                    ),
                },
                "headers": {
                    "type": "object",
                    "description": (
                        "Request headers, e.g. {\"content-type\": \"application/json\", "
                        "\"accept-language\": \"en-GB\"}. Values are sent but never "
                        "written to disk — the headers file records names only."
                    ),
                    "additionalProperties": {"type": "string"},
                },
                "body": {
                    "type": "string",
                    "description": (
                        "Raw request body for POST/PUT/PATCH. For save_text, this is "
                        "the response text to store (required for that action)."
                    ),
                },
                "mode": {
                    "type": "string",
                    "enum": list(_MODES),
                    "description": (
                        "browser (default): fetch() inside a live automation-browser "
                        "page on the same origin (http://localhost:9222), so the site's "
                        "cookies and TLS fingerprint are used. Does not navigate. "
                        "plain: urllib with no browser, to prove whether a browser is "
                        "actually required. Never falls back from browser to plain."
                    ),
                },
                "trim": {
                    "type": "boolean",
                    "description": (
                        "Default true. JSON is pretty-printed and a large array keeps "
                        "a short head plus a _trimmed count. HTML/text keeps the first "
                        "~200 KB. The gzipped raw copy is always the full body."
                    ),
                },
                "gzip_raw": {
                    "type": "boolean",
                    "description": (
                        "Default true. Also write <name>.raw.json.gz or "
                        "<name>.raw.html.gz with the exact response bytes."
                    ),
                },
                "user_agent": {
                    "type": "string",
                    "description": (
                        "Override the User-Agent for mode=plain. Default is a current "
                        "desktop Chrome UA. Ignored in browser mode (the page's own UA is used)."
                    ),
                },
                "timeout": {
                    "type": "number",
                    "description": "Request timeout in seconds. Default 60. Max 600.",
                },
                "title": {
                    "type": "string",
                    "description": "scaffold only. Doc title. Default is the slug title-cased.",
                },
                "kind": {
                    "type": "string",
                    "enum": list(_KINDS),
                    "description": "scaffold only. Sets the Storefront kind line to brand or retailer.",
                },
                "notes": {
                    "type": "string",
                    "description": "scaffold only. Free text placed under the template header.",
                },
                "force": {
                    "type": "boolean",
                    "description": (
                        "Default false. Overwrite an existing sample or doc. Without it, "
                        "an existing sample is kept and <name>-2 is written instead; an "
                        "existing doc is left untouched."
                    ),
                },
            },
            "required": ["action", "slug"],
        },
        handler=_recon_sampler,
    )
)
