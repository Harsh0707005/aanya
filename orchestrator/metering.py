"""metering: what every account actually spent, per provider and model.

The quota ledger (quota.py) counts only a run's own model calls, at one
model's price. The provider's bill is several times larger: helper calls
(the reviewer, the memory filter, the thinking decision, progress updates,
her self-started checks...), turns that fell back to a dearer model, the
coding agents, embeddings, speech and pictures were never counted.

This module counts all of it, at the one place each kind of spend passes
through:

  * every ``ModelProvider.complete()`` call, whoever makes it (hooked once in
    providers/base.py, so a new adapter or a new helper is counted for free);
  * each Claude Code and Cursor run, from the usage their own result event
    reports;
  * embeddings, speech-to-text, text-to-speech, pictures and video, at their
    call sites.

Rows are one per (person, day, provider, model, purpose), added up in memory
and written every few seconds by a background thread, so a model call never
waits on the database. Recording never raises.

Cost is tokens times a price table (``PRICES``; override with the
``AANYA_PRICES`` JSON env var). Claude Code reports its own dollar figure
(list price); under a subscription that is not what is billed, so the admin
page shows each person's SHARE of Claude Code and Cursor use as well.

On in production, off in dev unless ``AANYA_METERING=1``.
"""

from __future__ import annotations

import atexit
import contextvars
import json
import os
import sys
import threading
from datetime import datetime, timedelta, timezone

from . import db, deployment, user_scope

try:
    import psycopg  # noqa: F401
