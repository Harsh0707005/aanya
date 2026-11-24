"""The machines a person has asked aanya to work on: servers reached over SSH
and machines running aanya's own agent.

One row per machine per user (never shared between users):

  ssh    aanya's server opens the connection itself. The password or private
         key lives in the person's vault slot (or a 0600 file in dev) and is
         never shown to the model.
  agent  a small program on the machine dials OUT to aanya (device_enroll.py);
         the machine then shows up as one of the person's devices.

Each machine also has NOTES: what aanya learned there (how it is set up, where
things are installed, what broke last time). They are shown whenever the
machine is used, so the next task does not rediscover them.

Self-migrating and best-effort like every other store: with no database the
list is empty and writes report that nothing was saved.
"""

from __future__ import annotations

import base64
import ipaddress
import os
import re
import socket
import sys
import threading
from typing import Any

from . import credentials, db, deployment, user_scope

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

KINDS = ("ssh", "agent")
NOTE_KINDS = ("setup", "path", "gotcha", "how_to", "note")
_MAX_NOTES_SHOWN = 12
_NAME_RE = re.compile(r"[^a-z0-9]+")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS machines (
    id BIGSERIAL PRIMARY KEY,
    owner TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'ssh',
    host TEXT,
    port INTEGER NOT NULL DEFAULT 22,
    username TEXT,
    auth TEXT,
    host_key TEXT,
    os TEXT,
    device_id TEXT,
    provider TEXT,
    external_id TEXT,
    region TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS machines_owner_name ON machines (owner, lower(name));
CREATE TABLE IF NOT EXISTS machine_notes (
    id BIGSERIAL PRIMARY KEY,
    machine_id BIGINT NOT NULL REFERENCES machines(id) ON DELETE CASCADE,
    kind TEXT NOT NULL DEFAULT 'note',
    note TEXT NOT NULL,
    support INTEGER NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS machine_notes_unique ON machine_notes (machine_id, lower(note));
"""
_SCHEMA_LOCK_KEY = 727001
_schema_ready = False
_schema_lock = threading.Lock()

_COLS = ("id", "name", "kind", "host", "port", "username", "auth", "host_key", "os",
         "device_id", "provider", "external_id", "region", "created_at", "last_used_at")


def _owner(user_id=None) -> str:
    return str(user_id if user_id is not None else user_scope.effective_user_id())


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
    except Exception as exc:
        print(f"[machines] warning: store unavailable: {type(exc).__name__}: {exc}", file=sys.stderr)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        return None


def clean_name(name: str) -> str:
    """A short, speakable machine name: letters, digits and dashes."""
    return _NAME_RE.sub("-", (name or "").strip().lower()).strip("-")[:48]


def _row(r) -> dict:
    return dict(zip(_COLS, r))


# ------------------------------------------------------------------ machines

def all_machines(user_id=None) -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(_COLS)} FROM machines WHERE owner = %s ORDER BY lower(name)",
                (_owner(user_id),),
            )
            return [_row(r) for r in cur.fetchall()]
    except Exception as exc:
        print(f"[machines] warning: list failed: {exc}", file=sys.stderr)
        return []
    finally:
        conn.close()


def find(name: str, user_id=None) -> dict | None:
    """One of the caller's machines by name (exact, then a unique loose match)."""
    wanted = clean_name(name)
    if not wanted:
        return None
    rows = all_machines(user_id)
    for m in rows:
        if clean_name(m["name"]) == wanted:
            return m
    loose = [m for m in rows if wanted in clean_name(m["name"]) or clean_name(m["name"]) in wanted]
    return loose[0] if len(loose) == 1 else None


def find_by_device(device_id: str, user_id=None) -> dict | None:
    for m in all_machines(user_id):
        if m.get("device_id") and m["device_id"] == device_id:
            return m
    return None


def save(name: str, *, kind: str = "ssh", user_id=None, **fields: Any) -> dict | None:
    """Create or update a machine by name. Returns the saved row, or None when
    the store is down."""
    name = clean_name(name)
    if not name:
        raise ValueError("a machine needs a name")
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    allowed = {"host", "port", "username", "auth", "host_key", "os", "device_id",
               "provider", "external_id", "region"}
    fields = {k: v for k, v in fields.items() if k in allowed and v is not None}
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM machines WHERE owner = %s AND lower(name) = %s",
                        (_owner(user_id), name))
            got = cur.fetchone()
            if got:
                sets = ["kind = %s"] + [f"{k} = %s" for k in fields]
                cur.execute(f"UPDATE machines SET {', '.join(sets)} WHERE id = %s",
                            (kind, *fields.values(), got[0]))
            else:
                cols = ["owner", "name", "kind", *fields]
                cur.execute(
                    f"INSERT INTO machines ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
                    (_owner(user_id), name, kind, *fields.values()),
                )
        conn.commit()
    except Exception as exc:
        print(f"[machines] warning: save failed: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()
    return find(name, user_id)


def touch(machine_id: int, **fields: Any) -> None:
    """Record a use, plus anything learned on connect (os, host_key)."""
    allowed = {k: v for k, v in fields.items() if k in {"os", "host_key"} and v}
    conn = _connect()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            sets = ["last_used_at = now()"] + [f"{k} = %s" for k in allowed]
            cur.execute(f"UPDATE machines SET {', '.join(sets)} WHERE id = %s", (*allowed.values(), machine_id))
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()


def remove(name: str, user_id=None) -> dict | None:
    """Forget a machine: its row, notes and stored secret. Returns what was removed."""
    m = find(name, user_id)
    if m is None:
        return None
    conn = _connect()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM machines WHERE id = %s AND owner = %s", (m["id"], _owner(user_id)))
        conn.commit()
    except Exception as exc:
        print(f"[machines] warning: remove failed: {exc}", file=sys.stderr)
        return None
    finally:
        conn.close()
    forget_secret(m["id"], user_id)
    return m


# ------------------------------------------------------------------ notes

def add_note(name: str, note: str, kind: str = "note", user_id=None) -> str:
    m = find(name, user_id)
    if m is None:
        return f"error: no machine called '{name}'."
    note = " ".join((note or "").split())[:600]
    if not note:
        return "error: the note is empty."
    try:
        from .memory import redact

        if redact.looks_volatile(note):
            return ("error: that reads like a live value (a password, token or current state). "
                    "Save how to find it, not the value.")
        note = redact.redact(note)
    except Exception:
        pass
    kind = kind if kind in NOTE_KINDS else "note"
    conn = _connect()
    if conn is None:
        return "error: notes can't be saved right now (the store is unavailable)."
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO machine_notes (machine_id, kind, note) VALUES (%s, %s, %s) "
                "ON CONFLICT (machine_id, lower(note)) DO UPDATE SET support = machine_notes.support + 1, "
                "kind = EXCLUDED.kind, updated_at = now()",
                (m["id"], kind, note),
            )
        conn.commit()
    except Exception as exc:
        return f"error: could not save the note ({type(exc).__name__})."
    finally:
        conn.close()
    return f"Saved for {m['name']}: {note}"


def notes(machine_id: int, limit: int = _MAX_NOTES_SHOWN) -> list[dict]:
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, kind, note FROM machine_notes WHERE machine_id = %s "
                "ORDER BY (kind = 'gotcha') DESC, support DESC, updated_at DESC LIMIT %s",
                (machine_id, limit),
            )
            return [{"id": r[0], "kind": r[1], "note": r[2]} for r in cur.fetchall()]
    except Exception:
        return []
    finally:
        conn.close()


