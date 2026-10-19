"""Unit tests for WhatsApp Cloud API inbound/outbound (no network)."""

from __future__ import annotations

import json

import pytest

from orchestrator import whatsapp_cloud as wa


# ---------------------------------------------------------------------------
# Fixtures — realistic Meta payload shapes (placeholders only, no secrets)
# ---------------------------------------------------------------------------

def _text_message_payload(
    *,
    wa_id: str = "wamid.TEST_INBOUND_001",
    from_number: str = "15551234567",
    body: str = "hello aanya",
) -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "WABA_PLACEHOLDER",
            "changes": [{
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {
                        "display_phone_number": "15557654321",
                        "phone_number_id": "PHONE_NUMBER_ID_PLACEHOLDER",
                    },
                    "contacts": [{"profile": {"name": "Test"}, "wa_id": from_number}],
                    "messages": [{
                        "from": from_number,
                        "id": wa_id,
                        "timestamp": "1710000000",
                        "type": "text",
                        "text": {"body": body},
                    }],
                },
                "field": "messages",
            }],
        }],
    }


def _statuses_only_payload() -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "WABA_PLACEHOLDER",
            "changes": [{
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {
                        "display_phone_number": "15557654321",
                        "phone_number_id": "PHONE_NUMBER_ID_PLACEHOLDER",
                    },
                    "statuses": [{
                        "id": "wamid.STATUS_001",
                        "status": "delivered",
                        "timestamp": "1710000001",
                        "recipient_id": "15551234567",
                    }],
                },
                "field": "messages",
            }],
        }],
    }


def _empty_messaging_product_payload() -> dict:
    """Edge case: value present but messaging_product missing / empty."""
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "WABA_PLACEHOLDER",
            "changes": [{
                "value": {
                    "messaging_product": "",
                    "metadata": {},
                    "messages": [{
                        "from": "15550001111",
                        "id": "wamid.EDGE_001",
                        "timestamp": "1710000002",
                        "type": "text",
                        "text": {"body": "edge"},
                    }],
                },
                "field": "messages",
            }],
        }],
    }


@pytest.fixture(autouse=True)
def _clear_wa_env(monkeypatch):
    for key in (
        "WHATSAPP_PHONE_NUMBER_ID",
        "WHATSAPP_WABA_ID",
        "WHATSAPP_APP_ID",
        "WHATSAPP_TOKEN",
        "WHATSAPP_VERIFY_TOKEN",
        "WHATSAPP_APP_SECRET",
        "WHATSAPP_REPLY_TO",
        "DATABASE_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    # Reset schema flag so a prior test's connect attempt cannot bleed.
    monkeypatch.setattr(wa, "_schema_ready", False)


def _configure(monkeypatch, **extra):
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "PHONE_ID_PLACEHOLDER")
    monkeypatch.setenv("WHATSAPP_TOKEN", "TOKEN_PLACEHOLDER_NOT_REAL")
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "verify-token-placeholder")
    for k, v in extra.items():
        monkeypatch.setenv(k, v)


# ---------------------------------------------------------------------------
# Config + challenge
# ---------------------------------------------------------------------------

def test_is_configured_false_when_missing(monkeypatch):
    assert wa.is_configured() is False
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "x")
    assert wa.is_configured() is False


def test_is_configured_true_when_essentials_set(monkeypatch):
    _configure(monkeypatch)
    assert wa.is_configured() is True


def test_verify_challenge_accept(monkeypatch):
    _configure(monkeypatch)
    assert wa.verify_challenge("subscribe", "verify-token-placeholder", "12345") == "12345"


def test_verify_challenge_reject_wrong_token(monkeypatch):
    _configure(monkeypatch)
    assert wa.verify_challenge("subscribe", "wrong", "12345") is None


def test_verify_challenge_reject_wrong_mode(monkeypatch):
    _configure(monkeypatch)
    assert wa.verify_challenge("unsubscribe", "verify-token-placeholder", "12345") is None


def test_verify_challenge_reject_empty_challenge(monkeypatch):
    _configure(monkeypatch)
    assert wa.verify_challenge("subscribe", "verify-token-placeholder", "") is None


# ---------------------------------------------------------------------------
# Inbound parsing
# ---------------------------------------------------------------------------

def test_parse_inbound_text_message():
    result = wa.parse_inbound(_text_message_payload())
    assert result.status_count == 0
    assert len(result.messages) == 1
    msg = result.messages[0]
    assert msg.wa_message_id == "wamid.TEST_INBOUND_001"
    assert msg.from_number == "15551234567"
    assert msg.msg_type == "text"
    assert msg.body == "hello aanya"
    assert msg.to_number == "15557654321"


def test_parse_inbound_statuses_only():
    result = wa.parse_inbound(_statuses_only_payload())
    assert result.messages == []
    assert result.status_count == 1


def test_parse_inbound_empty_messaging_product():
    result = wa.parse_inbound(_empty_messaging_product_payload())
    assert len(result.messages) == 1
    assert result.messages[0].body == "edge"


