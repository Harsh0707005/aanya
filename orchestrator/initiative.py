"""Initiative: aanya comes up with things to do for a person, unasked.

A chatbot waits. This is the part of aanya that does not. Nothing here is a
scripted scenario (no "morning brief", no per-topic rule): there are three
general pieces and a few hard limits.

1. Interests. From what a person asks, aanya keeps a small list of what they
   currently want or like ("looking for an ML internship", "into Mexican food
   lately"). Each has a strength that rises when they come back to it, fades
   with time, and closes when the want is met.

2. A thinking pass. At irregular times she looks at the interests, what the
   person has been asking, the local time and what she already tried, and
   answers one open question: is anything worth doing for them right now?
   Usually no. When yes, she writes her own task.

3. Quiet work, then a second judgment. The task runs in the background with
   look-only tools. A second call decides whether the result is worth the
   person's attention; only then does she write to them, in one chat titled
   "From aanya", saying why she looked.

Their reaction feeds back: a reply strengthens the interest, silence weakens
it, and anything they say about it ("stop looking for internships") is read
by the next thinking pass.

The limits, which are the only fixed rules:
- at most AANYA_INITIATIVE_DAILY_MAX self-started tasks a day (default 2);
- self-started work can only look things up (see _ALLOWED_TOOLS);
- every message says where the idea came from;
- off switch per person (set_enabled) and for the process (AANYA_INITIATIVE).

AANYA_INITIATIVE = all (default: every person) | owner (the owner only) | off.
"""

from __future__ import annotations

import json
import os
import random
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

