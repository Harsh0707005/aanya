"""Per-user cost control for the multi-user (production) server.

One heavy user must not be able to burn the platform's LLM budget. Every run
already tallies its token usage (core.run's ``usage_totals``: input, output,
cache_read, cache_write, calls); this module turns that into a per-user DAILY
ledger and refuses new work once a user has spent their day's allowance.

PRODUCTION ONLY. With ``AANYA_DEPLOYMENT=dev`` (the default) nothing here
touches the database, nothing is recorded, and nothing is ever refused —
``record()`` and ``check()`` return immediately. The owner (the master-token
identity) and any ``users.is_admin`` account are always exempt.

Cost units
----------
Providers bill three very different token classes, so the ledger stores them
separately and ``units()`` weights them to track real spend. DeepSeek V4
Flash, the default brain, is roughly $0.14/M uncached input, $0.0028/M cached
input and $0.28/M output — a 1 : 0.02 : 2 ratio. Cached input is weighted a
little above its nominal 0.02 (``_W_CACHED = 0.1``) because a cache hit still
costs latency and capacity, and output is weighted 5 (not 2) because output
tokens are generated serially and dominate wall-clock per token and the
pricing of the non-DeepSeek providers (Claude/OpenAI output is ~5x input).
The weights are constants so an operator can retune them in one place:

    units = uncached_input * 1  +  cached_input * 0.1  +  output * 5

The default allowance is ``AANYA_QUOTA_DAILY_UNITS`` (production: 2,000,000
units a day, roughly 1.5M uncached-equivalent input tokens plus ~100k output
— generous for a person, hostile to a runaway loop). A per-user override
lives in the ``usage_limits`` table; 0 or a negative value means unlimited.
The "day" is the UTC calendar day, so ``Retry-After`` is the time to the next
UTC midnight.

A run already in flight is never killed by the quota: the check happens when
work is ADMITTED (a user-initiated ``core.run``, ``/ask``, ``/ask/stream``,
``start_task``, ``runner.dispatch``), and the ledger is updated when a run
ENDS, so one run can overshoot the limit once. That is deliberate — cutting a
half-finished task off wastes more than it saves.

Everything is best-effort: a missing/unreachable database means no recording
and no refusal (fail OPEN, because failing closed would lock every user out
whenever Postgres blips), and nothing here ever raises into a run.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

from . import db, deployment, user_scope

# --- cost weights (see module docstring) ---------------------------------
_W_UNCACHED = 1.0
_W_CACHED = 0.1
_W_OUTPUT = 5.0

# Production default daily allowance per user (about 2M uncached-input-token
# equivalents a day); dev is unlimited. AANYA_QUOTA_DAILY_UNITS=0 turns it off.
_DEFAULT_DAILY_UNITS = 0
_SCHEMA_LOCK_KEY = 727001  # shared with every other self-migrating store

_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_ledger (
    user_id UUID NOT NULL,
    day DATE NOT NULL,
    input_tokens BIGINT NOT NULL DEFAULT 0,
    cached_tokens BIGINT NOT NULL DEFAULT 0,
    output_tokens BIGINT NOT NULL DEFAULT 0,
    model_calls INTEGER NOT NULL DEFAULT 0,
    runs INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day)
);
CREATE TABLE IF NOT EXISTS usage_limits (
    user_id UUID PRIMARY KEY,
    daily_units BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS limit_settings (
    scope TEXT PRIMARY KEY,
    enabled BOOLEAN NOT NULL,
    daily_units BIGINT,
    monthly_units BIGINT,
    ask_per_min INTEGER,
    max_tasks INTEGER,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

_schema_ready = False
_schema_lock = threading.Lock()


class QuotaExceeded(Exception):
    """Raised by ``check()``. ``message`` is user-readable; ``retry_after_s``
    is the seconds until the allowance resets."""

    def __init__(self, message: str, retry_after_s: int = 0, used: float = 0.0, limit: float = 0.0):
        super().__init__(message)
        self.message = message
        self.retry_after_s = int(retry_after_s)
        self.used = used
        self.limit = limit


def enabled() -> bool:
    return deployment.is_production()


# ---------------------------------------------------------------- database
def _connect():
    global _schema_ready
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
    except Exception as exc:
        print(f"[quota] warning: ledger unavailable: {exc}", file=sys.stderr)
        return None
    if not _schema_ready:
        try:
            with _schema_lock:
                if not _schema_ready:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
                        cur.execute(_SCHEMA)
                    conn.commit()
                    _schema_ready = True
        except Exception as exc:
            print(f"[quota] warning: ledger schema failed: {exc}", file=sys.stderr)
            try:
                conn.close()
            except Exception:
                pass
            return None
    return conn


def _utc_today():
    return datetime.now(timezone.utc).date()


def seconds_until_reset(now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((tomorrow - now).total_seconds()))


# ------------------------------------------------------------------ units
def units(usage: dict | None) -> float:
    """Billable cost units for one usage dict (``input`` is the TOTAL input,
    of which ``cache_read`` was served from cache)."""
    usage = usage or {}
    inp = int(usage.get("input") or 0)
    cached = min(inp, int(usage.get("cache_read") or 0))
    out = int(usage.get("output") or 0)
    return _units_from_columns(inp, cached, out)


def _units_from_columns(input_tokens: int, cached_tokens: int, output_tokens: int) -> float:
    uncached = max(0, int(input_tokens) - int(cached_tokens))
    return uncached * _W_UNCACHED + int(cached_tokens) * _W_CACHED + int(output_tokens) * _W_OUTPUT


# ------------------------------------------------------------ dollar cost
# What the ledger's tokens would cost at the default brain's list prices
# (DeepSeek V4 Flash: $0.14/M uncached input, $0.0028/M cached input, $0.28/M
# output). The ledger does not record which model answered, so a turn that fell
# back to a dearer model is still priced at these rates: treat the figure as an
# estimate. Override per million tokens with AANYA_COST_INPUT_PER_M,
# AANYA_COST_CACHED_PER_M and AANYA_COST_OUTPUT_PER_M.
_PRICE_DEFAULTS = {"input": 0.14, "cached": 0.0028, "output": 0.28}


def _price(kind: str) -> float:
    raw = os.environ.get(f"AANYA_COST_{kind.upper()}_PER_M", "").strip()
    try:
        return max(0.0, float(raw)) if raw else _PRICE_DEFAULTS[kind]
    except ValueError:
        return _PRICE_DEFAULTS[kind]


def cost_usd(input_tokens: int, cached_tokens: int, output_tokens: int) -> float:
    """Estimated dollars for these token counts (``input_tokens`` is the total
    input, of which ``cached_tokens`` were served from cache)."""
    cached = min(max(0, int(input_tokens)), max(0, int(cached_tokens)))
    uncached = max(0, int(input_tokens)) - cached
    return (
        uncached * _price("input") + cached * _price("cached") + max(0, int(output_tokens)) * _price("output")
    ) / 1_000_000


# --------------------------------------------------------------- identity
_admin_cache: dict = {}
_ADMIN_TTL_S = 60.0


def is_admin(user_id) -> bool:
    uid = str(user_id)
    now = time.monotonic()
    hit = _admin_cache.get(uid)
    if hit and now - hit[0] < _ADMIN_TTL_S:
        return hit[1]
    value = False
    conn = None
    try:
        dsn = os.environ.get("DATABASE_URL")
        if dsn and psycopg is not None:
            conn = db.connect(dsn, connect_timeout=5)
            with conn.cursor() as cur:
                cur.execute("SELECT is_admin FROM users WHERE id = %s", (uid,))
                row = cur.fetchone()
            value = bool(row and row[0])
    except Exception:
        value = False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    _admin_cache[uid] = (now, value)
    return value


def is_exempt(user_id=None) -> bool:
    """The owner and admins are never limited (quota or rate)."""
    uid = user_id if user_id is not None else user_scope.effective_user_id()
    try:
        if user_scope.is_owner(uid):
            return True
    except Exception:
        return True
    return is_admin(uid)


def clear_caches() -> None:
    _admin_cache.clear()
    _today_cache.clear()
    _month_cache.clear()
    clear_settings_cache()


# ----------------------------------------------------------------- limits
# Limits an admin can set from the admin page, stored in ``limit_settings``:
# one row with scope 'default' for everyone, and one row per user who has
# their own setting (scope = the user id). There is ONE limit:
#   monthly_units  usage units per UTC calendar month (0 or empty = none)
# There is deliberately no limit on how many messages someone sends, how many
# tasks they run at once, or how much they use in a single day. (An operator
# can still set a daily backstop with AANYA_QUOTA_DAILY_UNITS; it is off by
# default and is not something the admin page sets.)
# How a user's limits are worked out:
#   own row, enabled=false -> no limits for this person
#   own row, enabled=true  -> their values; an empty one falls back to the default's
#   no own row             -> the default
# The default is the 'default' row when an admin saved one, else the
# environment (AANYA_QUOTA_DAILY_UNITS and friends), as before.
LIMIT_FIELDS = ("monthly_units",)
# What everyone gets in production until an admin saves a different default
# on the Usage page: about $12-14 of model use a month at DeepSeek's prices
# (measured on real use: roughly $0.06-0.07 per million units), which leaves
# room for the costs this meter does not count. Dev stays unlimited.
_DEFAULT_MONTHLY_UNITS = 200_000_000
SUGGESTED = {"monthly_units": _DEFAULT_MONTHLY_UNITS}
_settings_cache: dict = {"at": 0.0, "rows": None}
_SETTINGS_TTL_S = 30.0
_settings_lock = threading.Lock()


def default_limit() -> int:
    return deployment.env_int("AANYA_QUOTA_DAILY_UNITS", 0, _DEFAULT_DAILY_UNITS)


def _env_defaults() -> dict:
    return {"monthly_units": max(0, deployment.env_int("AANYA_QUOTA_MONTHLY_UNITS", 0, _DEFAULT_MONTHLY_UNITS))}


def _daily_backstop() -> int:
    """The operator's optional daily ceiling (environment only; 0 = none)."""
    return max(0, default_limit())


