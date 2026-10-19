"""WhatsApp Cloud API (Meta) inbound + outbound messaging.

Env (see ``.env.example``):

  WHATSAPP_PHONE_NUMBER_ID   required — Graph phone-number id used in /messages
  WHATSAPP_WABA_ID           optional — WhatsApp Business Account id (docs/ops)
  WHATSAPP_APP_ID            optional — Meta app id (docs/ops)
  WHATSAPP_TOKEN             required — permanent system-user Graph access token
  WHATSAPP_VERIFY_TOKEN      required — string Meta sends back on webhook verify
  WHATSAPP_APP_SECRET        optional — when set, POSTs must carry a valid
                             X-Hub-Signature-256 (HMAC-SHA256 of the raw body)
  WHATSAPP_REPLY_TO          optional — comma-separated E.164 allowlist; only
                             these numbers get an auto-reply. Everyone else is
                             stored and ignored (never message a stranger).

Persistence is best-effort via ``db.connect(DATABASE_URL)`` with the same
once-per-process ``CREATE TABLE IF NOT EXISTS`` pattern as ``command_log``.
A missing/unreachable DB never breaks the webhook handler.

The webhook route returns immediately; allowlisted replies run in a daemon
thread so Meta gets its 200 within a few seconds.
"""

from __future__ import annotations

import hmac
import json
import os
import sys
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from . import db

try:
    import psycopg
    from psycopg.types.json import Jsonb
except ImportError:  # pragma: no cover
    psycopg = None
    Jsonb = None

_GRAPH_VERSION = "v21.0"
_GRAPH_BASE = f"https://graph.facebook.com/{_GRAPH_VERSION}"
_HTTP_TIMEOUT_S = 30
_WA_TEXT_MAX = 4096  # WhatsApp Cloud API text body limit

_SCHEMA = """
CREATE TABLE IF NOT EXISTS whatsapp_messages (
    id BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    direction TEXT NOT NULL,
    wa_message_id TEXT UNIQUE,
    from_number TEXT,
    to_number TEXT,
    msg_type TEXT,
    body TEXT,
    raw JSONB,
    replied_at TIMESTAMPTZ,
    error TEXT
);
CREATE INDEX IF NOT EXISTS whatsapp_messages_created_idx
    ON whatsapp_messages (created_at DESC);
"""

_schema_ready = False
_schema_lock = threading.Lock()
_SCHEMA_LOCK_KEY = 727042


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def is_configured() -> bool:
    """True when the essentials needed to verify + send are present."""
    return bool(
        _env("WHATSAPP_PHONE_NUMBER_ID")
        and _env("WHATSAPP_TOKEN")
        and _env("WHATSAPP_VERIFY_TOKEN")
    )


def _phone_number_id() -> str:
    return _env("WHATSAPP_PHONE_NUMBER_ID")


def _token() -> str:
    return _env("WHATSAPP_TOKEN")


def _verify_token() -> str:
    return _env("WHATSAPP_VERIFY_TOKEN")


def _reply_allowlist() -> set[str]:
    raw = _env("WHATSAPP_REPLY_TO")
    if not raw:
        return set()
    return {_normalize_msisdn(part) for part in raw.split(",") if part.strip()}


def _normalize_msisdn(value: str) -> str:
    """Digits-only form so ``+1 555…`` and ``1555…`` compare equal."""
    return "".join(ch for ch in (value or "") if ch.isdigit())


def is_allowlisted(from_number: str) -> bool:
    allow = _reply_allowlist()
    if not allow:
        return False
    return _normalize_msisdn(from_number) in allow


# ---------------------------------------------------------------------------
# Webhook verification handshake (GET)
# ---------------------------------------------------------------------------