except Exception:  # pragma: no cover
    psycopg = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_spend (
    user_id UUID NOT NULL,
    day DATE NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    purpose TEXT NOT NULL,
    calls BIGINT NOT NULL DEFAULT 0,
    input_tokens BIGINT NOT NULL DEFAULT 0,
    cached_tokens BIGINT NOT NULL DEFAULT 0,
    cache_write_tokens BIGINT NOT NULL DEFAULT 0,
    output_tokens BIGINT NOT NULL DEFAULT 0,
    seconds DOUBLE PRECISION NOT NULL DEFAULT 0,
    units DOUBLE PRECISION NOT NULL DEFAULT 0,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day, provider, model, purpose)
);
"""
_SCHEMA_LOCK_KEY = 727001  # shared with every self-migrating module
_schema_ready = False
_schema_lock = threading.Lock()

# What a call was for. core.run sets it around its own model call; anything
# else that calls a model is a helper unless it says otherwise.
purpose: contextvars.ContextVar[str] = contextvars.ContextVar("aanya_metering_purpose", default="helper")

# Providers whose spend is a coding agent's, shown as a share of use.
AGENTS = ("claude_code", "cursor")

# USD per million tokens: (fresh input, cached input, cache write, output).
# Matched by the first key found inside the model name, so list the most
# specific first. Unknown models use their provider's "*" row.
PRICES: dict[str, dict[str, tuple[float, float, float, float]]] = {
    "deepseek": {"reasoner": (0.55, 0.14, 0.55, 2.19), "*": (0.14, 0.0028, 0.14, 0.28)},
    "openai": {
        "gpt-5-nano": (0.05, 0.005, 0.05, 0.40), "gpt-5-mini": (0.25, 0.025, 0.25, 2.00),
        "gpt-5": (1.25, 0.125, 1.25, 10.00), "gpt-4o-mini": (0.15, 0.075, 0.15, 0.60),
        "gpt-4o": (2.50, 1.25, 2.50, 10.00), "*": (1.25, 0.125, 1.25, 10.00),
    },
    "claude": {
        "haiku": (1.00, 0.10, 1.25, 5.00), "opus": (5.00, 0.50, 6.25, 25.00),
        "sonnet": (3.00, 0.30, 3.75, 15.00), "*": (3.00, 0.30, 3.75, 15.00),
    },
    "gemini": {"pro": (1.25, 0.125, 1.25, 10.00), "*": (0.30, 0.03, 0.30, 2.50)},
    "grok": {"*": (3.00, 0.75, 3.00, 15.00)},
    # Cursor does not publish a per-token price for its Auto model; this is
    # its listed Auto rate, used only to put a rough dollar figure on a share.
    "cursor": {"*": (1.25, 0.25, 1.25, 6.00)},
    "embeddings": {"*": (0.02, 0.02, 0.02, 0.0)},
}
# Things not priced by token: USD per unit.
UNIT_PRICES = {
    "stt_minute": 0.006,       # whisper-1, per minute of audio
    "tts_1k_chars": 0.015,     # gpt-4o-mini-tts, roughly, per 1,000 characters
    "image": 0.07,             # one generated picture
    "video_second": 0.05,      # one second of generated video
    "search": 0.025,           # one live web search through the model API
}


def enabled() -> bool:
    flag = os.environ.get("AANYA_METERING", "").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    return deployment.is_production() or flag in ("1", "true", "yes", "on")


def _overrides() -> dict:
    raw = os.environ.get("AANYA_PRICES", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return {str(k).lower(): tuple(float(x) for x in v) for k, v in data.items() if len(v) == 4}
    except Exception:
        return {}


def price_for(provider: str, model: str) -> tuple[float, float, float, float]:
    name = str(model or "").lower()
    for key, row in _overrides().items():
        if key in name or key == provider:
            return row
    table = PRICES.get(provider) or {}
    if provider == "deepseek" and "reasoner" not in name:
        # Honour the long-standing per-deployment override for the default model.
        try:
            from . import quota

            return (quota._price("input"), quota._price("cached"), quota._price("input"), quota._price("output"))
        except Exception:
            pass
    for key, row in table.items():
        if key != "*" and key in name:
            return row
    return table.get("*") or (0.0, 0.0, 0.0, 0.0)


def token_cost(provider: str, model: str, fresh: int, cached: int, cache_write: int, output: int) -> float:
    p_in, p_cached, p_write, p_out = price_for(provider, model)
    return (fresh * p_in + cached * p_cached + cache_write * p_write + output * p_out) / 1_000_000.0


def provider_key(provider_obj) -> str:
    name = type(provider_obj).__name__.lower()
    for known in ("deepseek", "openai", "gemini", "claude", "grok"):
        if known in name:
            return known
    return name.replace("provider", "") or "other"


# --------------------------------------------------------------- recording
_pending: dict[tuple, list] = {}
_pending_lock = threading.Lock()
_flusher: threading.Thread | None = None
_FLUSH_EVERY_S = 5.0
_FIELDS = ("calls", "input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens", "seconds", "units", "cost_usd")


def _add(provider: str, model: str, what: str, **amounts) -> None:
    key = (str(user_scope.effective_user_id()), datetime.now(timezone.utc).date(), provider, str(model or "")[:80], what)
    with _pending_lock:
        row = _pending.setdefault(key, [0.0] * len(_FIELDS))
        for i, field in enumerate(_FIELDS):
            row[i] += float(amounts.get(field) or 0)
    _ensure_flusher()


def _who_asked() -> str:
    """'helper' calls named after the module that made them ('helper: memory.retrieval'),
    so the admin page shows which background job the money went to."""
    what = purpose.get()
    if what != "helper":
        return what
    try:
        f = sys._getframe(2)
        while f is not None:
            name = f.f_globals.get("__name__", "")
            if name.startswith("orchestrator.") and ".tests." not in name and not name.startswith(("orchestrator.providers", "orchestrator.metering")):
                return "helper: " + name[len("orchestrator."):]
            f = f.f_back
    except Exception:
        pass
    return what


def record_call(provider: str, model: str, usage: dict | None, *, input_includes_cached: bool = True) -> None:
    """One model call. ``usage`` is the adapters' normalised
    {input, output, cache_read, cache_write}. OpenAI-shaped adapters count
    cached tokens inside ``input``; Claude's reports them beside it."""
    if not enabled():
        return
    try:
        usage = usage or {}
        cached = int(usage.get("cache_read") or 0)
        write = int(usage.get("cache_write") or 0)
        inp = int(usage.get("input") or 0)
        fresh = max(0, inp - cached) if input_includes_cached else inp
        out = int(usage.get("output") or 0)
        _add(provider, model, _who_asked(), calls=1, input_tokens=fresh, cached_tokens=cached,
             cache_write_tokens=write, output_tokens=out,
             cost_usd=token_cost(provider, model, fresh, cached, write, out))
    except Exception:
        pass


