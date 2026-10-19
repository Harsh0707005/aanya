"""WhatsApp Cloud API (Meta) inbound + outbound messaging.

Env (see ``.env.example``):

  WHATSAPP_PHONE_NUMBER_ID   required — Graph phone-number id used in /messages
  WHATSAPP_WABA_ID           WhatsApp Business Account id — needed to subscribe
                             the app to the WABA's webhooks (delivery statuses)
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
ALTER TABLE whatsapp_messages ADD COLUMN IF NOT EXISTS status TEXT;
ALTER TABLE whatsapp_messages ADD COLUMN IF NOT EXISTS status_at TIMESTAMPTZ;
-- Media on a message (image/document/audio/video) + the saved-file id so the
-- admin panel can show what was sent / received.
ALTER TABLE whatsapp_messages ADD COLUMN IF NOT EXISTS media_kind TEXT;
ALTER TABLE whatsapp_messages ADD COLUMN IF NOT EXISTS media_filename TEXT;
ALTER TABLE whatsapp_messages ADD COLUMN IF NOT EXISTS media_mime TEXT;
ALTER TABLE whatsapp_messages ADD COLUMN IF NOT EXISTS media_file_id TEXT;
CREATE TABLE IF NOT EXISTS whatsapp_status_events (
    id BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    wa_message_id TEXT,
    status TEXT,
    recipient TEXT,
    ts TEXT,
    error_code INTEGER,
    error_title TEXT,
    error_message TEXT,
    raw JSONB
);
CREATE INDEX IF NOT EXISTS whatsapp_status_events_created_idx
    ON whatsapp_status_events (created_at DESC);
CREATE INDEX IF NOT EXISTS whatsapp_status_events_wamid_idx
    ON whatsapp_status_events (wa_message_id);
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


def waba_id() -> str:
    return _env("WHATSAPP_WABA_ID")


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
# Pluggable message handler.
#
# This module is pure transport (parse / send / persist) and deliberately does
# NOT import the agent loop, user accounts, or the task runner. The brain
# registers a handler (``whatsapp_agent.handle_inbound``) at server startup;
# when one is set, every new inbound text message is routed to it and the
# handler owns the whole reply (resolving the sender to an account, running
# the turn as that user, etc.). When no handler is registered — a plain CLI /
# test context, or a server without the brain — we fall back to the legacy
# ``WHATSAPP_REPLY_TO`` env allowlist auto-reply below, so nothing regresses.
# ---------------------------------------------------------------------------

_MESSAGE_HANDLER = None


def set_message_handler(handler) -> None:
    """Register the callable the webhook routes each new inbound text message
    to (``handler(InboundMessage)``). Pass ``None`` to restore the legacy
    env-allowlist auto-reply path (tests)."""
    global _MESSAGE_HANDLER
    _MESSAGE_HANDLER = handler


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
# Graph helpers + webhook subscription (so Meta actually sends us callbacks)
# ---------------------------------------------------------------------------

def _graph_request(path: str, method: str = "GET", payload: dict | None = None) -> dict:
    """Call an arbitrary Graph node under the configured token. Never logs the token."""
    token = _token()
    if not token:
        raise WhatsAppAPIError("WhatsApp Cloud API is not configured (no token)")
    url = f"{_GRAPH_BASE}/{path.lstrip('/')}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_S) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = int(resp.status)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        code, msg = _parse_meta_error(detail)
        raise WhatsAppAPIError(
            f"WhatsApp API HTTP {exc.code}: {msg}" + (f" (code={code})" if code is not None else ""),
            code=code, status=int(exc.code),
        ) from None
    except Exception as exc:  # noqa: BLE001 — network / timeout
        raise WhatsAppAPIError(f"WhatsApp API request failed: {type(exc).__name__}: {exc}") from None
    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        raise WhatsAppAPIError(f"WhatsApp API returned non-JSON (HTTP {status}): {raw[:200]!r}") from exc
    if isinstance(parsed, dict) and "error" in parsed:
        code, msg = _parse_meta_error(raw)
        raise WhatsAppAPIError(
            f"WhatsApp API error: {msg}" + (f" (code={code})" if code is not None else ""),
            code=code, status=status,
        )
    return parsed if isinstance(parsed, dict) else {"data": parsed}


def _require_waba(explicit: str | None) -> str:
    wid = (explicit or waba_id()).strip()
    if not wid:
        raise WhatsAppAPIError(
            "no WABA id: set WHATSAPP_WABA_ID (the WhatsApp Business Account that "
            "owns this phone number) or pass one explicitly"
        )
    return wid


def subscribe_webhook(waba: str | None = None) -> dict:
    """Subscribe this app to the WABA's webhooks — ``POST /{WABA}/subscribed_apps``.

    Without this, Meta sends NO webhook events (inbound messages or delivery
    statuses) for the account, so every send looks like it vanishes."""
    return _graph_request(f"{_require_waba(waba)}/subscribed_apps", method="POST")


def subscribed_apps(waba: str | None = None) -> dict:
    """List apps subscribed to the WABA's webhooks — ``GET /{WABA}/subscribed_apps``."""
    return _graph_request(f"{_require_waba(waba)}/subscribed_apps", method="GET")