def verify_challenge(mode: str | None, token: str | None, challenge: str | None) -> str | None:
    """Echo ``challenge`` iff Meta's subscribe handshake matches our verify token.

    Constant-time compare on the token. Returns None on any mismatch / missing
    field so the route can 403.
    """
    if (mode or "").strip() != "subscribe":
        return None
    expected = _verify_token()
    provided = (token or "").strip()
    if not expected or not provided:
        return None
    if not hmac.compare_digest(expected, provided):
        return None
    if challenge is None or challenge == "":
        return None
    return str(challenge)


# ---------------------------------------------------------------------------
# Graph API send
# ---------------------------------------------------------------------------

class WhatsAppAPIError(RuntimeError):
    """Raised when Meta rejects a send. ``.code`` is Meta's error code when known."""

    def __init__(self, message: str, *, code: int | None = None, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status


def _post_messages(payload: dict) -> dict:
    """POST ``payload`` to ``/{phone-number-id}/messages``. Never logs the token."""
    phone_id = _phone_number_id()
    token = _token()
    if not phone_id or not token:
        raise WhatsAppAPIError("WhatsApp Cloud API is not configured")
    url = f"{_GRAPH_BASE}/{phone_id}/messages"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_S) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = int(resp.status)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        code, msg = _parse_meta_error(detail)
        raise WhatsAppAPIError(
            f"WhatsApp API HTTP {exc.code}: {msg}" + (f" (code={code})" if code is not None else ""),
            code=code,
            status=int(exc.code),
        ) from None
    except Exception as exc:  # noqa: BLE001 — network / timeout
        raise WhatsAppAPIError(f"WhatsApp API request failed: {type(exc).__name__}: {exc}") from None

    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        raise WhatsAppAPIError(
            f"WhatsApp API returned non-JSON (HTTP {status}): {raw[:200]!r}"
        ) from exc
    if not isinstance(parsed, dict):
        raise WhatsAppAPIError(f"WhatsApp API returned unexpected JSON: {type(parsed).__name__}")
    if "error" in parsed:
        code, msg = _parse_meta_error(raw)
        raise WhatsAppAPIError(
            f"WhatsApp API error: {msg}" + (f" (code={code})" if code is not None else ""),
            code=code,
            status=status,
        )
    return parsed


def _parse_meta_error(raw: str) -> tuple[int | None, str]:
    try:
        data = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return None, (raw or "unknown error")[:300]
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        return None, (raw or "unknown error")[:300]
    code = err.get("code")
    try:
        code_i = int(code) if code is not None else None
    except (TypeError, ValueError):
        code_i = None
    msg = err.get("message") or err.get("error_user_msg") or raw[:300] or "unknown error"
    return code_i, str(msg)


def send_text(to_e164: str, body: str) -> dict:
    """Send a plain-text WhatsApp message. ``to_e164`` may include a leading +."""
    to = _normalize_msisdn(to_e164)
    text = (body or "").strip()
    if not to:
        raise WhatsAppAPIError("send_text: empty recipient")
    if not text:
        raise WhatsAppAPIError("send_text: empty body")
    if len(text) > _WA_TEXT_MAX:
        text = text[: _WA_TEXT_MAX - 1] + "…"
    return _post_messages({
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "text",
        "text": {"preview_url": False, "body": text},
    })


def send_template(
    to_e164: str,
    name: str,
    language_code: str,
    components: list | None = None,
) -> dict:
    """Send a pre-approved template message."""
    to = _normalize_msisdn(to_e164)
    if not to:
        raise WhatsAppAPIError("send_template: empty recipient")
    if not (name or "").strip():
        raise WhatsAppAPIError("send_template: empty template name")
    if not (language_code or "").strip():
        raise WhatsAppAPIError("send_template: empty language_code")
    template: dict[str, Any] = {
        "name": name.strip(),
        "language": {"code": language_code.strip()},
    }
    if components:
        template["components"] = components
    return _post_messages({
        "messaging_product": "whatsapp",
        "to": to,
        "type": "template",
        "template": template,
    })