def _settings_rows() -> dict:
    """Every saved setting, keyed by scope. Cached for a short time; one
    process serves all users, and a write clears the cache."""
    now = time.monotonic()
    rows = _settings_cache["rows"]
    if rows is not None and now - _settings_cache["at"] < _SETTINGS_TTL_S:
        return rows
    with _settings_lock:
        rows = _settings_cache["rows"]
        if rows is not None and time.monotonic() - _settings_cache["at"] < _SETTINGS_TTL_S:
            return rows
        fresh: dict = {}
        conn = _connect()
        if conn is not None:
            try:
                with conn.cursor() as cur:
                    # Older per-user daily overrides (usage_limits) still count
                    # for anyone without a newer setting.
                    cur.execute("SELECT user_id, daily_units FROM usage_limits")
                    for uid, daily in cur.fetchall():
                        d = int(daily)
                        # An older row held a daily figure; it now reads as that
                        # person's monthly allowance (0 or less = no limits).
                        fresh[str(uid)] = {"enabled": d > 0, "monthly_units": d if d > 0 else None}
                    cur.execute("SELECT scope, enabled, monthly_units FROM limit_settings")
                    for r in cur.fetchall():
                        fresh[str(r[0])] = {"enabled": bool(r[1]), "monthly_units": r[2]}
            except Exception as exc:
                print(f"[quota] warning: could not read limit settings: {exc}", file=sys.stderr)
                fresh = rows or {}
            finally:
                conn.close()
        _settings_cache["rows"] = fresh
        _settings_cache["at"] = time.monotonic()
        return fresh