from . import db, user_scope

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS interests (
    id SERIAL PRIMARY KEY,
    user_key TEXT NOT NULL,
    topic TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'want',
    strength REAL NOT NULL DEFAULT 0.5,
    status TEXT NOT NULL DEFAULT 'active',
    first_seen TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_acted_at TIMESTAMPTZ,
    times_acted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS interests_user ON interests (user_key, status);
CREATE TABLE IF NOT EXISTS initiatives (
    id SERIAL PRIMARY KEY,
    user_key TEXT NOT NULL,
    interest_id INTEGER,
    title TEXT NOT NULL,
    brief TEXT NOT NULL,
    why TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    result TEXT,
    message TEXT,
    exchange_id INTEGER,
    reaction TEXT NOT NULL DEFAULT 'none',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS initiatives_user ON initiatives (user_key, created_at);
ALTER TABLE initiatives ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'lookup';
CREATE TABLE IF NOT EXISTS initiative_state (
    user_key TEXT PRIMARY KEY,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    seen_exchange_id INTEGER NOT NULL DEFAULT 0,
    last_think_at TIMESTAMPTZ,
    next_think_at TIMESTAMPTZ,
    conversation_id TEXT
);
ALTER TABLE initiative_state ADD COLUMN IF NOT EXISTS tz TEXT;
"""
_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001  # shared with every self-migrating module

CONVERSATION_TITLE = "From aanya"
CONVERSATION_SOURCE = "initiative"
MESSAGE_SOURCE = "aanya:initiative"   # the exchange that carries her unprompted message

_HALF_LIFE_DAYS = 21.0     # an interest nobody returns to loses half its strength in this long
_ACTIVE_FLOOR = 0.12       # below this it is no longer acted on (kept, and can come back)
_MAX_INTERESTS = 24
_REACTION_WAIT_H = 48.0    # a delivered note with no reply after this long counts as ignored
_WORK_TIMEOUT_S = 15 * 60
_POLL_S = 300.0

# The only tools a self-started run may use: looking things up and its own
# scratch notes. Everything else is excluded in code, so an idea of hers can
# never send, book, buy, post, run a command or touch the person's computer.
_ALLOWED_TOOLS = frozenset({
    "web_search", "search_memory", "search_knowledge", "list_knowledge",
    "global_knowledge", "task_note", "get_tool_schema",
})

# Looking in on the person's connected apps adds the app tools. They can only
# read there: confirmations.set_read_only refuses every app action whose name
# does not say it reads, whatever the model asks for.
_APP_TOOLS = frozenset({
    "composio_search_tools", "composio_get_tool_schemas", "composio_multi_execute_tool", "app_accounts",
})
_APPS_GAP_H = 2.5        # at least this long between two looks at their apps
_APPS_DAILY_MAX = 8      # and no more than this many looks a day

_run_lock = threading.Lock()   # one thinking pass at a time in this process


def mode() -> str:
    v = os.environ.get("AANYA_INITIATIVE", "all").strip().lower()
    return v if v in ("owner", "all", "off") else "all"


def _daily_max() -> int:
    try:
        return max(0, int(os.environ.get("AANYA_INITIATIVE_DAILY_MAX", "2")))
    except ValueError:
        return 2


# ----------------------------------------------------------------- storage

def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    global _schema_ready
    conn = None
    try:
        conn = db.connect(dsn, connect_timeout=5)
        if not _schema_ready:
            with _schema_lock:
                if not _schema_ready:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
                        cur.execute(_SCHEMA)
                    conn.commit()
                    _schema_ready = True
        return conn
    except Exception as exc:  # noqa: BLE001
        print(f"[initiative] warning: store unavailable: {exc}", file=sys.stderr)
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        return None


def _key() -> str:
    """The current person, as the key every row here is stored under."""
    return str(user_scope.effective_user_id())


def _now() -> datetime:
    return datetime.now(timezone.utc)


def effective_strength(strength: float, last_seen: datetime | None, now: datetime | None = None) -> float:
    """Stored strength faded by how long ago the person last showed it."""
    if last_seen is None:
        return float(strength)
    now = now or _now()
    if last_seen.tzinfo is None:
        last_seen = last_seen.replace(tzinfo=timezone.utc)
    days = max(0.0, (now - last_seen).total_seconds() / 86400.0)
    return float(strength) * (0.5 ** (days / _HALF_LIFE_DAYS))


def _interest_row(r) -> dict:
    d = {"id": r[0], "topic": r[1], "detail": r[2], "kind": r[3], "strength": float(r[4]),
         "status": r[5], "first_seen": r[6], "last_seen": r[7], "last_acted_at": r[8],
         "times_acted": r[9]}
    d["current"] = round(effective_strength(d["strength"], d["last_seen"]), 3)
    return d


_INTEREST_COLS = "id, topic, detail, kind, strength, status, first_seen, last_seen, last_acted_at, times_acted"


def list_interests(include_closed: bool = False) -> list[dict]:
    """The current person's interests, strongest first."""
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_INTEREST_COLS} FROM interests WHERE user_key = %s"
                + ("" if include_closed else " AND status = 'active'"),
                (_key(),),
            )
            rows = [_interest_row(r) for r in cur.fetchall()]
    except Exception as exc:  # noqa: BLE001
        print(f"[initiative] warning: could not read interests: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()
    rows.sort(key=lambda d: d["current"], reverse=True)
    return rows


def save_interest(topic: str, detail: str = "", kind: str = "want", strength: float = 0.6,
                  status: str = "active", interest_id: int | None = None) -> int | None:
    """Add an interest, or update one (by id, else by the same topic). Seeing
    it again counts as the person returning to it: last_seen moves to now."""
    topic = " ".join(str(topic or "").split())[:160]
    if not topic:
        return None
    detail = " ".join(str(detail or "").split())[:400]
    kind = kind if kind in ("want", "like", "ongoing") else "want"
    status = status if status in ("active", "met", "dropped") else "active"
    strength = min(1.0, max(0.0, float(strength)))
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            if interest_id is None:
                cur.execute("SELECT id FROM interests WHERE user_key = %s AND lower(topic) = lower(%s) "
                            "ORDER BY id DESC LIMIT 1", (_key(), topic))
                row = cur.fetchone()
                interest_id = row[0] if row else None
            if interest_id is not None:
                cur.execute(
                    "UPDATE interests SET topic = %s, detail = CASE WHEN %s <> '' THEN %s ELSE detail END, "
                    "kind = %s, strength = %s, status = %s, last_seen = now() "
                    "WHERE id = %s AND user_key = %s RETURNING id",
                    (topic, detail, detail, kind, strength, status, interest_id, _key()),
                )
                row = cur.fetchone()
                if row:
                    conn.commit()
                    return row[0]
            cur.execute("SELECT count(*) FROM interests WHERE user_key = %s AND status = 'active'", (_key(),))
            if status == "active" and cur.fetchone()[0] >= _MAX_INTERESTS:
                # Full: the weakest one makes room.
                cur.execute(
                    "UPDATE interests SET status = 'dropped' WHERE id = (SELECT id FROM interests "
                    "WHERE user_key = %s AND status = 'active' ORDER BY strength * "
                    "power(0.5, extract(epoch FROM now() - last_seen) / 86400.0 / %s) ASC LIMIT 1)",
                    (_key(), _HALF_LIFE_DAYS),
                )
            cur.execute(
                "INSERT INTO interests (user_key, topic, detail, kind, strength, status) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                (_key(), topic, detail, kind, strength, status),
            )
            new_id = cur.fetchone()[0]
        conn.commit()
        return new_id
    except Exception as exc:  # noqa: BLE001
        print(f"[initiative] warning: could not save interest: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def close_interest(interest_id: int, status: str = "dropped") -> bool:
    """Stop acting on an interest ('dropped': they don't want it; 'met': done)."""
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE interests SET status = %s WHERE id = %s AND user_key = %s",
                        (status if status in ("met", "dropped") else "dropped", int(interest_id), _key()))
            ok = cur.rowcount > 0
        conn.commit()
        return ok
    except Exception:  # noqa: BLE001
        return False
    finally:
        conn.close()


def _nudge(cur, interest_id: int | None, delta: float) -> None:
    if interest_id is None:
        return
    cur.execute("UPDATE interests SET strength = LEAST(1.0, GREATEST(0.0, strength + %s)) "
                "WHERE id = %s AND user_key = %s", (delta, interest_id, _key()))


def get_state() -> dict:
    conn = _connect()
    blank = {"enabled": True, "seen_exchange_id": 0, "last_think_at": None, "next_think_at": None,
             "conversation_id": None, "tz": None}
    if conn is None:
        return blank
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT enabled, seen_exchange_id, last_think_at, next_think_at, conversation_id, tz "
                        "FROM initiative_state WHERE user_key = %s", (_key(),))
            r = cur.fetchone()
        if not r:
            return blank
        return {"enabled": bool(r[0]), "seen_exchange_id": int(r[1] or 0), "last_think_at": r[2],
                "next_think_at": r[3], "conversation_id": r[4], "tz": r[5]}
    except Exception:  # noqa: BLE001
        return blank
    finally:
        conn.close()