def test_parse_inbound_button_title():
    payload = _text_message_payload()
    payload["entry"][0]["changes"][0]["value"]["messages"] = [{
        "from": "15551234567",
        "id": "wamid.BUTTON_001",
        "timestamp": "1710000003",
        "type": "button",
        "button": {"text": "Yes", "payload": "YES"},
    }]
    result = wa.parse_inbound(payload)
    assert result.messages[0].body == "Yes"


def test_parse_inbound_malformed_never_raises():
    assert wa.parse_inbound(None).messages == []
    assert wa.parse_inbound({}).messages == []
    assert wa.parse_inbound({"entry": "nope"}).messages == []
    assert wa.parse_inbound({"entry": [{"changes": [{"value": None}]}]}).messages == []


# ---------------------------------------------------------------------------
# Idempotent insert
# ---------------------------------------------------------------------------

def test_store_inbound_idempotent(monkeypatch):
    """Second insert with the same wa_message_id must return False (conflict)."""
    _configure(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused/for/mock")

    calls = {"n": 0}

    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            calls["n"] += 1
            self._sql = sql

        def fetchone(self):
            # First INSERT … RETURNING id yields a row; second conflict yields None.
            if "RETURNING" in (self._sql or "") and calls["n"] <= 2:
                # advisory lock + insert = 2 executes on first call path;
                # simplify: return a row only once overall for RETURNING.
                if not getattr(self, "_returned", False):
                    self._returned = True
                    return (1,)
            return None

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def cursor(self):
            return _Cur()

        def commit(self):
            pass

    # Share one cursor state across both store_inbound calls so RETURNING
    # yields a row once then None.
    shared = {"returned": False}

    class _Cur2(_Cur):
        def fetchone(self):
            if "RETURNING" in (self._sql or ""):
                if not shared["returned"]:
                    shared["returned"] = True
                    return (1,)
                return None
            return None

    class _Conn2(_Conn):
        def cursor(self):
            return _Cur2()

    monkeypatch.setattr(wa, "_connect", lambda: _Conn2())
    monkeypatch.setattr(wa, "_db_available", lambda: True)

    msg = wa.InboundMessage(
        wa_message_id="wamid.IDEM_001",
        from_number="15551234567",
        timestamp="1",
        msg_type="text",
        body="hi",
        raw={"id": "wamid.IDEM_001"},
    )
    assert wa.store_inbound(msg) is True
    assert wa.store_inbound(msg) is False


# ---------------------------------------------------------------------------
# Allowlist + no-reply for strangers
# ---------------------------------------------------------------------------

def test_non_allowlisted_sender_produces_no_reply(monkeypatch):
    _configure(monkeypatch, WHATSAPP_REPLY_TO="+19999999999")
    sent: list[tuple] = []
    runs: list[str] = []

    monkeypatch.setattr(wa, "store_inbound", lambda msg: True)
    monkeypatch.setattr(wa, "send_text", lambda to, body: sent.append((to, body)) or {"messages": [{"id": "wamid.OUT"}]})
    monkeypatch.setattr(wa, "_spawn_reply", lambda msg: runs.append(msg.from_number))

    summary = wa.handle_webhook(_text_message_payload(from_number="15551234567"))
    assert summary["replies_queued"] == 0
    assert runs == []
    assert sent == []


def test_allowlisted_sender_queues_reply(monkeypatch):
    _configure(monkeypatch, WHATSAPP_REPLY_TO="+1 555 123 4567")
    queued: list[str] = []
    monkeypatch.setattr(wa, "store_inbound", lambda msg: True)
    monkeypatch.setattr(wa, "_spawn_reply", lambda msg: queued.append(msg.from_number))

    summary = wa.handle_webhook(_text_message_payload(from_number="15551234567"))
    assert summary["replies_queued"] == 1
    assert queued == ["15551234567"]


def test_duplicate_inbound_does_not_requeue_reply(monkeypatch):
    _configure(monkeypatch, WHATSAPP_REPLY_TO="15551234567")
    queued: list[str] = []
    monkeypatch.setattr(wa, "store_inbound", lambda msg: False)  # conflict
    monkeypatch.setattr(wa, "_spawn_reply", lambda msg: queued.append(msg.from_number))

    summary = wa.handle_webhook(_text_message_payload())
    assert summary["replies_queued"] == 0
    assert queued == []


def test_auto_reply_calls_core_run_and_send(monkeypatch):
    _configure(monkeypatch, WHATSAPP_REPLY_TO="15551234567")
    sent: list[tuple] = []
    monkeypatch.setattr(
        "orchestrator.core.run",
        lambda query, **kw: f"echo:{query}",
    )
    monkeypatch.setattr(
        wa, "send_text",
        lambda to, body: sent.append((to, body)) or {"messages": [{"id": "wamid.OUT_1"}]},
    )
    stored: list[dict] = []
    monkeypatch.setattr(wa, "store_outbound", lambda **kw: stored.append(kw))

    msg = wa.InboundMessage(
        wa_message_id="wamid.IN_1",
        from_number="15551234567",
        timestamp="1",
        msg_type="text",
        body="ping",
        raw={},
    )
    wa._auto_reply(msg)
    assert sent == [("15551234567", "echo:ping")]
    assert stored and stored[0].get("wa_message_id") == "wamid.OUT_1"


# ---------------------------------------------------------------------------
# send_text HTTP (mocked)
# ---------------------------------------------------------------------------

def test_send_text_posts_graph_and_surfaces_meta_error(monkeypatch):
    _configure(monkeypatch)
    captured: dict = {}

    import urllib.error
    import urllib.request

    class _BytesFP:
        def __init__(self, data: bytes):
            self._data = data

        def read(self):
            return self._data

        def close(self):
            return None

    def fake_urlopen(req, timeout=30):
        captured["url"] = req.full_url
        captured["body"] = req.data
        raise urllib.error.HTTPError(
            req.full_url, 400, "Bad Request", hdrs=None, fp=_BytesFP(
                json.dumps({"error": {"message": "Invalid parameter", "code": 100}}).encode()
            ),
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(wa.WhatsAppAPIError) as ei:
        wa.send_text("+15551234567", "hi")
    assert "Invalid parameter" in str(ei.value)
    assert ei.value.code == 100
    assert "PHONE_ID_PLACEHOLDER" in captured["url"]
    # Error string / request body must never leak the token.
    assert "TOKEN_PLACEHOLDER_NOT_REAL" not in str(ei.value)
    assert b"TOKEN_PLACEHOLDER_NOT_REAL" not in (captured.get("body") or b"")


# ---------------------------------------------------------------------------
# Delivery-status capture (the "I can't tell if it delivered" fix)
# ---------------------------------------------------------------------------

def _failed_status_payload() -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "WABA_PLACEHOLDER",
            "changes": [{
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"phone_number_id": "PHONE_ID_PLACEHOLDER"},
                    "statuses": [{
                        "id": "wamid.OUT_001",
                        "status": "failed",
                        "timestamp": "1710000002",
                        "recipient_id": "919714881000",
                        "errors": [{
                            "code": 131047,
                            "title": "Re-engagement message",
                            "error_data": {"details": "Message failed to send because more than 24 hours have passed."},
                        }],
                    }],
                },
                "field": "messages",
            }],
        }],
    }