def _clean(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def default_settings() -> dict:
    """The limits for everyone without their own setting."""
    row = _settings_rows().get("default")
    if row is None:
        env = _env_defaults()
        return {"enabled": any(env.values()), "source": "environment", **env}
    out = {"enabled": bool(row["enabled"]), "source": "saved"}
    for f in LIMIT_FIELDS:
        out[f] = _clean(row.get(f))
    return out


def user_setting(user_id) -> dict | None:
    """This person's own saved setting, or None when they follow the default."""
    row = _settings_rows().get(str(user_id))
    return dict(row) if row is not None else None


def effective(user_id) -> dict:
    """The limits that apply to this person: ``mode`` is 'default', 'custom'
    or 'off'; each limit is a number, 0 meaning none."""
    base = default_settings()
    base_values = {f: (base[f] if base["enabled"] else 0) for f in LIMIT_FIELDS}
    own = user_setting(user_id)
    daily = _daily_backstop()
    if own is None:
        return {"mode": "default", "enabled": base["enabled"], **base_values, "daily_units": daily}
    if not own["enabled"]:
        return {"mode": "off", "enabled": False, **{f: 0 for f in LIMIT_FIELDS}, "daily_units": 0}
    out = {"mode": "custom", "enabled": True, "daily_units": daily}
    for f in LIMIT_FIELDS:
        out[f] = base_values[f] if own.get(f) is None else _clean(own[f])
    return out


def limit_for(user_id) -> int:
    """Monthly units for a user. 0 = unlimited."""
    return effective(user_id)["monthly_units"]


def save_setting(scope: str, enabled: bool, values: dict | None = None) -> None:
    """Save the default ('default') or one person's setting (their user id).
    A missing or empty value is stored as empty: for a person that means
    "same as the default", for the default it means no limit of that kind."""
    values = values or {}
    cols = []
    for f in LIMIT_FIELDS:
        v = values.get(f)
        cols.append(None if v is None or v == "" else _clean(v))
    conn = _connect()
    if conn is None:
        raise RuntimeError("the limits store is unavailable")
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO limit_settings (scope, enabled, daily_units, monthly_units, ask_per_min, max_tasks, updated_at) "
                "VALUES (%s, %s, NULL, %s, NULL, NULL, now()) "
                "ON CONFLICT (scope) DO UPDATE SET enabled = EXCLUDED.enabled, daily_units = NULL, "
                "monthly_units = EXCLUDED.monthly_units, ask_per_min = NULL, max_tasks = NULL, updated_at = now()",
                (str(scope), bool(enabled), *cols),
            )
            if str(scope) != "default":
                cur.execute("DELETE FROM usage_limits WHERE user_id::text = %s", (str(scope),))
        conn.commit()
    finally:
        conn.close()
    clear_settings_cache()