def phone_numbers(waba: str | None = None) -> dict:
    """List the phone numbers on a WABA — ``GET /{WABA}/phone_numbers``.

    Use this to confirm WHATSAPP_PHONE_NUMBER_ID actually belongs to
    WHATSAPP_WABA_ID (the config drift that sent the test in circles)."""
    return _graph_request(
        f"{_require_waba(waba)}/phone_numbers?fields=id,display_phone_number,verified_name,quality_rating",
        method="GET",
    )


# ---------------------------------------------------------------------------
# Media: download (inbound) + upload & send (outbound)
# ---------------------------------------------------------------------------

_MEDIA_MAX_BYTES = 25 * 1024 * 1024  # matches attachments.py's upload cap


def download_media(media_id: str) -> tuple[bytes, str]:
    """Fetch an inbound media file's bytes + mime type. Two hops: GET the media
    node for its (short-lived) download URL, then GET that URL with the token."""
    meta = _graph_request(str(media_id).strip())
    url = str(meta.get("url") or "").strip()
    mime = str(meta.get("mime_type") or "").split(";")[0].strip()
    size = meta.get("file_size")
    try:
        if size is not None and int(size) > _MEDIA_MAX_BYTES:
            raise WhatsAppAPIError(f"media too large ({int(size):,} bytes)")
    except (TypeError, ValueError):
        pass
    if not url:
        raise WhatsAppAPIError("media node has no download url")
    token = _token()
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {token}", "User-Agent": "aanya"}, method="GET"
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = resp.read(_MEDIA_MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise WhatsAppAPIError(f"media download HTTP {exc.code}") from None
    except Exception as exc:  # noqa: BLE001
        raise WhatsAppAPIError(f"media download failed: {type(exc).__name__}: {exc}") from None
    if len(data) > _MEDIA_MAX_BYTES:
        raise WhatsAppAPIError("media exceeds the size limit")
    return data, mime


def upload_media(data: bytes, mime_type: str, filename: str = "file") -> str:
    """Upload bytes to the WhatsApp phone number's media store; returns the
    media id to send with. multipart/form-data, built by hand (no requests dep)."""
    phone_id = _phone_number_id()
    token = _token()
    if not phone_id or not token:
        raise WhatsAppAPIError("WhatsApp Cloud API is not configured")
    mime = (mime_type or "application/octet-stream").split(";")[0].strip() or "application/octet-stream"
    boundary = "----aanya" + os.urandom(16).hex()
    crlf = b"\r\n"

    def _part(name: str, value: str) -> bytes:
        return (
            f'--{boundary}{crlf.decode()}Content-Disposition: form-data; name="{name}"'
            f'{crlf.decode()}{crlf.decode()}{value}{crlf.decode()}'
        ).encode("utf-8")

    body = b"".join([
        _part("messaging_product", "whatsapp"),
        _part("type", mime),
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="{_safe_media_name(filename)}"\r\nContent-Type: {mime}\r\n\r\n'
        ).encode("utf-8"),
        data, crlf,
        f"--{boundary}--{crlf.decode()}".encode("utf-8"),
    ])
    url = f"{_GRAPH_BASE}/{phone_id}/media"
    req = urllib.request.Request(
        url, data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_S) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        code, msg = _parse_meta_error(detail)
        raise WhatsAppAPIError(f"media upload HTTP {exc.code}: {msg}", code=code, status=int(exc.code)) from None
    except Exception as exc:  # noqa: BLE001
        raise WhatsAppAPIError(f"media upload failed: {type(exc).__name__}: {exc}") from None
    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        raise WhatsAppAPIError(f"media upload returned non-JSON: {raw[:160]!r}") from None
    mid = str((parsed or {}).get("id") or "").strip()
    if not mid:
        raise WhatsAppAPIError(f"media upload returned no id: {raw[:160]!r}")
    return mid


