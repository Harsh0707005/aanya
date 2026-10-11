"""Waitlist: people who want aanya before it is open to them.

``POST /waitlist`` is public (the static site at doitaanya.com calls it):
name, email and the operating systems they use. A first-time join is stored,
the person gets a thank-you email, and the operator (``AANYA_WAITLIST_NOTIFY_TO``,
default owner@example.com) gets a note with the details. Joining again
with the same email updates the row and sends nothing, so the endpoint can't
be used to send someone repeated mail.

Abuse limits for a public endpoint that sends email: a per-IP window
(``_RATE_MAX`` joins per ``_RATE_WINDOW_S``), a hidden ``website`` field that
real visitors never fill (a filled one is answered as success and dropped),
and one email per address ever.

Founding offer: the first ``FOUNDING_LIMIT`` people to join (200, override
with ``AANYA_WAITLIST_FOUNDING_LIMIT``) get one month free and 30% off for
life once aanya is released. A person's place is their join order (rows are
never deleted, so it doesn't change), the welcome email says so when they are
within the limit, and ``GET /waitlist/offer`` (public) tells the site whether
places are left.

``GET /admin/waitlist`` is admin-only: the list, newest first, with counts per
operating system.

Self-migrating, best-effort store like the others. Global (not per user), and
not part of state sync: the list lives on the server the site talks to.
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time
from collections import deque

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, field_validator

from . import db, notify
from .admin import require_admin

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

router = APIRouter()

OS_CHOICES = ("mac", "windows", "linux")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DEFAULT_NOTIFY_TO = "owner@example.com"
_DEFAULT_FOUNDING_LIMIT = 200


def founding_limit() -> int:
    try:
        return max(0, int(os.environ.get("AANYA_WAITLIST_FOUNDING_LIMIT", _DEFAULT_FOUNDING_LIMIT)))
    except ValueError:
        return _DEFAULT_FOUNDING_LIMIT

_RATE_MAX = 5
_RATE_WINDOW_S = 3600
_hits: dict[str, deque] = {}
_hits_lock = threading.Lock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS waitlist (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    os TEXT[] NOT NULL DEFAULT '{}',
    source TEXT,
    ip TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    joins INTEGER NOT NULL DEFAULT 1
);
CREATE UNIQUE INDEX IF NOT EXISTS waitlist_email_lower ON waitlist (lower(email));
"""
_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001  # shared with every self-migrating module (see conversations.py)


def _connect():
    dsn = os.environ.get("DATABASE_URL")
    if not dsn or psycopg is None:
        return None
    global _schema_ready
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
    except Exception as exc:
        print(f"[waitlist] warning: store unavailable: {exc}", file=sys.stderr)
        return None


# ------------------------------------------------------------------ store
def add(name: str, email: str, systems: list[str], source: str | None = None,
        ip: str | None = None) -> tuple[dict, bool] | None:
    """Insert or refresh one entry. Returns ``(entry, created)``, or None when
    the store is down."""
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                """INSERT INTO waitlist (name, email, os, source, ip)
                   VALUES (%s, %s, %s, %s, %s)
                   ON CONFLICT ((lower(email))) DO UPDATE
                     SET name = EXCLUDED.name, os = EXCLUDED.os, updated_at = now(),
                         joins = waitlist.joins + 1
                   RETURNING id, name, email, os, created_at, (xmax = 0) AS created""",
                (name, email, systems, source, ip),
            )
            row = cur.fetchone()
            # Join order, not the id: an upsert that hits the conflict still
            # uses up a sequence value, so ids have gaps.
            cur.execute("SELECT count(*) FROM waitlist WHERE id <= %s", (row[0],))
            position = int(cur.fetchone()[0])
        entry = {"id": row[0], "name": row[1], "email": row[2], "os": list(row[3] or []),
                 "created_at": row[4].isoformat() if row[4] else None,
                 "position": position, "founding": position <= founding_limit(),
                 "founding_limit": founding_limit()}
        return entry, bool(row[5])
    except Exception as exc:
        print(f"[waitlist] warning: could not save: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def count() -> int | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM waitlist")
            return int(cur.fetchone()[0])
    except Exception:
        return None
    finally:
        conn.close()