# ---------------------------------------------------------------------------
# Inbound parsing
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class InboundMessage:
    wa_message_id: str
    from_number: str
    timestamp: str
    msg_type: str
    body: str
    raw: dict
    to_number: str = ""


@dataclass(frozen=True)
class ParseResult:
    messages: list[InboundMessage]
    status_count: int


def parse_inbound(payload: dict | None) -> ParseResult:
    """Walk a Meta webhook payload; return messages + how many status events seen.

    Tolerates missing / empty ``entry``, ``changes``, ``value``, and the
    ``messaging_product`` field — never raises on shape quirks.
    """
    messages: list[InboundMessage] = []
    status_count = 0
    if not isinstance(payload, dict):
        return ParseResult(messages, status_count)

    entries = payload.get("entry") or []
    if not isinstance(entries, list):
        return ParseResult(messages, status_count)

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        changes = entry.get("changes") or []
        if not isinstance(changes, list):
            continue
        for change in changes:
            if not isinstance(change, dict):
                continue
            value = change.get("value") or {}
            if not isinstance(value, dict):
                continue
            # messaging_product may be absent on some edge payloads — ignore.
            meta = value.get("metadata") if isinstance(value.get("metadata"), dict) else {}
            to_number = str(meta.get("display_phone_number") or meta.get("phone_number_id") or "")

            statuses = value.get("statuses") or []
            if isinstance(statuses, list):
                status_count += len(statuses)

            inbound = value.get("messages") or []
            if not isinstance(inbound, list):
                continue
            for msg in inbound:
                if not isinstance(msg, dict):
                    continue
                wa_id = str(msg.get("id") or "").strip()
                from_number = str(msg.get("from") or "").strip()
                if not wa_id or not from_number:
                    continue
                msg_type = str(msg.get("type") or "unknown")
                body = _extract_body(msg)
                messages.append(InboundMessage(
                    wa_message_id=wa_id,
                    from_number=from_number,
                    timestamp=str(msg.get("timestamp") or ""),
                    msg_type=msg_type,
                    body=body,
                    raw=msg,
                    to_number=to_number,
                ))
    return ParseResult(messages, status_count)


def _extract_body(msg: dict) -> str:
    """Pull the human-readable text out of a message object."""
    msg_type = str(msg.get("type") or "")
    if msg_type == "text":
        text = msg.get("text") or {}
        if isinstance(text, dict):
            return str(text.get("body") or "").strip()
        return ""
    # Button / interactive quick-reply title when trivially present.
    if msg_type == "button":
        button = msg.get("button") or {}
        if isinstance(button, dict):
            return str(button.get("text") or button.get("payload") or "").strip()
    if msg_type == "interactive":
        interactive = msg.get("interactive") or {}
        if isinstance(interactive, dict):
            for key in ("button_reply", "list_reply"):
                reply = interactive.get(key) or {}
                if isinstance(reply, dict):
                    title = str(reply.get("title") or reply.get("id") or "").strip()
                    if title:
                        return title
    return ""


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def _db_available() -> bool:
    return bool(psycopg is not None and os.environ.get("DATABASE_URL"))


def _connect():
    conn = db.connect(os.environ["DATABASE_URL"], connect_timeout=5)
    _ensure_schema(conn)
    return conn


def _ensure_schema(conn) -> None:
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK_KEY,))
            cur.execute(_SCHEMA)
        conn.commit()
        _schema_ready = True


