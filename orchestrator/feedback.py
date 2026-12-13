"""Help and feedback: what people send us from inside the app.

A person sends a problem, an idea or a question (``POST /feedback``). It is
saved, the operator is emailed, and it shows in the admin panel
(``GET /admin/feedback``) where the operator can reply and close it. A reply
is emailed to the person and is also returned by ``GET /feedback`` so the app
can show it. Not a live chat on purpose: one person answers these, so nothing
here promises an instant reply.

Every row belongs to the account that sent it; a person only ever reads their
own. The conversation id is stored only when they chose to include that chat.
Self-migrating, best-effort store like the others; global, not part of sync.
"""

from __future__ import annotations

import html as html_lib
import os
import sys
import threading
import time
from collections import deque

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator

from . import db, notify, user_scope
from .admin import require_admin

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

router = APIRouter()

KINDS = ("problem", "idea", "question")
STATUSES = ("new", "replied", "closed")
_DEFAULT_NOTIFY_TO = "owner@example.com"
_MAX_PER_HOUR = 12
_sent: dict[str, deque] = {}
_sent_lock = threading.Lock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS feedback (
    id SERIAL PRIMARY KEY,
    user_key TEXT NOT NULL,
    email TEXT,
    name TEXT,
    kind TEXT NOT NULL DEFAULT 'problem',
    body TEXT NOT NULL,
    conversation_id TEXT,
    attachment_id TEXT,
    app TEXT,
    device TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    reply TEXT,
    replied_at TIMESTAMPTZ,
    reply_seen BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS feedback_user ON feedback (user_key, id DESC);
CREATE INDEX IF NOT EXISTS feedback_status ON feedback (status, id DESC);
"""
_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001  # shared with every self-migrating module (see conversations.py)
_COLS = ("id, user_key, email, name, kind, body, conversation_id, attachment_id, app, device, "
         "status, reply, replied_at, reply_seen, created_at")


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
        print(f"[feedback] warning: store unavailable: {exc}", file=sys.stderr)
        return None


def _row(r) -> dict:
    return {
        "id": r[0], "user_key": r[1], "email": r[2], "name": r[3], "kind": r[4], "text": r[5],
        "conversation_id": r[6], "attachment_id": r[7], "app": r[8], "device": r[9],
        "status": r[10], "reply": r[11],
        "replied_at": r[12].isoformat() if r[12] else None,
        "reply_seen": bool(r[13]),
        "created_at": r[14].isoformat() if r[14] else None,
    }


def _mine(row: dict) -> dict:
    """What the sender sees of their own message: no internal fields."""
    return {k: row[k] for k in ("id", "kind", "text", "status", "reply", "replied_at", "reply_seen", "created_at")}


def _who() -> tuple[str, str, str]:
    """(key, email, name) of the caller. The owner's master token has no account row."""
    uid = user_scope.current_user_id()
    key = str(user_scope.effective_user_id())
    email = name = ""
    if uid is not None:
        try:
            from . import auth_store

            row = auth_store.get_user(uid) or {}
            email, name = str(row.get("email") or ""), str(row.get("display_name") or "")
        except Exception:
            pass
    return key, email, name


def _too_many(key: str) -> bool:
    now = time.monotonic()
    with _sent_lock:
        q = _sent.setdefault(key, deque())
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= _MAX_PER_HOUR:
            return True
        q.append(now)
        return False


def add(kind: str, body: str, *, conversation_id: str | None = None, attachment_id: str | None = None,
        app: str | None = None, device: str | None = None) -> dict | None:
    key, email, name = _who()
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO feedback (user_key, email, name, kind, body, conversation_id, attachment_id, app, device) "
                f"VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING {_COLS}",
                (key, email or None, name or None, kind, body, conversation_id, attachment_id, app, device),
            )
            return _row(cur.fetchone())
    except Exception as exc:
        print(f"[feedback] warning: could not save: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def mine(mark_seen: bool = False) -> list[dict] | None:
    key = str(user_scope.effective_user_id())
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn, conn.cursor() as cur:
            cur.execute(f"SELECT {_COLS} FROM feedback WHERE user_key = %s ORDER BY id DESC LIMIT 50", (key,))
            rows = [_row(r) for r in cur.fetchall()]
            if mark_seen:
                cur.execute("UPDATE feedback SET reply_seen = true WHERE user_key = %s AND reply IS NOT NULL AND NOT reply_seen", (key,))
        return rows
    except Exception as exc:
        print(f"[feedback] warning: could not read: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def listing(status_filter: str | None, limit: int, offset: int) -> dict | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            where, params = ("WHERE status = %s", [status_filter]) if status_filter else ("", [])
            cur.execute(f"SELECT {_COLS} FROM feedback {where} ORDER BY id DESC LIMIT %s OFFSET %s", (*params, limit, offset))
            items = [_row(r) for r in cur.fetchall()]
            cur.execute("SELECT status, count(*) FROM feedback GROUP BY status")
            counts = {s: 0 for s in STATUSES}
            counts.update({r[0]: int(r[1]) for r in cur.fetchall()})
        return {"items": items, "counts": counts, "total": sum(counts.values())}
    except Exception as exc:
        print(f"[feedback] warning: could not list: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def update(feedback_id: int, *, reply: str | None = None, new_status: str | None = None) -> dict | None:
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn, conn.cursor() as cur:
            if reply is not None:
                cur.execute(
                    f"UPDATE feedback SET reply = %s, replied_at = now(), reply_seen = false, status = 'replied' "
                    f"WHERE id = %s RETURNING {_COLS}", (reply, feedback_id))
            else:
                cur.execute(f"UPDATE feedback SET status = %s WHERE id = %s RETURNING {_COLS}", (new_status, feedback_id))
            r = cur.fetchone()
            return _row(r) if r else {}
    except Exception as exc:
        print(f"[feedback] warning: could not update: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


# ------------------------------------------------------------------ emails
_WORD = {"problem": "a problem", "idea": "an idea", "question": "a question"}


def _notify_operator(row: dict) -> None:
    to = (os.environ.get("AANYA_FEEDBACK_NOTIFY_TO") or os.environ.get("AANYA_WAITLIST_NOTIFY_TO") or _DEFAULT_NOTIFY_TO).strip()
    who = row.get("name") or row.get("email") or "someone"
    subject = f"{who} sent {_WORD.get(row['kind'], 'a message')}"
    safe = html_lib.escape(row["text"], quote=False).replace("\n", "<br>")
    meta = " · ".join(x for x in (row.get("email"), row.get("app"), row.get("device")) if x)
    body = (notify._p(f"{html_lib.escape(who, quote=False)} sent {_WORD.get(row['kind'], 'a message')} from the app.")
            + f'<div style="padding:14px 16px;border-radius:12px;background:#f4f1ea;color:#1b1812;font-size:15px;line-height:22px;">{safe}</div>'
            + (notify._p(f'<span style="color:#8a8474;font-size:13px;">{html_lib.escape(meta, quote=False)}</span>') if meta else "")
            + notify._cta_button("https://doitaanya.com/admin/feedback/", "open it"))
    notify.send_email(to, subject, notify._wrap_html(subject, body), text=f"{who} ({meta})\n\n{row['text']}")


def _notify_person(row: dict) -> None:
    if not row.get("email"):
        return
    subject = "a reply from aanya's team"
    safe = html_lib.escape(row["reply"] or "", quote=False).replace("\n", "<br>")
    asked = html_lib.escape(row["text"][:400], quote=False).replace("\n", "<br>")
    body = (notify._p("you wrote to us from the app. here is our reply.")
            + f'<div style="padding:14px 16px;border-radius:12px;background:#f4f1ea;color:#1b1812;font-size:15px;line-height:22px;">{safe}</div>'
            + notify._p(f'<span style="color:#8a8474;font-size:13px;">you wrote: {asked}</span>'))
    notify.send_email(row["email"], subject, notify._wrap_html(subject, body), text=f"{row['reply']}\n\nYou wrote: {row['text'][:400]}")


def _later(fn, row: dict) -> None:
    threading.Thread(target=lambda: fn(row), daemon=True).start()


# ------------------------------------------------------------------ routes
class SendRequest(BaseModel):
    kind: str = "problem"
    text: str = Field(..., description="What the person wants to tell us.")
    conversation_id: str | None = None
    attachment_id: str | None = None
    app: str | None = None
    device: str | None = None

    @field_validator("kind")
    @classmethod
    def _kind(cls, v: str) -> str:
        v = (v or "").strip().lower()
        return v if v in KINDS else "problem"

    @field_validator("text")
    @classmethod
    def _text(cls, v: str) -> str:
        v = (v or "").strip()
        if len(v) < 3:
            raise ValueError("Tell us a little more.")
        return v[:5000]


class ReplyRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=5000)


class StatusRequest(BaseModel):
    status: str


def user_routes(require_auth) -> APIRouter:
    """The signed-in person's routes, given the server's auth dependency."""
    r = APIRouter(dependencies=[Depends(require_auth)])

    @r.post("/feedback")
    def send(payload: SendRequest) -> dict:
        key = str(user_scope.effective_user_id())
        if _too_many(key):
            raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="That's a lot of messages in an hour. Try again later.")
        row = add(payload.kind, payload.text, conversation_id=(payload.conversation_id or "")[:64] or None,
                  attachment_id=(payload.attachment_id or "")[:64] or None,
                  app=(payload.app or "")[:60] or None, device=(payload.device or "")[:80] or None)
        if row is None:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="We couldn't save that just now. Try again in a minute.")
        _later(_notify_operator, row)
        return {"ok": True, "item": _mine(row)}

    @r.get("/feedback")
    def list_mine(seen: bool = False) -> dict:
        rows = mine(mark_seen=seen)
        if rows is None:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Couldn't load your messages right now.")
        return {"items": [_mine(x) for x in rows], "unread": sum(1 for x in rows if x["reply"] and not x["reply_seen"])}

    return r


@router.get("/admin/feedback")
def admin_list(status_filter: str | None = Query(None, alias="status"), limit: int = Query(50, ge=1, le=200),
               offset: int = Query(0, ge=0), _admin=Depends(require_admin)) -> dict:
    if status_filter and status_filter not in STATUSES:
        raise HTTPException(status_code=400, detail="status must be new, replied or closed")
    out = listing(status_filter or None, limit, offset)
    if out is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="The feedback store is unavailable.")
    return out


@router.post("/admin/feedback/{feedback_id}/reply")
def admin_reply(feedback_id: int, payload: ReplyRequest, _admin=Depends(require_admin)) -> dict:
    row = update(feedback_id, reply=payload.text.strip())
    if row is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="The feedback store is unavailable.")
    if not row:
        raise HTTPException(status_code=404, detail="That message wasn't found.")
    _later(_notify_person, row)
    return {"ok": True, "item": row}


@router.post("/admin/feedback/{feedback_id}/status")
def admin_status(feedback_id: int, payload: StatusRequest, _admin=Depends(require_admin)) -> dict:
    if payload.status not in STATUSES:
        raise HTTPException(status_code=400, detail="status must be new, replied or closed")
    row = update(feedback_id, new_status=payload.status)
    if row is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="The feedback store is unavailable.")
    if not row:
        raise HTTPException(status_code=404, detail="That message wasn't found.")
    return {"ok": True, "item": row}
