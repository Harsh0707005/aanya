"""Saved lookups: a way to read a piece of web data once, then fetch it in one call.

Reading something off a website the first time takes exploring: find where the
data really comes from, work out the request, pick the right fields out of the
answer. Doing that again for every question is what makes web questions slow.
A lookup is the result of that exploring, saved as a small recipe:

  request  - method, address with {placeholders}, optional headers and body
  extract  - how to pick the wanted values out of the answer (JSON paths, or
             regular expressions for text/HTML)
  params   - the placeholders, with a description each

Running one is a single HTTP call and some picking: no model, no parsing code.
The same lookup can be run many at once, and answers are kept for a short time
(cache_seconds) so a repeated question costs nothing.

A recipe holds no secrets. Anything that needs a login belongs to a connected
app, not here. For people on the shared server every request goes through
net_guard, so a lookup can never reach the server's own network.
"""

from __future__ import annotations

import contextvars
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

from . import db, net_guard, user_scope

MAX_OUTPUT_CHARS = 20_000
MAX_ITEMS = 50
_DEFAULT_CACHE = 120
_MAX_CACHE = 3600
_MAX_PARALLEL = 6
_NAME = re.compile(r"^[a-z][a-z0-9_]{2,39}$")
_FORBIDDEN_HEADERS = {
    "authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key",
    "x-auth-token", "x-csrf-token", "x-xsrf-token", "api-key", "apikey",
}
_UA = "Mozilla/5.0 (compatible; aanya/1.0)"


# ---------------------------------------------------------------------------
# Picking values out of an answer
# ---------------------------------------------------------------------------

_TOKEN = re.compile(r"\[(\*|\d+)\]|([^.\[\]]+)")


def pick(obj, path: str):
    """Follow a path like ``data.items[0].price`` or ``results[*].name``.
    ``[*]`` collects the rest of the path from every element into a list."""
    cur = [obj]
    wild = False
    for m in _TOKEN.finditer(path or ""):
        idx, key = m.group(1), m.group(2)
        nxt = []
        for c in cur:
            if idx == "*":
                if isinstance(c, list):
                    nxt.extend(c)
                wild = True
            elif idx is not None:
                if isinstance(c, list) and int(idx) < len(c):
                    nxt.append(c[int(idx)])
            elif isinstance(c, dict) and key in c:
                nxt.append(c[key])
        cur = nxt
        if not cur:
            return [] if wild else None
    return cur if wild else (cur[0] if cur else None)


def _html_text(html: str) -> str:
    html = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    import html as _h

    return re.sub(r"\s+", " ", _h.unescape(text)).strip()


def _json_part(data, spec: dict, limit: int):
    listing, fields = spec.get("list"), spec.get("fields") or {}
    items = pick(data, listing) if listing else None
    if items is not None:
        if not isinstance(items, list):
            items = [items]
        out = [({k: pick(i, p) for k, p in fields.items()} if fields else i) for i in items[:limit]]
        return {"count": len(items), "items": out}
    if fields:
        return {k: pick(data, p) for k, p in fields.items()}
    return data


def _balanced(text: str, start: int):
    """The bracketed literal that begins at text[start] ('[' or '{'), or None."""
    depth, quote, esc = 0, "", False
    for i in range(start, len(text)):
        c = text[i]
        if quote:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == quote:
                quote = ""
        elif c in "\"'":
            quote = c
        elif c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


def _loose_json(text: str):
    """JSON, or the near-JSON that pages embed (empty slots like [1,,2], trailing commas)."""
    try:
        return json.loads(text)
    except ValueError:
        fixed = re.sub(r"'((?:[^'\\\\]|\\\\.)*)'", lambda m: json.dumps(m.group(1)), text)   # 'single quoted' strings
        fixed = re.sub(r",(?=\s*[,\]])", ",null", fixed)
        fixed = re.sub(r"\[(?=\s*,)", "[null", fixed)
        fixed = re.sub(r",\s*([\]}])", r"\1", fixed)
        return json.loads(fixed)