def clear_setting(scope: str) -> None:
    """Remove a saved setting: a person goes back to the default; the default
    goes back to what the environment says."""
    conn = _connect()
    if conn is None:
        raise RuntimeError("the limits store is unavailable")
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM limit_settings WHERE scope = %s", (str(scope),))
            if str(scope) != "default":
                cur.execute("DELETE FROM usage_limits WHERE user_id::text = %s", (str(scope),))
        conn.commit()
    finally:
        conn.close()
    clear_settings_cache()


def clear_settings_cache() -> None:
    _settings_cache["rows"] = None
    _settings_cache["at"] = 0.0


def set_limit(user_id, monthly_units: int) -> None:
    """Set one person's monthly allowance (0 or less = no limits for them)."""
    try:
        save_setting(str(user_id), int(monthly_units) > 0, {"monthly_units": int(monthly_units)} if int(monthly_units) > 0 else {})
    except Exception as exc:
        print(f"[quota] warning: set_limit failed: {exc}", file=sys.stderr)


# ----------------------------------------------------------------- ledger
def record(usage_totals: dict | None) -> None:
    """Add one finished run's usage to the effective user's ledger for today.
    Production only; never raises."""
    if not enabled():
        return
    try:
        usage_totals = usage_totals or {}
        if not usage_totals.get("calls") and not usage_totals.get("input"):
            return
        uid = user_scope.effective_user_id()
        inp = int(usage_totals.get("input") or 0)
        cached = min(inp, int(usage_totals.get("cache_read") or 0))
        out = int(usage_totals.get("output") or 0)
        calls = int(usage_totals.get("calls") or 0)
        conn = _connect()
        if conn is None:
            return
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO usage_ledger "
                    "(user_id, day, input_tokens, cached_tokens, output_tokens, model_calls, runs) "
                    "VALUES (%s, %s, %s, %s, %s, %s, 1) "
                    "ON CONFLICT (user_id, day) DO UPDATE SET "
                    "input_tokens = usage_ledger.input_tokens + EXCLUDED.input_tokens, "
                    "cached_tokens = usage_ledger.cached_tokens + EXCLUDED.cached_tokens, "
                    "output_tokens = usage_ledger.output_tokens + EXCLUDED.output_tokens, "
                    "model_calls = usage_ledger.model_calls + EXCLUDED.model_calls, "
                    "runs = usage_ledger.runs + 1",
                    (str(uid), _utc_today(), inp, cached, out, calls),
                )
            conn.commit()
        finally:
            conn.close()
        _today_cache.pop(str(uid), None)  # the next check sees this run
    except Exception as exc:
        print(f"[quota] warning: could not record usage: {exc}", file=sys.stderr)