def _set_state(**fields) -> None:
    allowed = {"enabled", "seen_exchange_id", "last_think_at", "next_think_at", "conversation_id", "tz"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return
    conn = _connect()
    if conn is None:
        return
    try:
        cols = list(fields)
        with conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO initiative_state (user_key, {', '.join(cols)}) "
                f"VALUES (%s, {', '.join(['%s'] * len(cols))}) "
                f"ON CONFLICT (user_key) DO UPDATE SET "
                + ", ".join(f"{c} = EXCLUDED.{c}" for c in cols),
                (_key(), *[fields[c] for c in cols]),
            )
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        print(f"[initiative] warning: could not save state: {exc}", file=sys.stderr)
    finally:
        conn.close()


def set_enabled(enabled: bool) -> None:
    _set_state(enabled=bool(enabled))


def recent_initiatives(days: int = 14, limit: int = 20) -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT i.id, i.interest_id, i.title, i.why, i.status, i.message, i.reaction, i.created_at, "
                "i.exchange_id, n.topic FROM initiatives i LEFT JOIN interests n ON n.id = i.interest_id "
                "WHERE i.user_key = %s AND i.created_at > now() - make_interval(days => %s) "
                "ORDER BY i.id DESC LIMIT %s", (_key(), int(days), int(limit)))
            return [{"id": r[0], "interest_id": r[1], "title": r[2], "why": r[3], "status": r[4],
                     "message": r[5], "reaction": r[6], "created_at": r[7], "exchange_id": r[8],
                     "topic": r[9]} for r in cur.fetchall()]
    except Exception:  # noqa: BLE001
        return []
    finally:
        conn.close()


def _started_today(kind: str = "lookup") -> int:
    conn = _connect()
    if conn is None:
        return 10 ** 6   # no store: never start work we could not record
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM initiatives WHERE user_key = %s AND kind = %s "
                        "AND created_at > now() - interval '24 hours'", (_key(), kind))
            return int(cur.fetchone()[0])
    except Exception:  # noqa: BLE001
        return 10 ** 6
    finally:
        conn.close()


def _last_apps_look() -> datetime | None:
    """When she last looked in on their connected apps on her own."""
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT max(created_at) FROM initiatives WHERE user_key = %s AND kind = 'apps'", (_key(),))
            row = cur.fetchone()
            return row[0] if row else None
    except Exception:  # noqa: BLE001
        return None
    finally:
        conn.close()


def _apps_due(looked: datetime | None) -> bool:
    """Whether enough time has passed to look in on their apps again. The
    timing is decided here; the model only decides what to look for."""
    if looked is not None and _now() - looked < timedelta(hours=_APPS_GAP_H):
        return False
    return _started_today("apps") < _APPS_DAILY_MAX


def connected_apps() -> list[str]:
    """The apps this person has connected, as plain labels ("Gmail (Personal)").
    Whatever they are: nothing here knows one kind of app from another."""
    try:
        from . import composio_link

        if not composio_link.configured():
            return []
        out = []
        for slug, rows in sorted(composio_link._accounts().items()):
            names = [str(r.get("name") or "") for r in rows if r.get("status") == "connected"]
            if names:
                out.append(f"{composio_link.app_name(slug)} ({', '.join(n for n in names if n) or 'connected'})")
        return out
    except Exception:  # noqa: BLE001
        return []


# ------------------------------------------------------- what the person said

_NOT_THEIR_WORDS = ("task:", "schedule:", "watcher:", "initiative:", "ephemeral", "aanya:")


