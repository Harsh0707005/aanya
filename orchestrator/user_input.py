"""Questions and approvals aanya puts to the person, shown as cards in the chat.

When aanya needs something only the person can give (a choice between real
options, a missing detail, an OK before something she shouldn't do on her own),
she calls the `ask_user` tool. That creates an *input request*: the app shows
it as a card with the options as buttons and a box to type an answer, and
the conversation is marked "needs you" in the sidebar until it's answered.

Two ways a request is answered, depending on who asked:

* A background worker WAITS. Its run blocks in `wait()` until the person
  answers (or the task is cancelled / the wait times out), then continues
  with the answer as the tool result. The person can keep chatting meanwhile.
* The foreground reply does NOT wait (the person would be staring at a
  spinner). The card is shown, the turn ends, and the answer comes back as
  the person's next message in that conversation (`answer()` returns that
  message text and the app sends it).

Requests are stored in Postgres so a card survives a reload, and broadcast
live on /ws and the asking turn's /ask/stream. Everything here is
best-effort: a store outage never breaks a run (the card just won't persist).
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import uuid
from typing import Any

from . import db, user_scope

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

KINDS = ("choice", "approval", "text")
MAX_OPTIONS = 6
# How long a background worker waits for an answer before carrying on.
_WAIT_SECONDS = float(os.environ.get("AANYA_ASK_WAIT_HOURS", "12")) * 3600

_SCHEMA = """
CREATE TABLE IF NOT EXISTS input_requests (
    id TEXT PRIMARY KEY,
    conversation_id TEXT,
    task_id TEXT,
    source TEXT,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    answer TEXT,
    waiting BOOLEAN NOT NULL DEFAULT false,
    pid INTEGER,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS input_requests_conversation ON input_requests (conversation_id, status);
"""
_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001  # shared with every self-migrating module

# Workers blocked in wait(): id -> {"event": Event, "answer": dict | None}
_WAITERS: dict[str, dict] = {}
_waiters_lock = threading.Lock()
# Requests made while the store was down still need to be answerable in this
# process: id -> row dict.
_MEMORY: dict[str, dict] = {}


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
                        user_scope.add_user_id_column(cur, "input_requests")
                    conn.commit()
                    _schema_ready = True
        return conn
    except Exception as exc:
        print(f"[user_input] warning: store unavailable: {exc}", file=sys.stderr)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        return None


# ------------------------------------------------------------------ shaping

def normalize(question: str, options=None, *, kind: str = "choice", header: str = "",
              multi_select: bool = False, allow_other: bool = True,
              details: str = "") -> dict:
    """The card's payload, validated. Raises ValueError with a message the
    model can act on."""
    question = (question or "").strip()
    if not question:
        raise ValueError("question is required")
    kind = (kind or "choice").strip().lower()
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    opts: list[dict] = []
    for o in options or []:
        if isinstance(o, str):
            o = {"label": o}
        if not isinstance(o, dict):
            continue
        label = str(o.get("label") or "").strip()
        if not label:
            continue
        opts.append({"label": label[:80], "description": str(o.get("description") or "").strip()[:240]})
    seen = set()
    opts = [o for o in opts if not (o["label"].lower() in seen or seen.add(o["label"].lower()))]
    if kind == "approval" and not opts:
        opts = [{"label": "Approve", "description": ""}, {"label": "Don't do it", "description": ""}]
    if kind == "choice" and len(opts) < 2 and not allow_other:
        raise ValueError("a choice needs at least 2 options (or allow_other=true)")
    if len(opts) > MAX_OPTIONS:
        raise ValueError(f"at most {MAX_OPTIONS} options; group or trim them")
    if kind == "text":
        opts, multi_select, allow_other = [], False, True
    return {
        "question": question[:600],
        "header": (header or "").strip()[:40],
        "details": (details or "").strip()[:1500],
        "kind": kind,
        "options": opts,
        "multi_select": bool(multi_select) and kind == "choice",
        "allow_other": bool(allow_other) or not opts,
    }


def format_answer(payload: dict, selected: list[str], text: str) -> str:
    """The answer in words, as the model and the conversation see it."""
    selected = [s for s in (selected or []) if s]
    text = (text or "").strip()
    parts = []
    if selected:
        parts.append(", ".join(selected))
    if text:
        parts.append(text if not selected else f"({text})")
    chosen = " ".join(parts) or "(no answer)"
    return chosen


# ------------------------------------------------------------------ events

def _event(kind: str, row: dict) -> dict:
    ev = {
        "type": kind,
        "input": public_row(row),
        "conversation_id": row.get("conversation_id"),
        "user_id": str(row.get("user_id") or user_scope.OWNER_USER_ID),
    }
    if row.get("task_id"):
        ev["task_id"] = row["task_id"]
    return ev


def _publish(kind: str, row: dict) -> None:
    """To the asking turn's /ask/stream (if any) and the person's /ws."""
    ev = _event(kind, row)
    try:
        from . import activity

        sess = activity.current_session()
        if sess is not None:
            sess.put(ev)
        else:
            tid = row.get("task_id")
            if tid:
                activity.put_to_task_sessions(ev, tid)
    except Exception:
        pass
    try:
        from . import ws_hub

        ws_hub.broadcast(ev)
    except Exception:
        pass


def public_row(row: dict) -> dict:
    payload = row.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = {}
    out = {
        "id": row["id"],
        "conversation_id": row.get("conversation_id"),
        "task_id": row.get("task_id"),
        "status": row.get("status") or "pending",
        "waiting": bool(row.get("waiting")),
        "answer": row.get("answer"),
        "created_at": _iso(row.get("created_at")),
        **payload,
    }
    return out


def _iso(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(v))
    try:
        return v.isoformat()
    except Exception:
        return str(v)


# ------------------------------------------------------------------ lifecycle

def create(payload: dict, *, conversation_id: str | None, task_id: str | None,
           source: str | None, waiting: bool) -> dict:
    row = {
        "id": uuid.uuid4().hex,
        "conversation_id": conversation_id,
        "task_id": task_id,
        "source": source,
        "kind": payload["kind"],
        "payload": payload,
        "status": "pending",
        "answer": None,
        "waiting": waiting,
        "pid": os.getpid(),
        "created_at": time.time(),
        "user_id": user_scope.stamp_user_id(),
    }
    if waiting:
        with _waiters_lock:
            _WAITERS[row["id"]] = {"event": threading.Event(), "answer": None}
    conn = _connect()
    stored = False
    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO input_requests (id, conversation_id, task_id, source, kind, payload,"
                    " waiting, pid, user_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (row["id"], conversation_id, task_id, source, payload["kind"],
                     json.dumps(payload), waiting, os.getpid(), row["user_id"]),
                )
            conn.commit()
            stored = True
        except Exception as exc:
            print(f"[user_input] warning: create failed: {exc}", file=sys.stderr)
        finally:
            conn.close()
    if not stored:
        _MEMORY[row["id"]] = row
    _publish("input_request", row)
    return row


def get(request_id: str) -> dict | None:
    """One request, only if it belongs to the caller."""
    mem = _MEMORY.get(request_id)
    if mem is not None:
        return mem if _owned(mem) else None
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                "SELECT id, conversation_id, task_id, source, kind, payload, status, answer, waiting, pid,"
                f" created_at, user_id FROM input_requests WHERE id = %s AND {scope_sql}",
                (request_id, *scope_params),
            )
            r = cur.fetchone()
        return _row(r) if r else None
    except Exception as exc:
        print(f"[user_input] warning: read failed: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def _owned(row: dict) -> bool:
    uid = user_scope.current_user_id()
    mine = str(uid if uid is not None else user_scope.OWNER_USER_ID)
    theirs = str(row.get("user_id") or user_scope.OWNER_USER_ID)
    return mine == theirs


def _row(r) -> dict:
    return {
        "id": r[0], "conversation_id": r[1], "task_id": r[2], "source": r[3], "kind": r[4],
        "payload": r[5], "status": r[6], "answer": r[7], "waiting": r[8], "pid": r[9],
        "created_at": r[10], "user_id": r[11],
    }


def pending(conversation_id: str | None = None) -> list[dict]:
    """The caller's open requests (one conversation, or all), oldest first.
    A worker request whose process is gone can never be answered and is
    closed here instead of shown."""
    rows: list[dict] = [r for r in _MEMORY.values() if r["status"] == "pending" and _owned(r)
                        and (conversation_id is None or r.get("conversation_id") == conversation_id)]
    conn = _connect()
    if conn is not None:
        try:
            with conn.cursor() as cur:
                scope_sql, scope_params = user_scope.scope_clause()
                where = f"status = 'pending' AND {scope_sql}"
                params: list[Any] = [*scope_params]
                if conversation_id:
                    where += " AND conversation_id = %s"
                    params.append(conversation_id)
                cur.execute(
                    "SELECT id, conversation_id, task_id, source, kind, payload, status, answer, waiting,"
                    f" pid, created_at, user_id FROM input_requests WHERE {where} ORDER BY created_at",
                    params,
                )
                rows += [_row(r) for r in cur.fetchall()]
        except Exception as exc:
            print(f"[user_input] warning: list failed: {exc}", file=sys.stderr)
        finally:
            conn.close()
    live = []
    for r in rows:
        if r.get("waiting") and not _waiter_alive(r):
            _resolve(r, "expired", None)
            continue
        live.append(r)
    return live


def _waiter_alive(row: dict) -> bool:
    pid = int(row.get("pid") or 0)
    if pid == os.getpid():
        with _waiters_lock:
            return row["id"] in _WAITERS
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except Exception:
        return True


def _resolve(row: dict, status: str, answer: str | None) -> None:
    row["status"], row["answer"] = status, answer
    if row["id"] in _MEMORY:
        if status != "pending":
            _MEMORY.pop(row["id"], None)
    conn = _connect()
    if conn is not None:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE input_requests SET status = %s, answer = %s, resolved_at = now()"
                    " WHERE id = %s AND status = 'pending'",
                    (status, answer, row["id"]),
                )
            conn.commit()
        except Exception as exc:
            print(f"[user_input] warning: resolve failed: {exc}", file=sys.stderr)
        finally:
            conn.close()
    _publish("input_resolved", row)


def answer(request_id: str, selected: list[str] | None = None, text: str = "") -> dict:
    """Answer a request. Returns {"ok", "mode": "resumed"|"message", "message"}.

    "resumed": a worker was waiting and has its answer now.
    "message": nobody is waiting; the app sends `message` as the person's next
    turn in the conversation so the reply continues from it.
    Raises LookupError (unknown / not yours) or ValueError (already closed,
    empty answer, option not offered)."""
    row = get(request_id)
    if row is None:
        raise LookupError("no such question")
    if row["status"] != "pending":
        raise ValueError("this question was already answered or closed")
    payload = row["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    labels = {o["label"] for o in payload.get("options") or []}
    chosen = [s for s in (selected or []) if s in labels]
    if selected and len(chosen) != len([s for s in selected if s]):
        raise ValueError("that option wasn't offered")
    if not payload.get("multi_select") and len(chosen) > 1:
        raise ValueError("pick one option")
    text = (text or "").strip()
    if text and not payload.get("allow_other", True):
        raise ValueError("this question only takes one of the options")
    if not chosen and not text:
        raise ValueError("choose an option or type an answer")
    words = format_answer(payload, chosen, text)
    _resolve(row, "answered", words)
    with _waiters_lock:
        waiter = _WAITERS.get(request_id)
    if waiter is not None:
        waiter["answer"] = {"selected": chosen, "text": text, "words": words}
        waiter["event"].set()
        return {"ok": True, "mode": "resumed", "message": words}
    q = payload.get("question", "")
    return {"ok": True, "mode": "message", "message": f"{words}" if not q else f"{words}\n\n(Answer to: {q})"}


def dismiss(request_id: str) -> bool:
    """The person closed the card without answering."""
    row = get(request_id)
    if row is None or row["status"] != "pending":
        return False
    _resolve(row, "dismissed", None)
    with _waiters_lock:
        waiter = _WAITERS.get(request_id)
    if waiter is not None:
        waiter["event"].set()
    return True


def supersede(conversation_id: str | None) -> int:
    """The person sent a new message instead of using the card(s) the
    foreground reply left: those questions are moot. Workers' questions stay
    (a worker is still waiting on them)."""
    if not conversation_id:
        return 0
    n = 0
    for r in pending(conversation_id):
        if not r.get("waiting"):
            _resolve(r, "superseded", None)
            n += 1
    return n


def wait(row: dict, cancel_event: threading.Event | None = None,
         timeout: float | None = None) -> dict | None:
    """Block a worker until its request is answered. Returns the answer dict,
    or None when cancelled, dismissed or timed out (the request is closed)."""
    with _waiters_lock:
        waiter = _WAITERS.get(row["id"])
    if waiter is None:
        return None
    deadline = time.monotonic() + (timeout if timeout is not None else _WAIT_SECONDS)
    try:
        while True:
            if waiter["event"].wait(0.5):
                return waiter["answer"]
            if cancel_event is not None and cancel_event.is_set():
                _resolve(row, "cancelled", None)
                return None
            if time.monotonic() >= deadline:
                _resolve(row, "expired", None)
                return None
    finally:
        with _waiters_lock:
            _WAITERS.pop(row["id"], None)


def open_approvals(conversation_id: str | None, within_minutes: int = 360) -> list[dict]:
    """Approval questions in this conversation that nobody approved: still
    pending, or skipped because the person sent a new message instead. The
    next reply is told about them, so a repeated request is never mistaken
    for a yes."""
    out = [r for r in _MEMORY.values() if r.get("kind") == "approval" and _owned(r)
           and r.get("conversation_id") == conversation_id and r.get("status") in ("pending", "superseded")]
    conn = _connect()
    if conn is not None:
        try:
            with conn.cursor() as cur:
                scope_sql, scope_params = user_scope.scope_clause()
                conv_sql = "conversation_id = %s" if conversation_id else "conversation_id IS NULL"
                params = [*scope_params] + ([conversation_id] if conversation_id else []) + [within_minutes]
                cur.execute(
                    "SELECT id, conversation_id, task_id, source, kind, payload, status, answer, waiting, pid,"
                    f" created_at, user_id FROM input_requests WHERE {scope_sql} AND {conv_sql}"
                    " AND kind = 'approval' AND status IN ('pending', 'superseded')"
                    " AND created_at > now() - make_interval(mins => %s) ORDER BY created_at",
                    params,
                )
                out += [_row(r) for r in cur.fetchall()]
        except Exception as exc:
            print(f"[user_input] warning: approvals read failed: {exc}", file=sys.stderr)
        finally:
            conn.close()
    return out


def approvals_context(conversation_id: str | None) -> str:
    """A note for the next reply about approvals that were asked and not given."""
    rows = open_approvals(conversation_id)
    if not rows:
        return ""
    lines = []
    for r in rows[-3:]:
        p = r["payload"]
        if isinstance(p, str):
            try:
                p = json.loads(p)
            except ValueError:
                p = {}
        what = (p.get("question") or "").strip()
        if p.get("details"):
            what += f" ({p['details'].strip()[:300]})"
        lines.append(f"- {what}")
    return (
        "Approvals you asked for that the person has NOT given:\n" + "\n".join(lines)
        + "\nTheir message is approval only if it plainly says yes to that exact action (\"yes, "
        "delete them\", \"go ahead and send it\"). Repeating the original request, or saying "
        "something else, is not a yes: ask again with ask_user(kind='approval') and do nothing "
        "irreversible until they approve."
    )


def recently_approved(conversation_id: str | None, within_minutes: int = 15) -> bool:
    """Did the person tap the go-ahead on an approval card in this
    conversation in the last few minutes? Used by the shell guard: a wholesale
    delete runs only after a real approval, never on a repeated request."""
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            conv_sql = "conversation_id = %s" if conversation_id else "conversation_id IS NULL"
            params = [*scope_params] + ([conversation_id] if conversation_id else []) + [within_minutes]
            cur.execute(
                f"SELECT payload, answer FROM input_requests WHERE {scope_sql} AND {conv_sql}"
                " AND kind = 'approval' AND status = 'answered'"
                " AND resolved_at > now() - make_interval(mins => %s)",
                params,
            )
            for payload, ans in cur.fetchall():
                p = json.loads(payload) if isinstance(payload, str) else (payload or {})
                opts = p.get("options") or []
                go = opts[0]["label"] if opts else "Approve"
                if (ans or "").strip().startswith(go):
                    return True
        return False
    except Exception as exc:
        print(f"[user_input] warning: approval check failed: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()