def _safe_media_name(name: str) -> str:
    base = "".join(c for c in (name or "file") if c.isalnum() or c in "._- ").strip() or "file"
    return base[:120]


# The exact MIME types the WhatsApp Cloud API accepts for an outbound file.
_WA_ACCEPTED_MIMES = frozenset({
    "image/jpeg", "image/png", "image/webp",
    "audio/aac", "audio/mp4", "audio/mpeg", "audio/amr", "audio/ogg", "audio/opus",
    "video/mp4", "video/3gpp",
    "application/pdf", "text/plain",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
})


def outbound_media_mime(mime_type: str) -> str:
    """Coerce a file's MIME to one WhatsApp will accept. Text-like types
    (markdown, csv, json, html, yaml, …) send as text/plain — the file keeps
    its name and the content is intact; this is what makes an aanya-authored
    .md note actually deliver instead of being rejected as 'text/markdown'."""
    m = (mime_type or "").split(";")[0].strip().lower()
    if m in _WA_ACCEPTED_MIMES:
        return m
    if m.startswith("text/") or m in (
        "application/json", "application/xml", "application/x-yaml", "application/yaml",
        "application/javascript", "application/rtf",
    ):
        return "text/plain"
    # Last resort for anything else we produced — most are text; a true binary
    # mismatch will be reported by Meta and handled by the caller.
    return "text/plain"


def _kind_for_mime(mime_type: str, filename: str = "") -> str:
    """WhatsApp message type for an outbound file. Only jpeg/png send as image;
    other images and everything non-audio/video go as a document (safe default
    that always renders and keeps the filename)."""
    m = (mime_type or "").lower()
    if m in ("image/jpeg", "image/png"):
        return "image"
    if m.startswith("audio/"):
        return "audio"
    if m == "video/mp4" or m.startswith("video/"):
        return "video"
    return "document"