def forget_note(name: str, note_id: int, user_id=None) -> bool:
    m = find(name, user_id)
    conn = _connect() if m else None
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM machine_notes WHERE id = %s AND machine_id = %s", (int(note_id), m["id"]))
            n = cur.rowcount
        conn.commit()
        return bool(n)
    except Exception:
        return False
    finally:
        conn.close()


def render_notes(m: dict) -> str:
    rows = notes(m["id"])
    if not rows:
        return ""
    return "\n".join(f"- [{r['kind']}] {r['note']} (#{r['id']})" for r in rows)


def describe(m: dict) -> str:
    where = ""
    if m["kind"] == "ssh":
        where = f"ssh {m.get('username') or '?'}@{m.get('host') or '?'}" + (f":{m['port']}" if m.get("port") not in (None, 22) else "")
    else:
        where = "aanya agent"
    bits = [where]
    if m.get("os"):
        bits.append(m["os"])
    if m.get("provider") or m.get("external_id"):
        bits.append(" ".join(x for x in (m.get("provider"), m.get("external_id"), m.get("region")) if x))
    return f"{m['name']} ({'; '.join(bits)})"


def prompt_block(user_id=None) -> str:
    """The caller's machines and what is known about each, for the prompt.
    Empty when they have none."""
    rows = all_machines(user_id)
    if not rows:
        return ""
    lines = []
    budget = 2400
    for m in rows[:20]:
        line = "- " + describe(m)
        known = render_notes(m)
        if known and budget > 0:
            known = known[:budget]
            budget -= len(known)
            line += "\n  " + known.replace("\n", "\n  ")
        lines.append(line)
    return (
        "Machines you can work on for this person (use remote_shell(machine=<name>, ...); "
        "notes are what you learned there before, save new ones with machines(action='note')):\n"
        + "\n".join(lines)
    )