def _row_to_usage(row) -> dict:
    inp, cached, out, calls, runs = (int(x or 0) for x in row)
    return {
        "input": inp, "cached": cached, "output": out, "calls": calls, "runs": runs,
        "units": _units_from_columns(inp, cached, out),
        "cost": cost_usd(inp, cached, out),
    }


_EMPTY = {"input": 0, "cached": 0, "output": 0, "calls": 0, "runs": 0, "units": 0.0, "cost": 0.0}
_today_cache: dict = {}
_TODAY_TTL_S = 5.0


def today(user_id=None, *, use_cache: bool = False) -> dict:
    uid = str(user_id if user_id is not None else user_scope.effective_user_id())
    now = time.monotonic()
    if use_cache:
        hit = _today_cache.get(uid)
        if hit and now - hit[0] < _TODAY_TTL_S:
            return hit[1]
    result = dict(_EMPTY)
    conn = _connect()
    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT input_tokens, cached_tokens, output_tokens, model_calls, runs "
                    "FROM usage_ledger WHERE user_id = %s AND day = %s",
                    (uid, _utc_today()),
                )
                row = cur.fetchone()
            if row:
                result = _row_to_usage(row)
        except Exception:
            pass
        finally:
            conn.close()
    _today_cache[uid] = (now, result)
    return result


_month_cache: dict = {}


def _month_start():
    return _utc_today().replace(day=1)


def seconds_until_month_reset(now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    nxt = (first + timedelta(days=32)).replace(day=1)
    return max(1, int((nxt - now).total_seconds()))


def this_month(user_id=None, *, use_cache: bool = False) -> dict:
    """Usage so far in the current UTC calendar month."""
    uid = str(user_id if user_id is not None else user_scope.effective_user_id())
    now = time.monotonic()
    if use_cache:
        hit = _month_cache.get(uid)
        if hit and now - hit[0] < _TODAY_TTL_S:
            return hit[1]
    result = dict(_EMPTY)
    conn = _connect()
    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COALESCE(SUM(input_tokens),0), COALESCE(SUM(cached_tokens),0), COALESCE(SUM(output_tokens),0), "
                    "COALESCE(SUM(model_calls),0), COALESCE(SUM(runs),0) "
                    "FROM usage_ledger WHERE user_id = %s AND day >= %s",
                    (uid, _month_start()),
                )
                row = cur.fetchone()
            if row:
                result = _row_to_usage(row)
        except Exception:
            pass
        finally:
            conn.close()
    _month_cache[uid] = (now, result)
    return result