def test_parse_inbound_captures_status_detail():
    result = wa.parse_inbound(_failed_status_payload())
    assert result.status_count == 1
    assert len(result.statuses) == 1
    ev = result.statuses[0]
    assert ev.wa_message_id == "wamid.OUT_001"
    assert ev.status == "failed"
    assert ev.recipient == "919714881000"
    assert ev.error_code == 131047
    assert "24 hours" in ev.error_message


def test_parse_inbound_delivered_status_has_no_error():
    result = wa.parse_inbound(_statuses_only_payload())
    assert len(result.statuses) == 1
    ev = result.statuses[0]
    assert ev.status == "delivered"
    assert ev.error_code is None


def test_handle_webhook_persists_statuses(monkeypatch):
    stored: list = []
    monkeypatch.setattr(wa, "store_status", lambda ev: stored.append(ev))
    # No inbound messages in a statuses-only payload, so store_inbound is untouched.
    summary = wa.handle_webhook(_failed_status_payload())
    assert summary["statuses"] == 1
    assert len(stored) == 1 and stored[0].error_code == 131047


# ---------------------------------------------------------------------------
# Webhook subscription (so Meta actually sends callbacks at all)
# ---------------------------------------------------------------------------

def test_subscribe_webhook_posts_subscribed_apps(monkeypatch):
    _configure(monkeypatch, WHATSAPP_WABA_ID="1626326485646853")
    captured: dict = {}

    import urllib.request

    class _Resp:
        status = 200

        def read(self):
            return json.dumps({"success": True}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=30):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    out = wa.subscribe_webhook()
    assert out == {"success": True}
    assert captured["method"] == "POST"
    assert "1626326485646853/subscribed_apps" in captured["url"]
    # The token must never appear in the URL.
    assert "TOKEN_PLACEHOLDER_NOT_REAL" not in captured["url"]


def test_subscribe_webhook_requires_waba(monkeypatch):
    _configure(monkeypatch)  # no WHATSAPP_WABA_ID
    with pytest.raises(wa.WhatsAppAPIError) as ei:
        wa.subscribe_webhook()
    assert "WABA" in str(ei.value)


def test_subscribe_webhook_accepts_explicit_waba(monkeypatch):
    _configure(monkeypatch)
    import urllib.request

    class _Resp:
        status = 200

        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    seen: dict = {}

    def fake_urlopen(req, timeout=30):
        seen["url"] = req.full_url
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    wa.subscribe_webhook("999888777")
    assert "999888777/subscribed_apps" in seen["url"]