def send_media(
    to_e164: str,
    kind: str,
    media_id: str,
    *,
    caption: str = "",
    filename: str = "",
) -> dict:
    """Send an already-uploaded media file (image/document/audio/video)."""
    to = _normalize_msisdn(to_e164)
    if not to:
        raise WhatsAppAPIError("send_media: empty recipient")
    if kind not in ("image", "document", "audio", "video"):
        kind = "document"
    obj: dict[str, Any] = {"id": media_id}
    # audio can't carry a caption; documents keep their filename.
    if caption and kind in ("image", "video", "document"):
        obj["caption"] = caption[: _WA_TEXT_MAX - 1]
    if kind == "document" and filename:
        obj["filename"] = filename[:240]
    return _post_messages({
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": kind,
        kind: obj,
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
    # For image/document/audio/video/sticker messages: {kind, id, mime_type,
    # filename, caption, voice}. None for a plain text message.
    media: dict | None = None


@dataclass(frozen=True)
class StatusEvent:
    """A delivery-status callback for an outbound message (sent/delivered/read/failed)."""
    wa_message_id: str
    status: str
    recipient: str = ""
    timestamp: str = ""
    error_code: int | None = None
    error_title: str = ""
    error_message: str = ""
    raw: dict | None = None


@dataclass(frozen=True)
class ParseResult:
    messages: list[InboundMessage]
    status_count: int
    statuses: tuple[StatusEvent, ...] = ()


def parse_inbound(payload: dict | None) -> ParseResult:
    """Walk a Meta webhook payload; return messages + how many status events seen.

    Tolerates missing / empty ``entry``, ``changes``, ``value``, and the
    ``messaging_product`` field — never raises on shape quirks.
    """
    messages: list[InboundMessage] = []
    statuses: list[StatusEvent] = []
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

            raw_statuses = value.get("statuses") or []
            if isinstance(raw_statuses, list):
                status_count += len(raw_statuses)
                for st in raw_statuses:
                    if not isinstance(st, dict):
                        continue
                    wamid = str(st.get("id") or "").strip()
                    if not wamid:
                        continue
                    code = title = detail = None
                    errs = st.get("errors")
                    if isinstance(errs, list) and errs and isinstance(errs[0], dict):
                        e0 = errs[0]
                        raw_code = e0.get("code")
                        try:
                            code = int(raw_code) if raw_code is not None else None
                        except (TypeError, ValueError):
                            code = None
                        title = str(e0.get("title") or "") or None
                        ed = e0.get("error_data")
                        detail = str(
                            (ed.get("details") if isinstance(ed, dict) else None)
                            or e0.get("message") or ""
                        ) or None
                    statuses.append(StatusEvent(
                        wa_message_id=wamid,
                        status=str(st.get("status") or "").strip(),
                        recipient=str(st.get("recipient_id") or "").strip(),
                        timestamp=str(st.get("timestamp") or ""),
                        error_code=code,
                        error_title=title or "",
                        error_message=detail or "",
                        raw=st,
                    ))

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
                media = _extract_media(msg)
                body = _extract_body(msg)
                if not body and media:
                    body = media.get("caption") or ""
                messages.append(InboundMessage(
                    wa_message_id=wa_id,
                    from_number=from_number,
                    timestamp=str(msg.get("timestamp") or ""),
                    msg_type=msg_type,
                    body=body,
                    raw=msg,
                    to_number=to_number,
                    media=media,
                ))
    return ParseResult(messages, status_count, tuple(statuses))


_MEDIA_KINDS = ("image", "document", "audio", "video", "sticker")


def _extract_media(msg: dict) -> dict | None:
    """Media descriptor for an image/document/audio/video/sticker message, or
    None. The bytes are fetched later with ``download_media(id)``."""
    kind = str(msg.get("type") or "")
    if kind not in _MEDIA_KINDS:
        return None
    obj = msg.get(kind)
    if not isinstance(obj, dict):
        return None
    mid = str(obj.get("id") or "").strip()
    if not mid:
        return None
    return {
        "kind": kind,
        "id": mid,
        "mime_type": str(obj.get("mime_type") or "").split(";")[0].strip(),
        "filename": str(obj.get("filename") or "").strip(),
        "caption": str(obj.get("caption") or "").strip(),
        "voice": bool(obj.get("voice")),
    }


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
                media = msg.media or {}
                cur.execute(
                    """
                    INSERT INTO whatsapp_messages
                        (direction, wa_message_id, from_number, to_number, msg_type, body, raw,
                         media_kind, media_filename, media_mime)
                    VALUES ('in', %s, %s, %s, %s, %s, %s, %s, %s, %s)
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
                        media.get("kind") or None,
                        media.get("filename") or None,
                        media.get("mime_type") or None,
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
    media_kind: str | None = None,
    media_filename: str | None = None,
    media_mime: str | None = None,
    media_file_id: str | None = None,
) -> None:
    """Record an outbound send (or a failed attempt). Best-effort, never raises.
    ``media_*`` record a file aanya sent (so the admin panel can show it)."""
    if not _db_available():
        return
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO whatsapp_messages
                        (direction, wa_message_id, from_number, to_number, msg_type, body, raw, error,
                         media_kind, media_filename, media_mime, media_file_id)
                    VALUES ('out', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (wa_message_id) DO NOTHING
                    """,
                    (
                        wa_message_id,
                        _phone_number_id() or None,
                        _normalize_msisdn(to_number) or to_number,
                        media_kind or "text",
                        body,
                        Jsonb(raw) if (Jsonb is not None and raw is not None) else (
                            json.dumps(raw) if raw is not None else None
                        ),
                        error,
                        media_kind or None,
                        media_filename or None,
                        media_mime or None,
                        media_file_id or None,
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


def set_inbound_media_file(wa_message_id: str, file_id: str, mime: str | None = None) -> None:
    """Link an inbound media message to the saved file (its upload id), so the
    admin panel can show it. Best-effort."""
    if not _db_available() or not wa_message_id or not file_id:
        return
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE whatsapp_messages SET media_file_id = %s, "
                    "media_mime = COALESCE(media_mime, %s) "
                    "WHERE wa_message_id = %s AND direction = 'in'",
                    (file_id, mime or None, wa_message_id),
                )
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        print(f"[whatsapp] set_inbound_media_file failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)


def resolve_media_file(file_id: str):
    """On-disk path for a saved WhatsApp media file (inbound upload OR outbound
    store), by id. ADMIN use — no per-user access gate (the caller is an
    authenticated admin). Returns a ``Path`` or None."""
    import re

    fid = (file_id or "").strip()
    if not re.fullmatch(r"[0-9a-f]{32}", fid):
        return None
    roots = []
    try:
        from .attachments import upload_dir

        roots.append(upload_dir())
    except Exception:  # noqa: BLE001
        pass
    try:
        from .outbound_files import outbound_dir

        roots.append(outbound_dir())
    except Exception:  # noqa: BLE001
        pass
    for root in roots:
        try:
            for m in root.glob(f"{fid}_*"):
                if m.is_file():
                    return m
        except Exception:  # noqa: BLE001
            continue
    return None


def store_status(ev: StatusEvent) -> None:
    """Record a delivery-status callback and reflect it onto the outbound row.

    This is what turns a blind ``accepted`` into a visible ``delivered`` /
    ``failed`` + Meta error code. Best-effort, never raises."""
    if not _db_available():
        return
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO whatsapp_status_events
                        (wa_message_id, status, recipient, ts,
                         error_code, error_title, error_message, raw)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        ev.wa_message_id,
                        ev.status or None,
                        ev.recipient or None,
                        ev.timestamp or None,
                        ev.error_code,
                        ev.error_title or None,
                        ev.error_message or None,
                        Jsonb(ev.raw) if (Jsonb is not None and ev.raw is not None) else (
                            json.dumps(ev.raw) if ev.raw is not None else None
                        ),
                    ),
                )
                err = None
                if ev.status == "failed":
                    err = f"failed (code={ev.error_code})" + (
                        f": {ev.error_message}" if ev.error_message else "")
                cur.execute(
                    """
                    UPDATE whatsapp_messages
                       SET status = %s, status_at = now(),
                           error = COALESCE(%s, error)
                     WHERE wa_message_id = %s AND direction = 'out'
                    """,
                    (ev.status or None, err, ev.wa_message_id),
                )
            conn.commit()
    except Exception as exc:  # noqa: BLE001 — observer only
        print(f"[whatsapp] store_status failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)


def recent_statuses(limit: int = 20) -> list[dict]:
    """Most-recent delivery-status callbacks, newest first. Best-effort → []."""
    if not _db_available():
        return []
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT wa_message_id, status, recipient, error_code,
                           error_title, error_message, created_at
                      FROM whatsapp_status_events
                     ORDER BY id DESC
                     LIMIT %s
                    """,
                    (max(1, min(int(limit or 20), 200)),),
                )
                rows = cur.fetchall()
        return [
            {
                "wa_message_id": r[0], "status": r[1], "recipient": r[2],
                "error_code": r[3], "error_title": r[4], "error_message": r[5],
                "at": r[6].isoformat() if r[6] else None,
            }
            for r in rows
        ]
    except Exception as exc:  # noqa: BLE001
        print(f"[whatsapp] recent_statuses failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return []


# ---------------------------------------------------------------------------
# Admin panel: every WhatsApp conversation across all users
# ---------------------------------------------------------------------------

# The external party's number: who sent an inbound / who an outbound went to.
_PEER = "CASE WHEN direction = 'in' THEN from_number ELSE to_number END"


def admin_conversations(limit: int = 50, offset: int = 0, search: str | None = None) -> dict:
    """One row per WhatsApp number (a conversation thread), newest activity
    first, joined to the linked aanya account when there is one. Admin use.
    Best-effort → empty on any failure."""
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    if not _db_available():
        return {"items": [], "total": 0, "limit": limit, "offset": offset}
    q = (search or "").strip()
    peer_m = "CASE WHEN m.direction = 'in' THEN m.from_number ELSE m.to_number END"
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                where = f"COALESCE({peer_m}, '') <> ''"
                search_join = f"LEFT JOIN whatsapp_links sl ON sl.phone = ({peer_m}) " if q else ""
                search_filter = (
                    f"AND ({peer_m} ILIKE %s OR sl.contact_name ILIKE %s OR sl.contact_email ILIKE %s)"
                    if q else ""
                )
                cur.execute(
                    f"""
                    WITH threads AS (
                        SELECT ({peer_m}) AS peer, m.created_at AS created_at,
                               m.direction AS direction, m.body AS body
                        FROM whatsapp_messages m {search_join}
                        WHERE {where} {search_filter}
                    )
                    SELECT peer, count(*) AS n, max(created_at) AS last_at,
                           (array_agg(body ORDER BY created_at DESC))[1] AS last_body,
                           (array_agg(direction ORDER BY created_at DESC))[1] AS last_dir
                    FROM threads
                    GROUP BY peer
                    ORDER BY last_at DESC
                    LIMIT %s OFFSET %s
                    """,
                    ([f"%{q}%", f"%{q}%", f"%{q}%"] if q else []) + [limit, offset],
                )
                rows = cur.fetchall()
                # Total distinct threads (for pagination).
                cur.execute(
                    f"SELECT count(DISTINCT ({peer_m})) FROM whatsapp_messages m "
                    f"WHERE COALESCE({peer_m}, '') <> ''"
                )
                total = int((cur.fetchone() or [0])[0] or 0)

                peers = [r[0] for r in rows]
                links: dict[str, dict] = {}
                if peers:
                    cur.execute(
                        """
                        SELECT l.phone, l.contact_name, l.contact_email, l.user_id,
                               l.origin, u.email, u.display_name
                        FROM whatsapp_links l
                        LEFT JOIN users u ON u.id = l.user_id
                        WHERE l.phone = ANY(%s)
                        """,
                        (peers,),
                    )
                    for lr in cur.fetchall():
                        links[lr[0]] = {
                            "contact_name": lr[1], "contact_email": lr[2],
                            "user_id": str(lr[3]) if lr[3] else None,
                            "origin": lr[4],
                            "account_email": lr[5], "account_name": lr[6],
                        }
        items = []
        for r in rows:
            peer = r[0]
            link = links.get(peer, {})
            items.append({
                "phone": peer,
                "name": link.get("contact_name") or link.get("account_name"),
                "email": link.get("contact_email") or link.get("account_email"),
                "user_id": link.get("user_id"),
                "origin": link.get("origin"),
                "linked": bool(link.get("user_id")),
                "message_count": int(r[1] or 0),
                "last_at": r[2].isoformat() if r[2] else None,
                "last_body": (r[3] or "")[:160],
                "last_direction": r[4],
            })
        return {"items": items, "total": total, "limit": limit, "offset": offset}
    except Exception as exc:  # noqa: BLE001
        print(f"[whatsapp] admin_conversations failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return {"items": [], "total": 0, "limit": limit, "offset": offset}


def admin_messages(phone: str, limit: int = 200, offset: int = 0) -> dict:
    """Every message in one conversation (one external number), oldest first.
    Admin use. Best-effort → empty on failure."""
    peer = _normalize_msisdn(phone) or (phone or "").strip()
    limit = max(1, min(int(limit or 200), 500))
    offset = max(0, int(offset or 0))
    if not peer or not _db_available():
        return {"phone": peer, "contact": None, "items": [], "total": 0, "limit": limit, "offset": offset}
    try:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT count(*) FROM whatsapp_messages WHERE ({_PEER}) = %s", (peer,)
                )
                total = int((cur.fetchone() or [0])[0] or 0)
                cur.execute(
                    f"""
                    SELECT id, created_at, direction, msg_type, body, status, error, wa_message_id,
                           media_kind, media_filename, media_mime, media_file_id
                    FROM whatsapp_messages
                    WHERE ({_PEER}) = %s
                    ORDER BY id ASC
                    LIMIT %s OFFSET %s
                    """,
                    (peer, limit, offset),
                )
                rows = cur.fetchall()
                cur.execute(
                    """
                    SELECT l.contact_name, l.contact_email, l.user_id, l.origin,
                           u.email, u.display_name
                    FROM whatsapp_links l LEFT JOIN users u ON u.id = l.user_id
                    WHERE l.phone = %s
                    """,
                    (peer,),
                )
                cr = cur.fetchone()
        contact = None
        if cr:
            contact = {
                "name": cr[0] or cr[5], "email": cr[1] or cr[4],
                "user_id": str(cr[2]) if cr[2] else None, "origin": cr[3],
                "linked": bool(cr[2]),
            }
        items = [
            {
                "id": r[0], "at": r[1].isoformat() if r[1] else None,
                "direction": r[2], "type": r[3], "body": r[4],
                "status": r[5], "error": r[6], "wa_message_id": r[7],
                "media_kind": r[8], "media_filename": r[9],
                "media_mime": r[10], "media_file_id": r[11],
            }
            for r in rows
        ]
        return {"phone": peer, "contact": contact, "items": items, "total": total,
                "limit": limit, "offset": offset}
    except Exception as exc:  # noqa: BLE001
        print(f"[whatsapp] admin_messages failed: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return {"phone": peer, "contact": None, "items": [], "total": 0, "limit": limit, "offset": offset}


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
    for ev in result.statuses:
        store_status(ev)
        if ev.status == "failed":
            print(
                f"[whatsapp] delivery FAILED for {ev.wa_message_id}: "
                f"code={ev.error_code} {ev.error_title} — {ev.error_message}",
                file=sys.stderr, flush=True,
            )
    for msg in result.messages:
        inserted = store_inbound(msg)
        if inserted:
            stored += 1
        if not inserted:
            continue  # Meta retry of a message we already handled
        if not msg.body and not msg.media:
            continue  # nothing we can act on (e.g. a location/contact card)
        if _MESSAGE_HANDLER is not None:
            # The brain owns the reply (account resolution, run-as-user,
            # progress updates). It must not raise into the webhook.
            try:
                _MESSAGE_HANDLER(msg)
            except Exception as exc:  # noqa: BLE001
                print(f"[whatsapp] message handler failed: {type(exc).__name__}: {exc}",
                      file=sys.stderr, flush=True)
            queued += 1
            continue
        # Legacy fallback: env-allowlist auto-reply (no brain handler set).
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


# ---------------------------------------------------------------------------
# One-off operator CLI:  python -m orchestrator.whatsapp_cloud <command>
# ---------------------------------------------------------------------------

def _cli(argv: list[str]) -> int:
    cmd = argv[0] if argv else "help"
    try:
        if cmd == "config":
            print(json.dumps({
                "configured": is_configured(),
                "phone_number_id": _phone_number_id() or None,
                "waba_id": waba_id() or None,
                "has_token": bool(_token()),
                "has_verify_token": bool(_verify_token()),
                "reply_allowlist": sorted(_reply_allowlist()),
            }, indent=2))
        elif cmd == "check-number":
            # Confirm WHATSAPP_PHONE_NUMBER_ID really belongs to WHATSAPP_WABA_ID.
            data = phone_numbers()
            nums = data.get("data") if isinstance(data, dict) else None
            print(json.dumps(data, indent=2))
            if isinstance(nums, list):
                ids = {str(n.get("id")) for n in nums if isinstance(n, dict)}
                want = _phone_number_id()
                print(f"\nWHATSAPP_PHONE_NUMBER_ID={want} "
                      f"{'IS' if want in ids else 'is NOT'} on WABA {waba_id()}")
        elif cmd == "subscriptions":
            print(json.dumps(subscribed_apps(), indent=2))
        elif cmd == "subscribe":
            print(json.dumps(subscribe_webhook(), indent=2))
            print("\nSubscribed this app to the WABA's webhooks. Delivery statuses "
                  "will now arrive at POST /webhook/whatsapp (needs the `messages` "
                  "field enabled in the App Dashboard webhook config too).")
        elif cmd == "statuses":
            for row in recent_statuses(int(argv[1]) if len(argv) > 1 else 20):
                print(json.dumps(row))
        elif cmd == "send-template":
            if len(argv) < 2:
                print("usage: send-template <to_e164> [template_name] [lang]", file=sys.stderr)
                return 2
            to = argv[1]
            name = argv[2] if len(argv) > 2 else "hello_world"
            lang = argv[3] if len(argv) > 3 else "en_US"
            resp = send_template(to, name, lang)
            print(json.dumps(resp, indent=2))
            out_id = None
            msgs = resp.get("messages") if isinstance(resp, dict) else None
            if isinstance(msgs, list) and msgs and isinstance(msgs[0], dict):
                out_id = msgs[0].get("id")
            store_outbound(to_number=to, body=f"[template {name}/{lang}]",
                           wa_message_id=str(out_id) if out_id else None, raw=resp)
            print("\nSent. Watch delivery with:  python -m orchestrator.whatsapp_cloud statuses")
        else:
            print(
                "usage: python -m orchestrator.whatsapp_cloud <command>\n"
                "  config          show what's configured (no secrets)\n"
                "  check-number    confirm the phone-number id is on the WABA id\n"
                "  subscriptions   list apps subscribed to the WABA's webhooks\n"
                "  subscribe       subscribe this app to the WABA's webhooks\n"
                "  send-template <to> [name] [lang]   send a template (default hello_world/en_US)\n"
                "  statuses [N]    show the last N delivery-status callbacks",
                file=sys.stderr,
            )
            return 0 if cmd in ("help", "-h", "--help") else 2
    except WhatsAppAPIError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli(sys.argv[1:]))