def history(user_id=None, days: int = 7) -> list[dict]:
    """Newest-first per-day usage for the last ``days`` days (days with no
    activity are omitted)."""
    uid = str(user_id if user_id is not None else user_scope.effective_user_id())
    out: list[dict] = []
    conn = _connect()
    if conn is None:
        return out
    try:
        since = _utc_today() - timedelta(days=max(1, days) - 1)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT day, input_tokens, cached_tokens, output_tokens, model_calls, runs "
                "FROM usage_ledger WHERE user_id = %s AND day >= %s ORDER BY day DESC",
                (uid, since),
            )
            for r in cur.fetchall():
                d = _row_to_usage(r[1:])
                d["day"] = r[0].isoformat()
                out.append(d)
    except Exception:
        pass
    finally:
        conn.close()
    return out


def all_users_usage(days: int = 7) -> list[dict]:
    """Admin view: every user's today + trailing-window totals and limit.

    Includes anyone the ledger has metered who is not in ``users`` (the owner
    pseudo-user from the master token), so the per-user list adds up to the
    overall totals.
    """
    conn = _connect()
    if conn is None:
        return []
    rows: list[dict] = []
    try:
        today_d = _utc_today()
        since = today_d - timedelta(days=max(1, days) - 1)
        with conn.cursor() as cur:
            cur.execute(
                "WITH people AS ("
                "  SELECT id, email, display_name, is_admin FROM users "
                "  UNION "
                "  SELECT DISTINCT user_id, NULL::text, NULL::text, FALSE FROM usage_ledger "
                "  WHERE user_id NOT IN (SELECT id FROM users)"
                ") "
                "SELECT u.id, u.email, u.display_name, u.is_admin, "
                "  COALESCE(t.input_tokens,0), COALESCE(t.cached_tokens,0), COALESCE(t.output_tokens,0), "
                "  COALESCE(t.model_calls,0), COALESCE(t.runs,0), "
                "  COALESCE(w.input_tokens,0), COALESCE(w.cached_tokens,0), COALESCE(w.output_tokens,0), "
                "  COALESCE(w.model_calls,0), COALESCE(w.runs,0), NULL::bigint, "
                "  COALESCE(w.days_active,0), a.last_day, "
                "  COALESCE(m.input_tokens,0), COALESCE(m.cached_tokens,0), COALESCE(m.output_tokens,0), "
                "  COALESCE(m.model_calls,0), COALESCE(m.runs,0) "
                "FROM people u "
                "LEFT JOIN usage_ledger t ON t.user_id = u.id AND t.day = %s "
                "LEFT JOIN (SELECT user_id, SUM(input_tokens) AS input_tokens, SUM(cached_tokens) AS cached_tokens, "
                "           SUM(output_tokens) AS output_tokens, SUM(model_calls) AS model_calls, SUM(runs) AS runs, "
                "           COUNT(*) AS days_active "
                "           FROM usage_ledger WHERE day >= %s GROUP BY user_id) w ON w.user_id = u.id "
                "LEFT JOIN (SELECT user_id, MAX(day) AS last_day FROM usage_ledger GROUP BY user_id) a ON a.user_id = u.id "
                "LEFT JOIN (SELECT user_id, SUM(input_tokens) AS input_tokens, SUM(cached_tokens) AS cached_tokens, "
                "           SUM(output_tokens) AS output_tokens, SUM(model_calls) AS model_calls, SUM(runs) AS runs "
                "           FROM usage_ledger WHERE day >= %s GROUP BY user_id) m ON m.user_id = u.id "
                "ORDER BY COALESCE(w.input_tokens,0) - COALESCE(w.cached_tokens,0) * 0.9 + COALESCE(w.output_tokens,0) * 5 DESC, u.email",
                (today_d, since, _month_start()),
            )
            for r in cur.fetchall():
                uid = str(r[0])
                eff = effective(uid)
                limit = eff["monthly_units"]
                rows.append({
                    "user_id": uid, "email": r[1], "display_name": r[2], "is_admin": bool(r[3]),
                    "is_owner": uid == str(user_scope.OWNER_USER_ID),
                    "today": _row_to_usage(r[4:9]), "window": _row_to_usage(r[9:14]),
                    "limit_units": limit, "unlimited": limit <= 0,
                    "month": _row_to_usage(r[17:22]),
                    "limits": eff,
                    "own_setting": user_setting(uid),
                    "days_active": int(r[15] or 0),
                    "last_active": r[16].isoformat() if r[16] else None,
                })
    except Exception as exc:
        print(f"[quota] warning: all_users_usage failed: {exc}", file=sys.stderr)
    finally:
        conn.close()
    return rows