def store_inbound(msg: InboundMessage) -> bool:
    """Insert an inbound row. Returns True if newly inserted, False on conflict/skip.

    Best-effort: DB outage returns False (treated as "do not reply" so we never
    double-answer after a flaky insert that actually landed).
    """
    if not _db_available():
        return True  # no DB → still allow the in-process reply path in tests/dev
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO whatsapp_messages
                        (direction, wa_message_id, from_number, to_number, msg_type, body, raw)
                    VALUES ('in', %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (wa_message_id) DO NOTHING
                    RETURNING id
                    """,
                    (
                        msg.wa_message_id,
                        msg.from_number,
                        msg.to_number or None,
                        msg.msg_type,
                        msg.body or None,
                        Jsonb(msg.raw) if Jsonb is not None else json.dumps(msg.raw),
                    ),
                )
                row = cur.fetchone()
            conn.commit()
            return row is not None
    except Exception as exc:  # noqa: BLE001 — observer only
        print(f"[whatsapp] store_inbound failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return False


def store_outbound(
    *,
    to_number: str,
    body: str,
    wa_message_id: str | None = None,
    raw: dict | None = None,
    error: str | None = None,
    in_reply_to: str | None = None,
) -> None:
    """Record an outbound send (or a failed attempt). Best-effort, never raises."""
    if not _db_available():
        return
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO whatsapp_messages
                        (direction, wa_message_id, from_number, to_number, msg_type, body, raw, error)
                    VALUES ('out', %s, %s, %s, 'text', %s, %s, %s)
                    ON CONFLICT (wa_message_id) DO NOTHING
                    """,
                    (
                        wa_message_id,
                        _phone_number_id() or None,
                        _normalize_msisdn(to_number) or to_number,
                        body,
                        Jsonb(raw) if (Jsonb is not None and raw is not None) else (
                            json.dumps(raw) if raw is not None else None
                        ),
                        error,
                    ),
                )
                if in_reply_to and not error:
                    cur.execute(
                        """
                        UPDATE whatsapp_messages
                           SET replied_at = now()
                         WHERE wa_message_id = %s AND direction = 'in'
                        """,
                        (in_reply_to,),
                    )
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        print(f"[whatsapp] store_outbound failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Webhook handling + auto-reply
# ---------------------------------------------------------------------------

def handle_webhook(payload: dict) -> dict:
    """Parse, persist, and (for allowlisted senders) queue an auto-reply.

    Always returns a small summary dict; never raises on payload shape.
    """
    result = parse_inbound(payload if isinstance(payload, dict) else {})
    queued = 0
    stored = 0
    for msg in result.messages:
        inserted = store_inbound(msg)
        if inserted:
            stored += 1
        if not inserted:
            continue  # Meta retry of a message we already handled
        if not msg.body:
            continue
        if not is_allowlisted(msg.from_number):
            continue
        _spawn_reply(msg)
        queued += 1
    return {
        "messages": len(result.messages),
        "statuses": result.status_count,
        "stored": stored,
        "replies_queued": queued,
    }


def _spawn_reply(msg: InboundMessage) -> None:
    t = threading.Thread(
        target=_auto_reply,
        args=(msg,),
        name=f"wa-reply-{msg.wa_message_id[:12]}",
        daemon=True,
    )
    t.start()


def _auto_reply(msg: InboundMessage) -> None:
    """Run the agent on the inbound text and send the answer back."""
    answer = ""
    try:
        from .core import run as core_run

        answer = core_run(msg.body, source="whatsapp") or ""
        answer = str(answer).strip()
        if not answer:
            answer = "(no reply)"
        resp = send_text(msg.from_number, answer)
        out_id = None
        messages = resp.get("messages") if isinstance(resp, dict) else None
        if isinstance(messages, list) and messages and isinstance(messages[0], dict):
            out_id = messages[0].get("id")
        store_outbound(
            to_number=msg.from_number,
            body=answer,
            wa_message_id=str(out_id) if out_id else None,
            raw=resp if isinstance(resp, dict) else None,
            in_reply_to=msg.wa_message_id,
        )
    except Exception as exc:  # noqa: BLE001 — never crash the worker thread
        err = f"{type(exc).__name__}: {exc}"
        print(f"[whatsapp] auto-reply failed: {err}", file=sys.stderr, flush=True)
        store_outbound(
            to_number=msg.from_number,
            body=answer or msg.body,
            error=err,
            in_reply_to=msg.wa_message_id,
        )