# ------------------------------------------------------------------ secrets
# A machine's SSH password or private key. Vault in production; a 0600 file in
# the owner's ~/.aanya in dev (where the vault is usually not configured).
# Stored base64 so a multi-line key fits the vault's single-line rule.

def _secret_name(machine_id: int) -> str:
    return f"MACHINE_{int(machine_id)}_SSH_SECRET"


def _secret_path(machine_id: int, user_id=None):
    return credentials.user_data_dir("machine_secrets", user_id) / f"{int(machine_id)}.secret"


def put_secret(machine_id: int, value: str, user_id=None) -> None:
    value = (value or "").strip("\r\n")
    if not value.strip():
        raise ValueError("empty secret")
    packed = base64.b64encode(value.encode()).decode()
    if credentials.vault_enabled():
        credentials.set(_secret_name(machine_id), packed, user_id)
        return
    path = _secret_path(machine_id, user_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(packed)


def get_secret(machine_id: int, user_id=None) -> str | None:
    packed = None
    if credentials.vault_enabled():
        try:
            packed = credentials.get(_secret_name(machine_id), user_id)
        except Exception:
            packed = None
    if not packed:
        try:
            packed = _secret_path(machine_id, user_id).read_text().strip()
        except OSError:
            packed = None
    if not packed:
        return None
    try:
        return base64.b64decode(packed).decode()
    except Exception:
        return None


def forget_secret(machine_id: int, user_id=None) -> None:
    try:
        if credentials.vault_enabled():
            credentials.delete(_secret_name(machine_id), user_id)
    except Exception:
        pass
    try:
        _secret_path(machine_id, user_id).unlink()
    except OSError:
        pass


# ------------------------------------------------------------------ targets

def host_refusal(host: str) -> str | None:
    """On the shared server, another user's SSH target may not be the server
    itself or anything on its private network (the cloud metadata address, a
    database on localhost). The owner, and dev, may connect anywhere."""
    if not deployment.is_production():
        return None
    try:
        if user_scope.is_owner(user_scope.effective_user_id()):
            return None
    except Exception:
        pass
    host = (host or "").strip()
    if not host:
        return "error: a host is required."
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return f"error: '{host}' does not resolve to an address."
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return (f"error: '{host}' is a private or local address, which can't be reached from "
                    "aanya's server. Use the machine's public address, or install aanya's agent on it "
                    "(machines(action='agent_script')) so it connects out.")
    return None