def listing(limit: int = 50, offset: int = 0, search: str | None = None) -> dict | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        where, args = "", []
        if search:
            where = "WHERE name ILIKE %s OR email ILIKE %s"
            like = f"%{search}%"
            args = [like, like]
        with conn.cursor() as cur:
            cur.execute(f"SELECT count(*) FROM waitlist {where}", args)
            total = int(cur.fetchone()[0])
            cur.execute(
                f"""SELECT id, name, email, os, created_at, updated_at, joins, position
                    FROM (SELECT *, row_number() OVER (ORDER BY id) AS position FROM waitlist) w
                    {where} ORDER BY created_at DESC, id DESC
                    LIMIT %s OFFSET %s""",
                args + [limit, offset],
            )
            rows = cur.fetchall()
            cur.execute("SELECT o, count(*) FROM waitlist, unnest(os) AS o GROUP BY o")
            by_os = {o: int(n) for o, n in cur.fetchall()}
            cur.execute("SELECT count(*) FROM waitlist WHERE created_at > now() - interval '7 days'")
            week = int(cur.fetchone()[0])
            cur.execute("SELECT count(*) FROM waitlist")
            everyone = int(cur.fetchone()[0])
        return {
            "founding_limit": founding_limit(),
            "total": total,
            "all": everyone,
            "last_7_days": week,
            "by_os": {k: by_os.get(k, 0) for k in OS_CHOICES},
            "entries": [
                {"id": r[0], "name": r[1], "email": r[2], "os": list(r[3] or []),
                 "created_at": r[4].isoformat() if r[4] else None,
                 "updated_at": r[5].isoformat() if r[5] else None, "joins": r[6],
                 "position": int(r[7]), "founding": int(r[7]) <= founding_limit()}
                for r in rows
            ],
        }
    except Exception as exc:
        print(f"[waitlist] warning: could not list: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


# ------------------------------------------------------------------ helpers
def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _rate_limited(ip: str) -> int:
    """Seconds to wait when ``ip`` is over the limit, else 0 (and counts the hit)."""
    now = time.monotonic()
    with _hits_lock:
        q = _hits.setdefault(ip, deque())
        while q and now - q[0] > _RATE_WINDOW_S:
            q.popleft()
        if len(q) >= _RATE_MAX:
            return max(1, int(_RATE_WINDOW_S - (now - q[0])))
        q.append(now)
        return 0


def notify_to() -> str:
    return (os.environ.get("AANYA_WAITLIST_NOTIFY_TO") or _DEFAULT_NOTIFY_TO).strip()


def _send_emails(entry: dict) -> None:
    def run() -> None:
        try:
            notify.send_waitlist_joined(entry)
            to = notify_to()
            if to:
                notify.send_waitlist_admin(entry, to, total=count())
        except Exception as exc:  # pragma: no cover - notify never raises
            print(f"[waitlist] email failed: {exc}", file=sys.stderr)

    threading.Thread(target=run, name="waitlist-email", daemon=True).start()


# ------------------------------------------------------------------ routes
class JoinRequest(BaseModel):
    name: str
    email: str
    os: list[str]
    website: str = ""  # hidden field; people never fill it
    source: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = re.sub(r"\s+", " ", (v or "")).strip()
        if not v:
            raise ValueError("Tell us your name.")
        if len(v) > 80:
            raise ValueError("That name is longer than 80 characters.")
        return v

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        v = (v or "").strip().lower()
        if not _EMAIL_RE.match(v) or len(v) > 254:
            raise ValueError("That doesn't look like an email address.")
        return v

    @field_validator("os")
    @classmethod
    def _os(cls, v: list[str]) -> list[str]:
        picked = [o for o in OS_CHOICES if o in {str(x).strip().lower() for x in (v or [])}]
        if not picked:
            raise ValueError("Pick at least one: Mac, Windows or Linux.")
        return picked


@router.post("/waitlist")
def join(payload: JoinRequest, request: Request) -> dict:
    if payload.website.strip():
        return {"ok": True, "already": False}
    ip = _client_ip(request)
    wait = _rate_limited(ip)
    if wait:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many sign-ups from this network. Try again later.",
            headers={"Retry-After": str(wait)},
        )
    saved = add(payload.name, payload.email, payload.os,
                source=(payload.source or "")[:60] or None, ip=ip)
    if saved is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="We couldn't save that just now. Try again in a minute.")
    entry, created = saved
    print(f"[waitlist] event=waitlist.{'joined' if created else 'rejoined'} email={entry['email']} "
          f"os={','.join(entry['os'])}", file=sys.stderr)
    if created:
        _send_emails(entry)
    return {"ok": True, "already": not created, "name": entry["name"],
            "founding": bool(entry.get("founding"))}


@router.get("/waitlist/offer")
def offer() -> dict:
    """Whether founding places are left. Public; says nothing about who joined."""
    limit = founding_limit()
    n = count()
    return {"limit": limit, "open": True if n is None else n < limit}


@router.get("/admin/waitlist")
def admin_list(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    search: str | None = Query(None, max_length=120),
    _admin=Depends(require_admin),
) -> dict:
    out = listing(limit=limit, offset=offset, search=(search or "").strip() or None)
    if out is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="The waitlist store is unavailable.")
    out.update(limit=limit, offset=offset)
    return out
