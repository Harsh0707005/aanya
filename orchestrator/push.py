"""Phone notifications: aanya can reach a person when the app is closed.

The phone app registers its device token (``POST /push/register``). Anything
on the server that has something for that person calls ``send_to_user`` and
Firebase Cloud Messaging delivers it to every phone they are signed in on.
aanya herself sends through the ``notify_user`` tool.

Setup is one secret: ``FIREBASE_SERVICE_ACCOUNT``, the service-account JSON
(the JSON text, base64 of it, or a path to the file). Without it every send is
a quiet no-op, so nothing else depends on notifications being configured.

Tokens belong to the account that registered them. A token Firebase reports
as gone is deleted. Best-effort throughout: a failed send never breaks the
turn, task or note that asked for it."""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from . import db, user_scope

try:
    import psycopg
except ImportError:  # pragma: no cover
    psycopg = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS push_devices (
    id SERIAL PRIMARY KEY,
    user_key TEXT NOT NULL,
    token TEXT NOT NULL UNIQUE,
    platform TEXT NOT NULL DEFAULT 'android',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS push_devices_user ON push_devices (user_key);
"""
_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727001  # shared with every self-migrating module (see conversations.py)

_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
_TITLE_MAX, _BODY_MAX = 80, 240
_access: dict = {"token": None, "until": 0.0}
_access_lock = threading.Lock()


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
        print(f"[push] warning: store unavailable: {exc}", file=sys.stderr)
        return None


def _key() -> str:
    return str(user_scope.effective_user_id())


def register(token: str, platform: str = "android", user_key: str | None = None) -> bool:
    """Remember this phone for the caller. A token moves to whoever registered it last."""
    token = (token or "").strip()
    if not token or len(token) > 4096:
        return False
    conn = _connect()
    if conn is None:
        return False
    try:
        with conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO push_devices (user_key, token, platform) VALUES (%s, %s, %s) "
                "ON CONFLICT (token) DO UPDATE SET user_key = EXCLUDED.user_key, "
                "platform = EXCLUDED.platform, updated_at = now()",
                (user_key or _key(), token, (platform or "android")[:20]),
            )
        return True
    except Exception as exc:
        print(f"[push] warning: could not save a device: {exc}", file=sys.stderr)
        return False
    finally:
        conn.close()


def unregister(token: str, user_key: str | None = None) -> None:
    conn = _connect()
    if conn is None:
        return
    try:
        with conn, conn.cursor() as cur:
            if user_key is None:
                cur.execute("DELETE FROM push_devices WHERE token = %s", (token,))
            else:
                cur.execute("DELETE FROM push_devices WHERE token = %s AND user_key = %s", (token, user_key))
    except Exception:
        pass
    finally:
        conn.close()


def tokens_for(user_key: str) -> list[str]:
    conn = _connect()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT token FROM push_devices WHERE user_key = %s ORDER BY updated_at DESC LIMIT 10", (user_key,))
            return [r[0] for r in cur.fetchall()]
    except Exception:
        return []
    finally:
        conn.close()


def _service_account() -> dict | None:
    raw = (os.environ.get("FIREBASE_SERVICE_ACCOUNT") or "").strip()
    if not raw:
        return None
    try:
        if raw.startswith("{"):
            return json.loads(raw)
        if os.path.exists(raw):
            with open(raw, encoding="utf-8") as fh:
                return json.load(fh)
        return json.loads(base64.b64decode(raw).decode("utf-8"))
    except Exception as exc:
        print(f"[push] warning: FIREBASE_SERVICE_ACCOUNT is not readable: {type(exc).__name__}", file=sys.stderr)
        return None


def configured() -> bool:
    return _service_account() is not None


def _access_token(account: dict) -> str | None:
    """A short-lived Google token for the messaging API, cached until it is nearly out."""
    with _access_lock:
        if _access["token"] and _access["until"] - 60 > time.time():
            return _access["token"]
        try:
            import jwt
            import requests

            now = int(time.time())
            claim = {"iss": account["client_email"], "scope": _SCOPE, "aud": account["token_uri"], "iat": now, "exp": now + 3600}
            signed = jwt.encode(claim, account["private_key"], algorithm="RS256")
            res = requests.post(account["token_uri"], timeout=15, data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": signed,
            })
            res.raise_for_status()
            data = res.json()
            _access["token"] = data["access_token"]
            _access["until"] = time.time() + int(data.get("expires_in", 3600))
            return _access["token"]
        except Exception as exc:
            print(f"[push] warning: could not get a messaging token: {type(exc).__name__}", file=sys.stderr)
            return None


def _post(account: dict, access: str, message: dict):
    import requests

    url = f"https://fcm.googleapis.com/v1/projects/{account['project_id']}/messages:send"
    return requests.post(url, timeout=15, headers={"Authorization": f"Bearer {access}"}, json={"message": message})


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def plain(text: str) -> str:
    """Markdown marks read badly in a notification; keep the words."""
    import re

    text = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1", str(text or ""))
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[*_`#>]+", "", text)
    return " ".join(text.split())


def send_to_user(user_key: str, title: str, body: str, conversation_id: str | None = None, kind: str = "note") -> int:
    """Send one notification to every phone of this person. Returns how many were accepted."""
    account = _service_account()
    if account is None:
        return 0
    tokens = tokens_for(str(user_key))
    if not tokens:
        return 0
    access = _access_token(account)
    if not access:
        return 0
    data = {"kind": kind}
    if conversation_id:
        data["conversation_id"] = str(conversation_id)
    sent = 0
    for token in tokens:
        message = {
            "token": token,
            "notification": {"title": _clip(plain(title) or "aanya", _TITLE_MAX), "body": _clip(plain(body), _BODY_MAX)},
            "data": data,
            "android": {"priority": "HIGH", "notification": {"channel_id": "aanya"}},
        }
        try:
            res = _post(account, access, message)
            if res.status_code == 200:
                sent += 1
            elif res.status_code in (400, 404) and ("UNREGISTERED" in res.text or "registration-token-not-registered" in res.text or "INVALID_ARGUMENT" in res.text):
                unregister(token)
            else:
                print(f"[push] warning: send answered {res.status_code}", file=sys.stderr)
        except Exception as exc:
            print(f"[push] warning: send failed: {type(exc).__name__}", file=sys.stderr)
    return sent


def send_later(user_key: str, title: str, body: str, conversation_id: str | None = None, kind: str = "note") -> None:
    """Fire and forget, for callers that must not wait on the network."""
    if not (title or body):
        return
    threading.Thread(target=send_to_user, args=(str(user_key), title, body, conversation_id, kind), daemon=True).start()


class _Register(BaseModel):
    token: str = Field(min_length=10, max_length=4096)
    platform: str = "android"


class _Unregister(BaseModel):
    token: str = Field(min_length=10, max_length=4096)


def user_routes(require_auth) -> APIRouter:
    r = APIRouter(dependencies=[Depends(require_auth)])

    @r.post("/push/register")
    def _register(payload: _Register) -> dict:
        return {"ok": register(payload.token, payload.platform), "configured": configured()}

    @r.post("/push/unregister")
    def _unregister(payload: _Unregister) -> dict:
        unregister(payload.token, _key())
        return {"ok": True}

    return r