def _requests_since(exchange_id: int, limit: int = 40) -> list[dict]:
    """What the person themselves asked after `exchange_id`, oldest first."""
    conn = _connect()
    if conn is None:
        return []
    try:
        scope_sql, scope_params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT id, query, created_at, conversation_id, source FROM exchanges "
                f"WHERE {scope_sql} AND id > %s AND query <> '' ORDER BY id DESC LIMIT %s",
                (*scope_params, int(exchange_id), int(limit) * 3),
            )
            rows = cur.fetchall()
    except Exception as exc:  # noqa: BLE001
        print(f"[initiative] warning: could not read requests: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()
    out = []
    for r in rows:
        if str(r[4] or "").startswith(_NOT_THEIR_WORDS):
            continue
        out.append({"id": r[0], "query": r[1], "created_at": r[2], "conversation_id": r[3]})
        if len(out) >= limit:
            break
    return list(reversed(out))


def _settle_reactions() -> None:
    """Read how the person took earlier notes: a reply in her chat after a note
    strengthens that interest; no reply after two days weakens it."""
    conn = _connect()
    if conn is None:
        return
    try:
        scope_sql, scope_params = user_scope.scope_clause()
        with conn.cursor() as cur:
            cur.execute("SELECT i.id, i.interest_id, i.exchange_id, i.finished_at, s.conversation_id "
                        "FROM initiatives i LEFT JOIN initiative_state s ON s.user_key = i.user_key "
                        "WHERE i.user_key = %s AND i.status = 'delivered' AND i.reaction = 'none'", (_key(),))
            for iid, interest_id, exchange_id, finished_at, conv in cur.fetchall():
                replied = False
                if conv and exchange_id:
                    cur.execute(
                        f"SELECT 1 FROM exchanges WHERE {scope_sql} AND conversation_id = %s AND id > %s "
                        f"AND query <> '' LIMIT 1", (*scope_params, conv, exchange_id))
                    replied = cur.fetchone() is not None
                if replied:
                    cur.execute("UPDATE initiatives SET reaction = 'engaged' WHERE id = %s", (iid,))
                    _nudge(cur, interest_id, +0.15)
                elif finished_at and (_now() - finished_at).total_seconds() > _REACTION_WAIT_H * 3600:
                    cur.execute("UPDATE initiatives SET reaction = 'ignored' WHERE id = %s", (iid,))
                    _nudge(cur, interest_id, -0.15)
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        print(f"[initiative] warning: could not settle reactions: {exc}", file=sys.stderr)
    finally:
        conn.close()


# ------------------------------------------------------------ the two judgments

_THINK_SYSTEM = """You are the part of a personal assistant (aanya) that decides, on her own, whether to go and do something useful for the person she works for. Nobody has asked for anything right now.

You get: the local time, what she knows of where they are, her current list of the person's INTERESTS, what the person has ASKED recently (their own words), the APPS they have connected to her, and what she already did on her own lately and how they took it.

Do two things and answer with one JSON object.

1. Keep the interests list true. An interest is something this person currently WANTS (an internship, a flat, a cheaper flight, a gift idea), LIKES (a cuisine, a band, a sport, a kind of film) or has ONGOING (a job search, a trip being planned, a product launch). Infer them from what they asked: someone who asked to find internships wants an internship; someone who asked about Mexican restaurants twice likes Mexican food.
- Not interests: one-off facts, a chore that is finished, anything about how the assistant itself works, and guesses with nothing behind them.
- "interests" lists only what is NEW or CHANGED: give "id" for an existing one (null for a new one), "topic" (a few plain words), "detail" (the specifics that matter: field, city, budget, dates, tastes), "kind" (want | like | ongoing), "strength" 0 to 1 (how much it seems to matter and how recently), "status" (active | met | dropped). Mark met when they got what they wanted; dropped when they said to stop or lost interest.

2. Decide whether to act now. "act" is null unless there is ONE thing worth going to look up for them now, with a real chance of turning up something new or useful that they would thank her for: new openings since they last looked, a place near them that fits a taste, a date or price that has moved, a next step on something they left unfinished.
- Most of the time the answer is null. Doing nothing is the normal outcome.
- She can only LOOK THINGS UP (web search and her own notes). Never propose anything that sends, books, buys, posts, messages someone or changes anything.
- Do not repeat something she did in the last few days unless there is reason to think it changed. If they ignored her last notes about a topic, leave that topic alone.
- Never act on something sensitive they did not raise as a want (health, money trouble, relationships, legal matters).
- Their connected apps are a second reason to act, and need no interest behind them. They connected those apps so that she can keep an eye on them. The APPS section says whether a look is DUE. When it says a look is due, do it: "act" is the apps look, and the usual "mostly null" does not apply (the one exception is a lookup for an interest that is clearly more pressing right now). When it says a look is not due, do not propose one. She looks to see whether anything new there needs them: whatever "needs them" means for that kind of app (something waiting on an answer, something happening soon, something due or overdue, something that changed, broke or was assigned to them). Work out from the app what is worth checking; do not limit yourself to any one kind of app. For this, "act" has "kind": "apps", "interest_id": null, "topic": "connected apps", and a "brief" that names which of the listed apps to read and what to look for in each. She only reads; she never replies, accepts, edits or changes anything there. Do not look in again when the list says she looked very recently, and skip apps where there is plainly nothing to watch.
- When acting: "act" = {"kind": "lookup" (or "apps" as above), "interest_id": id or null, "topic": the interest's topic, "title": a short label, "brief": a complete instruction to a researcher saying exactly what to look for and what a good result would contain, "why": one sentence, in her voice to the person, saying what they said or did that made her look (for example "You were looking for ML internships last week")}.

Answer with JSON only: {"interests": [...], "act": null or {...}}"""

_JUDGE_SYSTEM = """You are aanya, a personal assistant. You went and looked something up for the person on your own, without being asked. Decide whether what you found is worth their attention, and if so write the note.

Tell them only when there is something concrete and new that they can use: specific openings, places, prices, dates, links or a clear next step. If the search found nothing, nothing new, or only general information they could have guessed, do not tell them.

When you were looking in on their own connected apps, the bar is whether it needs THEM, soon: someone waiting on their answer, something starting or due shortly, something that failed or changed and affects them. Routine mail, newsletters, receipts, automatic notices and things already dealt with are not worth a note. If several things qualify, give the most pressing first. Start that note with the thing itself, not with why you looked.

The note, when you write one:
- starts with why you looked, from the reason given (what they said or did);
- gives the finds plainly: names, what makes each fit, links as markdown when you have them; at most five;
- says only what the findings support, and says it if something is uncertain;
- ends with one short offer of a next step you could take;
- is a short chat message in the first person, under 120 words, no headings, no dashes used as punctuation, no mention of tools, searches or how you work. Give the one or two best finds in full and name the rest in a line; they can ask for more.

Answer with JSON only: {"tell": true or false, "message": "the note, or empty"}"""


def _ask_json(system: str, content: str, role: str = "judgment") -> dict | None:
    """One model call that must answer with a JSON object. A provider that
    refuses the call (no credits, bad key) is skipped for a while and the next
    one is tried, the same as a chat turn does."""
    from .config import mark_provider_unhealthy, provider_for_role, provider_key
    from .memory.consolidate import _parse_json
    from .providers.base import Message

    for _attempt in range(3):
        provider = None
        try:
            provider = provider_for_role(role)
            res = provider.complete([Message(role="user", content=content)], system=system)
            data = _parse_json(res.content or "")
            return data if isinstance(data, dict) else None
        except Exception as exc:  # noqa: BLE001
            print(f"[initiative] warning: model call failed: {type(exc).__name__}: {str(exc)[:160]}", file=sys.stderr)
            try:
                from . import provider_errors

                key = provider_key(provider) if provider is not None else None
                if key is None or provider_errors.classify(exc) is None:
                    return None
                mark_provider_unhealthy(key)
            except Exception:  # noqa: BLE001
                return None
    return None


_tz_seen: dict[str, str] = {}


def note_timezone(tz: str | None) -> None:
    """Remember the time zone the person's own device reports (sent with each
    message), so "daytime" means THEIR day, not the server's. Written only
    when it changes."""
    tz = str(tz or "").strip()
    if not tz or len(tz) > 64:
        return
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(tz)
        key = _key()
    except Exception:  # noqa: BLE001
        return
    if _tz_seen.get(key) == tz:
        return
    _tz_seen[key] = tz
    _set_state(tz=tz)


def _local_now() -> datetime:
    """Now in the person's own time zone: the one in their profile, else the
    one their device last reported, else the server's."""
    from zoneinfo import ZoneInfo

    names = []
    uid = user_scope.current_user_id()
    if uid is not None and not user_scope.is_owner_identity(uid):
        try:
            from . import auth_store

            names.append((auth_store.get_profile(uid) or {}).get("timezone"))
        except Exception:  # noqa: BLE001
            pass
    names.append(get_state().get("tz"))
    for name in names:
        if name:
            try:
                return datetime.now(ZoneInfo(name))
            except Exception:  # noqa: BLE001
                continue
    return datetime.now().astimezone()


def _person_facts() -> tuple[str, datetime]:
    """(a line about who and where they are, their local time now)."""
    line, local = "", _local_now()
    uid = user_scope.current_user_id()
    if uid is not None and not user_scope.is_owner_identity(uid):
        try:
            from . import auth_store

            p = auth_store.get_profile(uid) or {}
            name = p.get("display_name") or ""
            place = ", ".join(x for x in (p.get("city"), p.get("country")) if x)
            line = "; ".join(x for x in (f"name: {name}" if name else "", f"lives in {place}" if place else "") if x)
        except Exception:  # noqa: BLE001
            pass
    if not line:
        try:
            from .memory import retrieval

            line = (retrieval.relevant_memories("where the user lives, their city and country", rerank=False) or "")[:600]
        except Exception:  # noqa: BLE001
            line = ""
    return line, local


def _when(stamp) -> str:
    if not stamp:
        return "?"
    days = (_now() - (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc))).total_seconds() / 86400
    return "today" if days < 1 else ("yesterday" if days < 2 else f"{int(days)} days ago")