def overall_usage(days: int = 7) -> dict:
    """Admin view: everyone's usage added up — today, the trailing window,
    how many people were active, and one row per day of the window (days
    with no activity included as zeros, oldest first) for a chart."""
    today_d = _utc_today()
    since = today_d - timedelta(days=max(1, days) - 1)
    by_day: dict = {}
    active_today = active_window = 0
    conn = _connect()
    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT day, SUM(input_tokens), SUM(cached_tokens), SUM(output_tokens), "
                    "       SUM(model_calls), SUM(runs), COUNT(DISTINCT user_id) "
                    "FROM usage_ledger WHERE day >= %s GROUP BY day",
                    (since,),
                )
                for r in cur.fetchall():
                    d = _row_to_usage(r[1:6])
                    d["users"] = int(r[6] or 0)
                    by_day[r[0]] = d
                cur.execute(
                    "SELECT COUNT(DISTINCT user_id) FROM usage_ledger WHERE day >= %s AND runs > 0", (since,)
                )
                active_window = int(cur.fetchone()[0] or 0)
        except Exception as exc:
            print(f"[quota] warning: overall_usage failed: {exc}", file=sys.stderr)
        finally:
            conn.close()
    daily = []
    for i in range(max(1, days)):
        day = since + timedelta(days=i)
        d = dict(by_day.get(day) or {**_EMPTY, "users": 0})
        d["day"] = day.isoformat()
        daily.append(d)
    window = {k: sum(int(d[k]) for d in daily) for k in ("input", "cached", "output", "calls", "runs")}
    window["units"] = _units_from_columns(window["input"], window["cached"], window["output"])
    window["cost"] = sum(float(d.get("cost") or 0) for d in daily)
    today_row = by_day.get(today_d) or {**_EMPTY, "users": 0}
    active_today = int(today_row.get("users") or 0)
    today_out = {k: today_row[k] for k in ("input", "cached", "output", "calls", "runs", "units", "cost")}
    return {
        "today": today_out,
        "window": window,
        "active_users_today": active_today,
        "active_users_window": active_window,
        "daily": daily,
    }


def month_breakdown() -> dict:
    """Admin view of the current UTC month: everyone's total, and for each
    person the usage and estimated cost of every day so far (days with no
    activity are zeros, oldest first), so the page can show who cost what on
    which day."""
    today_d = _utc_today()
    start = _month_start()
    days = [(start + timedelta(days=i)).isoformat() for i in range((today_d - start).days + 1)]
    index = {d: i for i, d in enumerate(days)}
    per_user: dict = {}
    conn = _connect()
    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT user_id, day, input_tokens, cached_tokens, output_tokens, model_calls, runs "
                    "FROM usage_ledger WHERE day >= %s AND day <= %s",
                    (start, today_d),
                )
                for r in cur.fetchall():
                    i = index.get(r[1].isoformat())
                    if i is None:
                        continue
                    rows = per_user.setdefault(str(r[0]), [None] * len(days))
                    rows[i] = _row_to_usage(r[2:7])
        except Exception as exc:
            print(f"[quota] warning: month_breakdown failed: {exc}", file=sys.stderr)
        finally:
            conn.close()

    def blank() -> dict:
        return {"input": 0, "cached": 0, "output": 0, "calls": 0, "runs": 0, "units": 0.0, "cost": 0.0}

    users = []
    totals = [blank() for _ in days]
    for uid, rows in per_user.items():
        daily = [dict(r) if r else blank() for r in rows]
        total = blank()
        for i, d in enumerate(daily):
            for k in total:
                total[k] += d[k]
                totals[i][k] += d[k]
        users.append({"user_id": uid, "daily": daily, "total": total})
    month_total = blank()
    for d in totals:
        for k in month_total:
            month_total[k] += d[k]
    next_first = (start + timedelta(days=32)).replace(day=1)
    return {
        "start": start.isoformat(),
        "days": days,
        "elapsed_days": len(days),
        "total_days": (next_first - start).days,
        "total": month_total,
        "daily": totals,
        "users": users,
    }