def extract(raw: str, spec: dict):
    """Apply a recipe's ``extract`` to the response text."""
    fmt = (spec or {}).get("format", "json")
    limit = int((spec or {}).get("limit") or MAX_ITEMS)
    if fmt == "json":
        return _json_part(json.loads(raw), spec, limit)
    if fmt == "embedded":
        # Data a page ships inside its own script: find where it starts (marker),
        # read the bracketed literal that follows, then pick from it like JSON.
        m = re.search(spec["marker"], raw, re.S)
        if not m:
            raise ValueError("marker not found")
        nxt = re.search(r"[\[{]", raw[m.end():])
        if not nxt:
            raise ValueError("no data after the marker")
        literal = _balanced(raw, m.end() + nxt.start())
        if literal is None:
            raise ValueError("data after the marker was cut off")
        return _json_part(_loose_json(literal), spec, limit)
    if fmt == "text":
        text = _html_text(raw) if "<" in raw[:2000] else raw
        return text[: int(spec.get("max_chars") or 4000)]
    if fmt == "regex":
        out = {}
        for r in spec.get("regex") or []:
            rx = re.compile(r["pattern"], re.S)
            if r.get("names"):
                # One row per match, with the groups named: rows stay aligned
                # (price with ITS airline), unlike separate lists.
                rows = [dict(zip(r["names"], m.groups())) for m in rx.finditer(raw)]
                out[r.get("name") or "rows"] = rows[:limit]
                continue
            found = [m.group(int(r.get("group", 1))) if m.groups() else m.group(0) for m in rx.finditer(raw)]
            out[r.get("name") or "match"] = found[:limit] if r.get("all", True) else (found[0] if found else None)
        return out
    raise ValueError(f"unknown extract format: {fmt}")


# ---------------------------------------------------------------------------
# Recipes
# ---------------------------------------------------------------------------

def validate(recipe: dict) -> str | None:
    """Why a recipe cannot be saved, or None."""
    name = str(recipe.get("name") or "")
    if not _NAME.match(name):
        return "name must be 3-40 characters: lowercase letters, digits, underscores, starting with a letter"
    if len(str(recipe.get("description") or "")) < 10:
        return "give a description (what it returns, in a sentence) so it can be found later"
    req = recipe.get("request") or {}
    url = str(req.get("url") or "")
    if not re.match(r"^https?://", url):
        return "request.url must start with http:// or https://"
    if str(req.get("method") or "GET").upper() not in ("GET", "POST"):
        return "request.method must be GET or POST"
    for h in (req.get("headers") or {}):
        if h.lower() in _FORBIDDEN_HEADERS:
            return (f"header {h!r} carries a login or key: a lookup holds no secrets. Use a "
                    "connected app for anything that needs an account.")
    ext = recipe.get("extract") or {"format": "json"}
    if ext.get("format", "json") not in ("json", "text", "regex", "embedded"):
        return "extract.format must be json, embedded, regex or text"
    if ext.get("format") == "embedded":
        try:
            re.compile(ext["marker"])
        except Exception as exc:
            return f"embedded needs a marker regex: {exc}"
    if ext.get("format") == "regex":
        for r in ext.get("regex") or []:
            try:
                re.compile(r["pattern"])
            except Exception as exc:
                return f"bad regex: {exc}"
    placeholders = set(re.findall(r"\{(\w+)\}", json.dumps(req)))
    missing = placeholders - set((recipe.get("params") or {}).keys())
    if missing:
        return f"placeholders without a params entry: {sorted(missing)}"
    return None


def _fill(template, values: dict, quote: bool):
    if isinstance(template, dict):
        return {k: _fill(v, values, quote) for k, v in template.items()}
    if not isinstance(template, str):
        return template

    def sub(m):
        v = str(values.get(m.group(1), ""))
        return urllib.parse.quote(v, safe="") if quote else v
    return re.sub(r"\{(\w+)\}", sub, template)


def _prepare(recipe: dict, params: dict) -> tuple[dict | None, str | None]:
    spec = recipe.get("params") or {}
    values = {}
    for k, meta in spec.items():
        v = (params or {}).get(k, (meta or {}).get("default"))
        if v is None or v == "":
            if (meta or {}).get("required", True):
                return None, f"missing parameter {k!r}: {(meta or {}).get('description', '')}".strip()
            v = ""
        values[k] = v
    return values, None