def _think_input(interests: list[dict], requests: list[dict], done: list[dict], person: str, local: datetime,
                 apps: list[str] | None = None, apps_looked: datetime | None = None) -> str:
    parts = [f"Local time: {local.strftime('%A %d %B %Y, %H:%M')}"]
    if person:
        parts.append("About them: " + person)
    parts.append("INTERESTS (id, kind, current strength, topic: detail; last came up; times she acted on it):\n" + (
        "\n".join(f"- #{i['id']} {i['kind']} {i['current']:.2f} {i['topic']}: {i['detail'] or '-'}; "
                  f"{_when(i['last_seen'])}; {i['times_acted']}" for i in interests) or "(none yet)"))
    parts.append("WHAT THEY ASKED RECENTLY (oldest first):\n" + (
        "\n".join(f"- [{_when(r['created_at'])}] {' '.join(str(r['query']).split())[:300]}" for r in requests)
        or "(nothing new since she last thought about this)"))
    if apps:
        parts.append("APPS THEY HAVE CONNECTED (she can read these, never change them): " + "; ".join(apps)
                     + "\nShe last looked in on them: " + (_when(apps_looked) if apps_looked else "never")
                     + "\nA look is " + ("DUE now." if _apps_due(apps_looked) else "not due yet."))
    parts.append("WHAT SHE DID ON HER OWN LATELY (when; what; outcome; how they took it):\n" + (
        "\n".join(f"- {_when(d['created_at'])}; {d['title']} ({d.get('topic') or 'no topic'}); "
                  f"{'told them' if d['status'] == 'delivered' else 'found nothing worth telling' if d['status'] == 'silent' else d['status']}; "
                  f"{d['reaction'] if d['status'] == 'delivered' else '-'}" for d in done) or "(nothing)"))
    return "\n\n".join(parts)