# ------------------------------------------------------------------ check
def check() -> None:
    """Raise ``QuotaExceeded`` when the effective user is over today's
    allowance. Production only; owner/admin exempt; fails OPEN."""
    if not enabled():
        return
    try:
        uid = user_scope.effective_user_id()
        if is_exempt(uid):
            return
        eff = effective(uid)
        limit = eff["daily_units"]
        month_limit = eff["monthly_units"]
        if limit <= 0 and month_limit <= 0:
            return
        used = today(uid, use_cache=True)["units"] if limit > 0 else 0.0
        month_used = this_month(uid, use_cache=True)["units"] if month_limit > 0 else 0.0
    except Exception as exc:
        print(f"[quota] warning: quota check failed open: {exc}", file=sys.stderr)
        return
    if month_limit > 0 and month_used >= month_limit:
        wait = seconds_until_month_reset()
        days_left = max(1, round(wait / 86400))
        raise QuotaExceeded(
            f"You've used this month's aanya allowance ({month_used:,.0f} of {month_limit:,.0f} units). "
            f"It resets in about {days_left} day{'s' if days_left != 1 else ''} (the 1st, UTC).",
            retry_after_s=wait, used=month_used, limit=month_limit,
        )
    if limit > 0 and used >= limit:
        wait = seconds_until_reset()
        hours = max(1, round(wait / 3600))
        raise QuotaExceeded(
            f"You've used today's aanya allowance ({used:,.0f} of {limit:,.0f} units). "
            f"It resets in about {hours} hour{'s' if hours != 1 else ''} (midnight UTC).",
            retry_after_s=wait, used=used, limit=limit,
        )


def _meter(used: float, limit: int, resets_in_s: int) -> dict | None:
    if limit <= 0:
        return None
    used = float(used)
    return {
        "used_units": round(used), "limit_units": int(limit),
        "remaining_units": max(0, round(limit - used)),
        "used_percent": round(min(100.0, used / limit * 100.0), 1),
        "remaining_percent": round(max(0.0, 100.0 - used / limit * 100.0), 1),
        "resets_in_s": int(resets_in_s),
    }


def summary(user_id=None) -> dict:
    """Everything the caller's ``GET /usage`` shows about their own quota."""
    uid = user_id if user_id is not None else user_scope.effective_user_id()
    exempt = False
    try:
        exempt = is_exempt(uid)
    except Exception:
        pass
    limited = enabled() and not exempt
    eff = effective(uid) if limited else {"mode": "off", "enabled": False, "daily_units": 0, **{f: 0 for f in LIMIT_FIELDS}}
    limit = eff["monthly_units"]     # the one allowance: per month
    t = today(uid)
    m = this_month(uid)
    unlimited = limit <= 0
    return {
        "user_id": str(uid),
        "enforced": limited,
        "day": _utc_today().isoformat(),
        "today": t,
        "this_month": m,
        "last_7_days": history(uid, 7),
        "limit_units": None if unlimited else limit,
        "remaining_units": None if unlimited else max(0.0, limit - m["units"]),
        "resets_in_s": seconds_until_month_reset(),
        # Only present when an operator set a daily backstop in the environment.
        "daily": _meter(t["units"], eff.get("daily_units", 0), seconds_until_reset()),
        "monthly": _meter(m["units"], eff["monthly_units"], seconds_until_month_reset()),
        "limits": eff,
    }
