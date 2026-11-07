"""The person's permission for aanya to use a coding agent on their machine.

Cursor's and Claude Code's CLIs read, write and run commands in the person's
projects with no further confirmation, so aanya asks once, per agent, before
she first uses one — the same way an app connector is approved — and keeps
the answer. The check sits in front of the tool in the registry (see
`guard()`), not in the prompt, so it can't be skipped.

Flow: the first call shows a permission card in the chat (an approval card,
tools/ask_user + user_input, with the agent's name and logo).
* In a background task the helper waits on the card; "Allow" records the
  permission and the call goes ahead.
* In the main reply the card is shown and the turn ends; tapping "Allow"
  records the permission (user_input.answer → grant()) and the answer comes
  back as the next message, so the next attempt goes through.

Best-effort store like the others. If the store is down the check passes
rather than locking the person out of their own tools; it never blocks a
call silently.
"""

from __future__ import annotations

import os
import sys
import threading

from . import db, user_scope

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

AGENTS = {
    "cursor_agent": {"name": "Cursor", "logo": "cursor"},
    "claude_code": {"name": "Claude Code", "logo": "claude"},
}
ALLOW, DENY = "Allow", "Not now"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_permissions (
    id SERIAL PRIMARY KEY,
    agent TEXT NOT NULL,
    granted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_at TIMESTAMPTZ
);
"""
_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001  # shared with every self-migrating module


def enabled() -> bool:
    return os.environ.get("AANYA_AGENT_PERMISSION", "1").strip().lower() not in ("0", "off", "false", "no")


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
                        user_scope.add_user_id_column(cur, "agent_permissions")
                    conn.commit()
                    _schema_ready = True
        return conn
    except Exception as exc:
        print(f"[agent_permissions] warning: store unavailable: {exc}", file=sys.stderr)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        return None


def status(agent: str) -> bool | None:
    """True granted, False not granted, None unknown (store down)."""
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                f"SELECT 1 FROM agent_permissions WHERE agent = %s AND revoked_at IS NULL AND {scope_sql} LIMIT 1",
                (agent, *scope_params),
            )
            return cur.fetchone() is not None
    except Exception as exc:
        print(f"[agent_permissions] warning: read failed: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()


def grant(agent: str) -> bool:
    if agent not in AGENTS:
        return False
    if status(agent):
        return True
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO agent_permissions (agent, user_id) VALUES (%s, %s)",
                        (agent, user_scope.stamp_user_id()))
        conn.commit()
        return True
    except Exception as exc:
        print(f"[agent_permissions] warning: grant failed: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


def revoke(agent: str) -> bool:
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            scope_sql, scope_params = user_scope.scope_clause()
            cur.execute(
                f"UPDATE agent_permissions SET revoked_at = now() WHERE agent = %s AND revoked_at IS NULL AND {scope_sql}",
                (agent, *scope_params),
            )
            n = cur.rowcount
        conn.commit()
        return n > 0
    except Exception as exc:
        print(f"[agent_permissions] warning: revoke failed: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


def listing() -> list[dict]:
    return [{"agent": k, "name": v["name"], "logo": v["logo"], "allowed": bool(status(k))} for k, v in AGENTS.items()]


def guard(name: str, arguments: dict | None, cancel_event=None) -> str | None:
    """None to let the call run; otherwise the tool result to return instead.
    Shows the permission card the first time an agent is used."""
    if name not in AGENTS or not enabled():
        return None
    # On the shared server a confined user's agent runs in THEIR server
    # workspace, not on their computer — there is nothing on their machine to
    # ask permission for. The card is about the owner's / dev Mac.
    from . import user_workspace

    if user_workspace.confined():
        return None
    state = status(name)
    if state is None or state:
        return None
    info = AGENTS[name]
    from .tools import ask_user as ask

    task = str((arguments or {}).get("prompt") or "").strip().replace("\n", " ")
    details = (
        f"{info['name']} would work in your projects on this machine: reading and editing files and "
        "running commands for the coding tasks you give aanya. You only need to allow this once; "
        "you can turn it off again in Connectors."
    )
    if task:
        details += f"\n\nFirst task: {task[:240]}{'…' if len(task) > 240 else ''}"
    out = ask._ask_user(
        question=f"Allow aanya to use {info['name']} on your Mac?",
        options=[{"label": ALLOW, "description": f"Use {info['name']} for coding tasks"},
                 {"label": DENY, "description": "Don't use it"}],
        kind="approval", header=info["name"], details=details, allow_other=False,
        app={"name": info["name"], "logo": info["logo"]}, grant=name,
        cancel_event=cancel_event,
    )
    if out == "(cancelled)":
        return out
    if out.startswith("The person answered:"):
        if ALLOW in out and status(name):
            return None  # allowed on the card: run the call now
        return (f"refused: the person chose not to let aanya use {info['name']}. Don't use it; "
                "do the work another way or tell them what you'd need.")
    if out.startswith("Shown to the person"):
        return (f"refused: aanya needs the person's permission to use {info['name']} on their machine, "
                "and a card asking for it is now in the chat. End your turn with one short sentence "
                "saying you need their OK to use it. Once they allow it, run this again.")
    return (f"refused: no permission to use {info['name']} yet (the question went unanswered). "
            "Ask them to allow it, or do the work another way.")