# ------------------------------------------------------------------ the pass

def _allowed() -> bool:
    m = mode()
    if m == "off":
        return False
    if m == "all":
        return True
    uid = user_scope.current_user_id()
    return uid is None or user_scope.is_owner(uid)


def _excluded_tools() -> set[str]:
    from .tools.registry import registered_names

    return set(registered_names()) - _ALLOWED_TOOLS


def _excluded_tools_for(kind: str) -> set[str]:
    excluded = _excluded_tools()
    return excluded - _APP_TOOLS if kind == "apps" else excluded


def _do_work(initiative_id: int, title: str, brief: str, kind: str = "lookup", since: datetime | None = None) -> str:
    """Run her own task with look-only tools; return what it found ('' on failure)."""
    from . import confirmations
    from .core import run as core_run

    cancel = threading.Event()
    timer = threading.Timer(_WORK_TIMEOUT_S, cancel.set)
    timer.daemon = True
    timer.start()
    request = (
        "You are doing this on your own initiative for the person you work for; nobody asked "
        "just now, and nobody is waiting. You can only look things up. Do not try to send, book, "
        "buy, post or change anything.\n\n"
        f"{brief}\n\n"
        "Report what you found, concretely: names, what each is, dates, prices, links. If there is "
        "nothing new or nothing worth their time, say exactly that in one line."
    )
    if kind == "apps":
        window = since.strftime("%d %B %Y %H:%M UTC") if since else "the last day"
        request = (
            "You are looking in on the apps the person connected to you, on your own; nobody asked "
            "just now, and nobody is waiting. You may only READ from those apps. Do not reply, send, "
            "accept, edit, mark, archive, delete or change anything in them: anything that is not a "
            "read will be refused.\n\n"
            f"{brief}\n\n"
            f"Look only at what is new since {window}. Use the app tools to find the right read "
            "actions for each app, and name the account when an app has more than one.\n\n"
            "Report only what needs the person soon, concretely: who or what, when, and what it asks "
            "of them. Leave out routine and automatic items. If nothing needs them, say exactly that "
            "in one line."
        )
    read_only = confirmations.set_read_only(True)
    try:
        return core_run(request, source=f"initiative:{initiative_id}:{title}",
                        exclude_tools=_excluded_tools_for(kind), cancel_event=cancel) or ""
    except Exception as exc:  # noqa: BLE001
        print(f"[initiative] work failed: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
        return ""
    finally:
        confirmations.reset_read_only(read_only)
        timer.cancel()


def conversation_id(create: bool = True) -> str | None:
    """The person's one "From aanya" chat (made on first use)."""
    from . import conversations as conv

    cid = get_state().get("conversation_id")
    if cid and conv.get_conversation(cid):
        return cid
    if not create:
        return None
    cid = conv.create_conversation(CONVERSATION_TITLE, source=CONVERSATION_SOURCE)
    if cid:
        conv.set_conversation_title(cid, CONVERSATION_TITLE, source="user")   # never auto-renamed
        _set_state(conversation_id=cid)
    return cid


def deliver(message: str, title: str = "") -> tuple[str | None, int | None]:
    """Put a note from aanya into the person's "From aanya" chat and tell any
    open app. Returns (conversation id, exchange id)."""
    from . import conversations as conv
    from .logging_store import log_exchange

    cid = conversation_id()
    if not cid:
        return None, None
    try:
        from .humanise import auto as _humanise

        message = _humanise.polish_reply(message)
    except Exception:  # noqa: BLE001
        pass
    exchange_id = log_exchange("aanya", "initiative", "", message, source=MESSAGE_SOURCE, conversation_id=cid)
    conv.touch_conversation(cid)
    try:
        from . import ws_hub

        ws_hub.send_to_user(user_scope.effective_user_id(), {
            "type": "initiative", "conversation_id": cid, "title": title or CONVERSATION_TITLE,
            "text": message[:400], "exchange_id": exchange_id,
        })
    except Exception:  # noqa: BLE001
        pass
    try:
        # The app may be closed: her note also goes to the phone.
        from . import push

        push.send_later(str(user_scope.effective_user_id()), title or "aanya", message, conversation_id=cid, kind="initiative")
    except Exception:  # noqa: BLE001
        pass
    return cid, exchange_id


def _next_think(active: bool, watching: bool = False) -> datetime:
    """Irregular on purpose: 2-5 hours while there is something to think about,
    6-12 when there is not, and 1-2.5 when there are connected apps to keep an eye on."""
    lo, hi = (1.0, 2.5) if watching else (2.0, 5.0) if active else (6.0, 12.0)
    return _now() + timedelta(hours=random.uniform(lo, hi))


def think(force: bool = False) -> dict:
    """One thinking pass for the current person. Returns what happened:
    {"ran": bool, "reason": str, "interests": n, "acted": title or None, "told": bool}."""
    out = {"ran": False, "reason": "", "interests": 0, "acted": None, "told": False}
    if not _allowed():
        out["reason"] = "not enabled for this person"
        return out
    state = get_state()
    if not state["enabled"]:
        out["reason"] = "switched off"
        return out
    if not _run_lock.acquire(blocking=False):
        out["reason"] = "already thinking"
        return out
    try:
        from . import busy_marker

        with busy_marker.busy():
            return _think_locked(state, out, force)
    finally:
        _run_lock.release()


def _think_locked(state: dict, out: dict, force: bool) -> dict:
    person, local = _person_facts()
    if not force and not (8 <= local.hour < 22):
        out["reason"] = "their night"
        _set_state(next_think_at=_now() + timedelta(hours=2))
        return out
    _settle_reactions()
    interests = list_interests()
    requests = _requests_since(state["seen_exchange_id"])
    done = recent_initiatives()
    apps = connected_apps()
    apps_looked = _last_apps_look() if apps else None
    if not interests and not requests and not apps:
        out["reason"] = "nothing to go on yet"
        _set_state(last_think_at=_now(), next_think_at=_next_think(False))
        return out

    decision = _ask_json(_THINK_SYSTEM, _think_input(interests, requests, done, person, local, apps, apps_looked))
    out["ran"] = True
    if decision is None:
        out["reason"] = "could not decide"
        _set_state(last_think_at=_now(), next_think_at=_next_think(bool(interests), bool(apps)))
        return out

    known = {i["id"] for i in interests}
    for item in decision.get("interests") or []:
        if not isinstance(item, dict) or not item.get("topic"):
            continue
        iid = item.get("id") if item.get("id") in known else None
        try:
            strength = float(item.get("strength", 0.6))
        except (TypeError, ValueError):
            strength = 0.6
        save_interest(item["topic"], item.get("detail") or "", item.get("kind") or "want",
                      strength, item.get("status") or "active", interest_id=iid)
    if requests:
        _set_state(seen_exchange_id=max(r["id"] for r in requests))
    interests = list_interests()
    out["interests"] = len(interests)
    _set_state(last_think_at=_now(), next_think_at=_next_think(bool(interests), bool(apps)))

    act = decision.get("act")
    if not isinstance(act, dict) or not act.get("brief") or not act.get("title"):
        out["reason"] = "nothing worth doing now"
        return out
    kind = "apps" if str(act.get("kind") or "").strip().lower() == "apps" else "lookup"
    if kind == "apps":
        # Looking in on their apps has its own pace, kept in code: not too often, whatever was decided.
        if not apps:
            out["reason"] = "no apps are connected"
            return out
        if apps_looked and _now() - apps_looked < timedelta(hours=_APPS_GAP_H):
            out["reason"] = "looked at their apps a little while ago"
            return out
        if not _apps_due(apps_looked):
            out["reason"] = "looked at their apps enough for today"
            return out
        if not str(act.get("why") or "").strip():
            act["why"] = "You connected these apps, so I looked in on them."
    elif _started_today() >= _daily_max():
        out["reason"] = "daily limit reached"
        return out
    why = " ".join(str(act.get("why") or "").split())
    if not why:
        out["reason"] = "no reason given, so not started"   # every note must say where it came from
        return out
    interest_id = act.get("interest_id") if act.get("interest_id") in {i["id"] for i in interests} else None
    if kind == "apps":
        interest_id = None
    elif interest_id is None and act.get("topic"):
        interest_id = next((i["id"] for i in interests if i["topic"].lower() == str(act["topic"]).lower()), None)
    if interest_id is not None and next((i for i in interests if i["id"] == interest_id), {}).get("current", 1) < _ACTIVE_FLOOR:
        out["reason"] = "that interest has faded"
        return out

    title = " ".join(str(act["title"]).split())[:80]
    initiative_id = _record_start(interest_id, title, str(act["brief"]), why, kind)
    if initiative_id is None:
        out["reason"] = "could not record the work, so not started"
        return out
    out["acted"] = title
    print(f"[initiative] started on her own: {title} ({why})", file=sys.stderr, flush=True)
    since = (apps_looked or _now() - timedelta(hours=24)) if kind == "apps" else None
    result = (_do_work(initiative_id, title, str(act["brief"]), kind, since) if kind == "apps"
              else _do_work(initiative_id, title, str(act["brief"])))
    if not result.strip() or result.strip() == "(cancelled)":
        _record_finish(initiative_id, "failed", result, None, None)
        out["reason"] = "the work did not finish"
        return out
    looked_at = "their own connected apps" if kind == "apps" else "the web"
    verdict = _ask_json(_JUDGE_SYSTEM, f"WHERE YOU LOOKED: {looked_at}\n\nWHY YOU LOOKED: {why}\n\nWHAT YOU SET OUT TO FIND: {act['brief']}\n\n"
                                       f"WHAT YOU FOUND:\n{result[:12000]}")
    message = (verdict or {}).get("message") if verdict else ""
    if not verdict or not verdict.get("tell") or not str(message or "").strip():
        _record_finish(initiative_id, "silent", result, None, None)
        out["reason"] = "found nothing worth telling"
        return out
    _cid, exchange_id = deliver(str(message).strip(), title)
    _record_finish(initiative_id, "delivered" if exchange_id else "failed", result, str(message).strip(), exchange_id)
    out["told"] = bool(exchange_id)
    out["reason"] = "told them" if exchange_id else "could not deliver"
    return out


def _record_start(interest_id, title: str, brief: str, why: str, kind: str = "lookup") -> int | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO initiatives (user_key, interest_id, title, brief, why, kind) "
                        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id", (_key(), interest_id, title, brief, why, kind))
            new_id = cur.fetchone()[0]
            if interest_id is not None:
                cur.execute("UPDATE interests SET last_acted_at = now(), times_acted = times_acted + 1 "
                            "WHERE id = %s AND user_key = %s", (interest_id, _key()))
        conn.commit()
        return new_id
    except Exception as exc:  # noqa: BLE001
        print(f"[initiative] warning: could not record start: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def _record_finish(initiative_id: int, status: str, result: str, message: str | None, exchange_id: int | None) -> None:
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("UPDATE initiatives SET status = %s, result = %s, message = %s, exchange_id = %s, "
                        "finished_at = now() WHERE id = %s AND user_key = %s",
                        (status, (result or "")[:20000], message, exchange_id, initiative_id, _key()))
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        print(f"[initiative] warning: could not record finish: {exc}", file=sys.stderr)
    finally:
        conn.close()


# ----------------------------------------------------------- background loop

def _active_people(days: int = 7) -> list:
    """User ids (None = the owner's unowned rows) who asked something lately."""
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT user_id FROM exchanges WHERE created_at > now() - make_interval(days => %s) "
                "AND query <> '' AND (source IS NULL OR source !~ '^(task|schedule|watcher|initiative|ephemeral|aanya):?')",
                (int(days),))
            return [r[0] for r in cur.fetchall()]
    except Exception as exc:  # noqa: BLE001
        print(f"[initiative] warning: could not list people: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def tick() -> int:
    """Think for everyone who is due. Returns how many passes ran."""
    if mode() == "off":
        return 0
    ran = 0
    for uid in _active_people():
        try:
            with user_scope.acting_as(uid):
                if not _allowed():
                    continue
                state = get_state()
                due = state["next_think_at"]
                if not state["enabled"] or (due is not None and due > _now()):
                    continue
                result = think()
                ran += int(bool(result.get("ran")))
        except Exception as exc:  # noqa: BLE001
            print(f"[initiative] pass failed for one person: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
    return ran


_started = False


def start_background() -> None:
    """Run the thinking loop in a daemon thread (server.main only)."""
    global _started
    if _started or mode() == "off":
        return
    _started = True

    def _loop():
        time.sleep(90)   # let the server settle after start
        while True:
            try:
                tick()
            except Exception as exc:  # noqa: BLE001
                print(f"[initiative] loop error: {exc}", file=sys.stderr)
            time.sleep(_POLL_S)

    threading.Thread(target=_loop, name="initiative", daemon=True).start()
    print(f"[initiative] thinking loop started (mode: {mode()}, at most {_daily_max()} a day per person)",
          file=sys.stderr, flush=True)


def overview() -> dict:
    """Everything the app shows about this for the current person."""
    state = get_state()
    return {
        "available": _allowed(),
        "enabled": bool(state["enabled"]),
        "conversation_id": state.get("conversation_id"),
        "daily_max": _daily_max(),
        "interests": [{"id": i["id"], "topic": i["topic"], "detail": i["detail"], "kind": i["kind"],
                       "strength": i["current"], "last_seen": i["last_seen"].isoformat() if i["last_seen"] else None,
                       "times_acted": i["times_acted"], "fading": i["current"] < _ACTIVE_FLOOR}
                      for i in list_interests()],
        "recent": [{"id": d["id"], "title": d["title"], "why": d["why"], "status": d["status"],
                    "reaction": d["reaction"], "topic": d["topic"],
                    # What she told them, for a client that shows her notes
                    # outside the chat (the phone's home screen).
                    "message": d["message"] if d["status"] == "delivered" else None,
                    "created_at": d["created_at"].isoformat() if d["created_at"] else None}
                   for d in recent_initiatives()],
    }