# ---------------------------------------------------------------------------
# A short-lived answer cache
# ---------------------------------------------------------------------------

_CACHE: dict[tuple, tuple[float, dict]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_MAX = 500


def _cache_get(key):
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        _CACHE.pop(key, None)
    return None


def _cache_put(key, value, seconds):
    if seconds <= 0:
        return
    with _CACHE_LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            for k in sorted(_CACHE, key=lambda k: _CACHE[k][0])[: _CACHE_MAX // 5]:
                _CACHE.pop(k, None)
        _CACHE[key] = (time.monotonic() + seconds, value)


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------

def _empty(out) -> bool:
    """Nothing useful came out: no value, or only blanks."""
    if out in (None, "", [], {}):
        return True
    if isinstance(out, dict):
        if "items" in out and "count" in out:
            return not out["items"]
        return all(_empty(v) for v in out.values())
    if isinstance(out, list):
        return all(_empty(v) for v in out)
    return False


def run(recipe: dict, params: dict | None = None, fresh: bool = False) -> dict:
    """Run one recipe. Always returns a dict: {ok, data, cached} or {ok: False, error}."""
    values, problem = _prepare(recipe, params or {})
    if problem:
        return {"ok": False, "error": problem}
    seconds = min(int(recipe.get("cache_seconds", _DEFAULT_CACHE) or 0), _MAX_CACHE)
    # The key includes the recipe itself, so a recipe that was changed and saved again
    # never gets an answer that was fetched the old way.
    key = (str(user_scope.effective_user_id()), recipe.get("name"), json.dumps(values, sort_keys=True),
           json.dumps([recipe.get("request"), recipe.get("extract")], sort_keys=True, default=str))
    if not fresh and (hit := _cache_get(key)) is not None:
        return {**hit, "cached": True}
    req = recipe["request"]
    method = str(req.get("method") or "GET").upper()
    url = _fill(req["url"], values, quote=True)
    headers = {"User-Agent": _UA, "Accept": "application/json, text/html;q=0.8, */*;q=0.5", **_fill(req.get("headers") or {}, values, False)}
    data = None
    if method == "POST" and req.get("body") is not None:
        body = req["body"]
        if isinstance(body, (dict, list)):
            data = json.dumps(_fill(body, values, False)).encode()
            headers.setdefault("Content-Type", "application/json")
        else:
            data = _fill(str(body), values, False).encode()
    out, problem = None, None
    # Some sites answer one request in a few with a different page (a "verifying" page,
    # a partial load). One plain retry covers that; it is the same request again, nothing more.
    for attempt in range(2):
        try:
            raw = net_guard.fetch_bytes(url, timeout=20, headers=headers, method=method, data=data).decode("utf-8", "replace")
        except net_guard.Refused as exc:
            return {"ok": False, "error": f"that address may not be fetched from here: {exc}"}
        except urllib.error.HTTPError as exc:
            return {"ok": False, "error": f"the site answered {exc.code}", "status": exc.code}
        except Exception as exc:
            return {"ok": False, "error": f"could not fetch: {str(exc)[:160]}"}
        try:
            out = extract(raw, recipe.get("extract") or {"format": "json"})
        except Exception as exc:
            out, problem = None, f"fetched, but could not read the answer ({str(exc)[:120]}): the page may have changed"
        else:
            problem = None if not _empty(out) else (
                "fetched, but nothing matched: the site may have changed, or it sent a verification page instead of results")
        if problem is None:
            break
        if attempt == 0:
            time.sleep(0.6)
    if problem:
        return {"ok": False, "error": problem}
    result = {"ok": True, "data": out}
    _cache_put(key, result, seconds)
    return {**result, "cached": False}


def run_many(calls: list[dict], fresh: bool = False) -> list[dict]:
    """Run several lookups at once. Each call is {name, params}."""
    def one(c):
        recipe = get(str(c.get("name") or ""))
        if recipe is None:
            return {"name": c.get("name"), "ok": False, "error": "no saved lookup with that name"}
        res = run(recipe, c.get("params") or {}, fresh=fresh)
        _record(recipe["name"], res.get("ok", False))
        return {"name": recipe["name"], **res}

    pool = ThreadPoolExecutor(max_workers=min(_MAX_PARALLEL, max(1, len(calls))))
    try:
        futs = [pool.submit(contextvars.copy_context().run, one, c) for c in calls]
        return [f.result(timeout=90) for f in futs]
    finally:
        pool.shutdown(wait=False)


def render(result: dict) -> str:
    text = json.dumps(result, ensure_ascii=False, default=str)
    if len(text) > MAX_OUTPUT_CHARS:
        text = text[:MAX_OUTPUT_CHARS] + '..."}  (cut)'
    return text


# ---------------------------------------------------------------------------
# Finding where a page's data comes from
# ---------------------------------------------------------------------------

_SCRIPT = re.compile(r'(?is)<script\b([^>]*)>(.*?)</script>')
_ENDPOINT = re.compile(
    r'["\'](https?://[^"\'\s<>\\]{6,160}?(?:/api/|/graphql|\.json|/v\d/)[^"\'\s<>\\]{0,100}|'
    r'/(?:api|graphql|_next/data|v\d)/[^"\'\s<>\\]{3,140})["\']')


def probe(url: str) -> str:
    """Fetch a page and report where its data lives: embedded JSON and the
    endpoints its scripts mention. Much cheaper than a browser when it works."""
    try:
        raw = net_guard.fetch_bytes(url, timeout=20, headers={"User-Agent": _UA, "Accept": "*/*"}).decode("utf-8", "replace")
    except net_guard.Refused as exc:
        return f"error: that address may not be fetched from here: {exc}"
    except urllib.error.HTTPError as exc:
        return f"error: the site answered {exc.code} (it may block plain requests)"
    except Exception as exc:
        return f"error: could not fetch: {str(exc)[:160]}"
    lines = [f"fetched {len(raw):,} characters from {url}"]
    try:
        data = json.loads(raw)
        keys = list(data)[:15] if isinstance(data, dict) else f"a list of {len(data)}"
        return "\n".join(lines + [f"this IS JSON already. top level: {keys}", "save it as a lookup (extract format json)."])
    except ValueError:
        pass
    title = re.search(r"(?is)<title[^>]*>(.*?)</title>", raw)
    if title:
        lines.append("title: " + _html_text(title.group(1))[:100])
    found = 0
    for attrs, body in _SCRIPT.findall(raw):
        a = attrs.lower()
        if "json" in a or "__next_data__" in a:
            try:
                d = json.loads(body)
            except ValueError:
                continue
            ident = re.search(r'id=["\']([^"\']+)', attrs)
            keys = list(d)[:10] if isinstance(d, dict) else f"list of {len(d)}"
            lines.append(f"embedded JSON ({ident.group(1) if ident else 'script'}, {len(body):,} chars): {keys}")
            found += 1
    ends = []
    for m in _ENDPOINT.finditer(raw):
        e = m.group(1)
        if e not in ends:
            ends.append(e)
    if ends:
        lines.append("endpoints mentioned in the page (try them directly):")
        lines += [f"  {e}" for e in ends[:15]]
    if not found and not ends and len(_html_text(raw)) > 800:
        lines.append("no embedded JSON or endpoints: the content is in the page's own HTML. Save a lookup with "
                     "extract format regex (patterns for the values) or text.")
    elif not found and not ends:
        lines.append("no embedded JSON or endpoints found: the page is probably built by scripts in a browser. "
                     "Try the browser tools and web_api_probe, or a different source.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS lookups (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    params TEXT NOT NULL DEFAULT '{}',
    request TEXT NOT NULL,
    extract TEXT NOT NULL DEFAULT '{}',
    cache_seconds INTEGER NOT NULL DEFAULT 120,
    use_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_ok_at TIMESTAMPTZ
);
"""
_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001


def _connect():
    global _schema_ready
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
        if not _schema_ready:
            with _schema_lock:
                if not _schema_ready:
                    fp = db.schema_fingerprint(__file__)
                    if not db.schema_current(conn, __name__, fp):
                        with conn.cursor() as cur:
                            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
                            cur.execute(_SCHEMA)
                            user_scope.add_user_id_column(cur, "lookups")
                            cur.execute(
                                "CREATE UNIQUE INDEX IF NOT EXISTS lookups_user_name ON lookups "
                                "(COALESCE(user_id, '00000000-0000-0000-0000-000000000000'::uuid), name)")
                            db.mark_schema_current(cur, __name__, fp)
                        conn.commit()
                    _schema_ready = True
        return conn
    except Exception as exc:
        print(f"[lookups] warning: store unavailable: {str(exc).splitlines()[0] if str(exc) else exc}", file=sys.stderr)
        return None


def _row(r) -> dict:
    return {"name": r[0], "description": r[1], "params": json.loads(r[2]), "request": json.loads(r[3]),
            "extract": json.loads(r[4]), "cache_seconds": r[5], "use_count": r[6], "fail_count": r[7]}


_COLS = "name, description, params, request, extract, cache_seconds, use_count, fail_count"


def save(recipe: dict) -> str | None:
    """Save (or replace) a recipe. Returns an error text, or None when saved."""
    problem = validate(recipe)
    if problem:
        return problem
    conn = _connect()
    if conn is None:
        return "the store is not reachable right now"
    clause, cparams = user_scope.scope_clause()
    try:
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM lookups WHERE name = %s AND {clause}", (recipe["name"], *cparams))
            cur.execute(
                "INSERT INTO lookups (name, description, params, request, extract, cache_seconds, user_id) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (recipe["name"], recipe["description"], json.dumps(recipe.get("params") or {}),
                 json.dumps(recipe["request"]), json.dumps(recipe.get("extract") or {"format": "json"}),
                 max(0, min(int(recipe.get("cache_seconds", _DEFAULT_CACHE)), _MAX_CACHE)),
                 user_scope.stamp_user_id()))
        conn.commit()
        _PROMPT.clear()
        return None
    except Exception as exc:
        return f"could not save: {str(exc)[:120]}"
    finally:
        conn.close()


def get(name: str) -> dict | None:
    conn = _connect()
    if conn is None:
        return None
    clause, cparams = user_scope.scope_clause()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_COLS} FROM lookups WHERE name = %s AND {clause}", (name, *cparams))
            r = cur.fetchone()
        return _row(r) if r else None
    except Exception:
        return None
    finally:
        conn.close()


def list_all() -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    clause, cparams = user_scope.scope_clause()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_COLS} FROM lookups WHERE {clause} ORDER BY use_count DESC, name", cparams)
            return [_row(r) for r in cur.fetchall()]
    except Exception:
        return []
    finally:
        conn.close()


def forget(name: str) -> bool:
    conn = _connect()
    if conn is None:
        return False
    clause, cparams = user_scope.scope_clause()
    try:
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM lookups WHERE name = %s AND {clause}", (name, *cparams))
            n = cur.rowcount
        conn.commit()
        _PROMPT.clear()
        return n > 0
    except Exception:
        return False
    finally:
        conn.close()


def _record(name: str, ok: bool) -> None:
    conn = _connect()
    if conn is None:
        return
    clause, cparams = user_scope.scope_clause()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE lookups SET use_count = use_count + 1, "
                "fail_count = CASE WHEN %s THEN 0 ELSE fail_count + 1 END, "
                "last_ok_at = CASE WHEN %s THEN now() ELSE last_ok_at END, updated_at = now() "
                f"WHERE name = %s AND {clause}", (ok, ok, name, *cparams))
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Telling aanya what she already has
# ---------------------------------------------------------------------------

_PROMPT: dict[str, tuple[float, str]] = {}


def prompt_block() -> str:
    """One line per saved lookup, for the request context. Kept for a minute per person."""
    key = str(user_scope.effective_user_id())
    hit = _PROMPT.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    items = [r for r in list_all() if r["fail_count"] < 3][:20]
    text = ""
    if items:
        text = ("Lookups you already saved (each is ONE call: lookup(action='run', name=..., params={...}); "
                "use lookup(action='run_many', calls=[...]) for several at once):\n" + "\n".join(
            f"- {r['name']}({', '.join((r['params'] or {}).keys())}): {r['description'][:110]}" for r in items))
    _PROMPT[key] = (time.monotonic() + 60, text)
    return text