def record_agent(agent: str, model: str, *, fresh: int = 0, cached: int = 0, cache_write: int = 0,
                 output: int = 0, seconds: float = 0.0, cost_usd: float | None = None) -> None:
    """One Claude Code or Cursor run, from its own result event."""
    if not enabled():
        return
    try:
        cost = float(cost_usd) if cost_usd is not None else token_cost(agent if agent in PRICES else "claude", model, fresh, cached, cache_write, output)
        _add(agent, model or agent, "agent", calls=1, input_tokens=fresh, cached_tokens=cached,
             cache_write_tokens=cache_write, output_tokens=output, seconds=seconds, cost_usd=cost)
    except Exception:
        pass


def record_units(provider: str, model: str, kind: str, amount: float, *, what: str | None = None) -> None:
    """Spend that is not tokens: minutes of audio, characters spoken, pictures."""
    if not enabled():
        return
    try:
        _add(provider, model, what or kind, calls=1, units=float(amount),
             cost_usd=float(amount) * UNIT_PRICES.get(kind, 0.0))
    except Exception:
        pass


def record_speech(result, model: str = "whisper-1") -> None:
    """One transcription, by the length of audio the service says it heard."""
    try:
        seconds = float(getattr(result, "duration", None) or (result.get("duration") if isinstance(result, dict) else 0) or 0)
    except Exception:
        seconds = 0.0
    record_units("openai", model, "stt_minute", seconds / 60.0, what="speech-to-text")


def record_search(data, model: str) -> None:
    """One live web search through a model API: its tokens when the reply
    carries them, and the search itself."""
    try:
        u = (data or {}).get("usage") or {}
        inp, out = int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0)
        cached = int((u.get("input_tokens_details") or {}).get("cached_tokens") or 0)
        if not enabled():
            return
        fresh = max(0, inp - cached)
        _add("grok", model, "web search", calls=1, input_tokens=fresh, cached_tokens=cached, output_tokens=out,
             units=1, cost_usd=token_cost("grok", model, fresh, cached, 0, out) + UNIT_PRICES["search"])
    except Exception:
        pass


def record_tokens(provider: str, model: str, tokens: int, *, what: str) -> None:
    if not enabled():
        return
    try:
        _add(provider, model, what, calls=1, input_tokens=int(tokens),
             cost_usd=token_cost(provider, model, int(tokens), 0, 0, 0))
    except Exception:
        pass


def _connect():
    global _schema_ready
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    try:
        conn = db.connect(dsn, connect_timeout=5)
    except Exception:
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
            print(f"[metering] warning: could not prepare the table: {exc}", file=sys.stderr)
            try:
                conn.close()
            except Exception:
                pass
            return None
    return conn


def flush() -> int:
    """Write what has been added up. Returns the number of rows written."""
    with _pending_lock:
        if not _pending:
            return 0
        batch = dict(_pending)
        _pending.clear()
    conn = _connect()
    if conn is None:
        with _pending_lock:  # keep it for the next try
            for key, row in batch.items():
                have = _pending.setdefault(key, [0.0] * len(_FIELDS))
                for i, v in enumerate(row):
                    have[i] += v
        return 0
    try:
        with conn.cursor() as cur:
            for (uid, day, provider, model, what), row in batch.items():
                cur.execute(
                    "INSERT INTO usage_spend (user_id, day, provider, model, purpose, " + ", ".join(_FIELDS) + ") "
                    "VALUES (%s, %s, %s, %s, %s, " + ", ".join(["%s"] * len(_FIELDS)) + ") "
                    "ON CONFLICT (user_id, day, provider, model, purpose) DO UPDATE SET "
                    + ", ".join(f"{f} = usage_spend.{f} + EXCLUDED.{f}" for f in _FIELDS),
                    (uid, day, provider, model, what, *[int(v) if f.endswith("tokens") or f == "calls" else v for f, v in zip(_FIELDS, row)]),
                )
        conn.commit()
        return len(batch)
    except Exception as exc:
        print(f"[metering] warning: could not save usage: {exc}", file=sys.stderr)
        return 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _ensure_flusher() -> None:
    global _flusher
    if _flusher is not None and _flusher.is_alive():
        return
    with _pending_lock:
        if _flusher is not None and _flusher.is_alive():
            return

        def loop() -> None:
            stop = threading.Event()
            while not stop.wait(_FLUSH_EVERY_S):
                try:
                    flush()
                except Exception:
                    pass

        _flusher = threading.Thread(target=loop, name="aanya-metering", daemon=True)
        _flusher.start()


atexit.register(lambda: flush())


# ----------------------------------------------------------------- reading
def _blank() -> dict:
    return {"calls": 0, "input": 0, "cached": 0, "cache_write": 0, "output": 0, "seconds": 0.0, "units": 0.0, "cost": 0.0}


def _into(total: dict, row) -> None:
    for key, value in zip(("calls", "input", "cached", "cache_write", "output", "seconds", "units", "cost"), row):
        total[key] += float(value or 0) if key in ("seconds", "units", "cost") else int(value or 0)


def month_report(first_day=None, last_day=None) -> dict:
    """Everything spent in a period (default: this UTC month so far), by
    provider and by person, with each person's share of the coding agents."""
    flush()
    today = datetime.now(timezone.utc).date()
    start = first_day or today.replace(day=1)
    end = last_day or today
    rows = []
    earliest = None
    conn = _connect()
    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT user_id, provider, model, purpose, SUM(calls), SUM(input_tokens), SUM(cached_tokens), "
                    "SUM(cache_write_tokens), SUM(output_tokens), SUM(seconds), SUM(units), SUM(cost_usd) "
                    "FROM usage_spend WHERE day >= %s AND day <= %s GROUP BY 1, 2, 3, 4",
                    (start, end),
                )
                rows = cur.fetchall()
                cur.execute("SELECT MIN(day) FROM usage_spend")
                earliest = (cur.fetchone() or [None])[0]
        except Exception as exc:
            print(f"[metering] warning: report failed: {exc}", file=sys.stderr)
        finally:
            conn.close()

    providers: dict[str, dict] = {}
    people: dict[str, dict] = {}
    total = _blank()
    for uid, provider, model, what, *nums in rows:
        _into(total, nums)
        p = providers.setdefault(provider, {**_blank(), "models": {}, "purposes": {}})
        _into(p, nums)
        _into(p["models"].setdefault(model, _blank()), nums)
        _into(p["purposes"].setdefault(what, _blank()), nums)
        person = people.setdefault(str(uid), {**_blank(), "providers": {}})
        _into(person, nums)
        _into(person["providers"].setdefault(provider, _blank()), nums)

    def weight(d: dict) -> float:
        # A coding agent's use, as one number: tokens weighted the way they are
        # priced (fresh 1, cached 0.1, written 1.25, output 5).
        return d["input"] + 0.1 * d["cached"] + 1.25 * d["cache_write"] + 5 * d["output"]

    for agent in AGENTS:
        whole = weight(providers.get(agent) or _blank())
        for person in people.values():
            mine = person["providers"].get(agent)
            if mine is not None:
                mine["share"] = round(weight(mine) / whole, 4) if whole > 0 else 0.0
    for person in people.values():
        person["api_cost"] = sum(v["cost"] for k, v in person["providers"].items() if k not in AGENTS)
        person["agent_cost"] = sum(v["cost"] for k, v in person["providers"].items() if k in AGENTS)
    return {
        "start": start.isoformat(), "end": end.isoformat(),
        "counting_since": earliest.isoformat() if earliest else None,
        "complete": bool(earliest and earliest <= start),
        "total": total,
        "api_cost": sum(v["cost"] for k, v in providers.items() if k not in AGENTS),
        "agent_cost": sum(v["cost"] for k, v in providers.items() if k in AGENTS),
        "providers": providers,
        "users": [{"user_id": uid, **p} for uid, p in sorted(people.items(), key=lambda kv: -kv[1]["cost"])],
    }


def _days_ago(n: int):
    return datetime.now(timezone.utc).date() - timedelta(days=n)
