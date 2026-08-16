"""Tests for the PWA client's server-side surface: static asset serving
(client/), conversation browsing (orchestrator/pwa.py, reusing
conversations.py), push-to-talk transcription, and conversation_id
passthrough on /ask + /ask/stream.

Mirrors test_activity_stream.py's fixture shape (reload the server module per
test so per-IP rate-limit/lockout state never leaks between tests).
"""

from __future__ import annotations

import importlib
import json

import pytest
from fastapi.testclient import TestClient

from orchestrator import conversations, pwa

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    yield TestClient(srv.app), srv


def _ip(n: int) -> dict:
    return {"X-Forwarded-For": f"10.0.2.{n}"}


def _parse_sse(text: str) -> list[dict]:
    events = []
    for block in text.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].lstrip()))
    return events


# ---------------------------------------------------------------------
# Static PWA shell
# ---------------------------------------------------------------------


def test_index_serves_pwa_shell(client):
    c, _ = client
    r = c.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "aanya" in r.text.lower()
    assert "manifest.webmanifest" in r.text
    # Inline thoughts + expandable task drawer markup must be present.
    assert 'class="thoughts"' in r.text
    assert 'id="tasks-list"' in r.text
    # Composer controls are wrapped so desktop can center them to max-width.
    assert 'class="composer-inner"' in r.text


def test_styles_use_desktop_grid_layout(client):
    """Desktop must use CSS Grid (not the old flex-wrap row) so #chat scrolls
    and #composer stays pinned; breakpoint stays in sync with app.js."""
    c, _ = client
    css = c.get("/styles.css").text
    assert "@media (min-width: 768px)" in css
    assert "grid-template-areas" in css
    assert "sidebar chat" in css
    assert "sidebar composer" in css
    assert "min-height: 0" in css
    assert "composer-inner" in css
    assert "max-width: 800px" in css
    # Old broken #app layout must not return (task-chips still use flex-wrap).
    assert "#app { flex-direction: row; flex-wrap: wrap" not in css
    assert "flex-direction: row; flex-wrap: wrap" not in css
    js = c.get("/app.js").text
    assert "min-width: 768px" in js
    assert "min-width: 720px" not in js


def test_service_worker_cache_is_versioned(client):
    c, _ = client
    r = c.get("/sw.js")
    assert r.status_code == 200
    assert "aanya-shell-v6" in r.text
    assert "/ask" in r.text  # API paths still excluded from cache


def test_manifest_and_service_worker_and_icons_are_reachable(client):
    c, _ = client
    r = c.get("/manifest.webmanifest")
    assert r.status_code == 200
    body = r.json()
    assert body["name"] == "aanya"
    assert body["icons"]

    r = c.get("/sw.js")
    assert r.status_code == 200

    r = c.get("/icons/icon-192.png")
    assert r.status_code == 200
    assert r.content[:8] == b"\x89PNG\r\n\x1a\n"


def test_static_assets_need_no_auth(client):
    """The shell contains no secrets (the token lives only in localStorage,
    entered client-side) — installability requires the manifest/icons be
    reachable without a bearer token."""
    c, _ = client
    for path in ("/", "/app.js", "/styles.css", "/manifest.webmanifest"):
        assert c.get(path).status_code == 200


def test_api_routes_are_not_shadowed_by_the_static_mount(client):
    """The static mount at '/' must never intercept a real API path."""
    c, _ = client
    assert c.get("/health").status_code == 200
    assert c.get("/conversations").status_code == 401  # real route, just unauthenticated


# ---------------------------------------------------------------------
# Conversations
# ---------------------------------------------------------------------


def test_list_conversations_requires_auth(client):
    c, _ = client
    assert c.get("/conversations", headers=_ip(1)).status_code == 401


def test_list_conversations_filters_out_voice_day_groups(client, monkeypatch):
    c, _srv = client
    rows = [
        {"id": "abc", "kind": "conversation", "title": "real thread", "message_count": 2, "updated_at": None},
        {"id": "day:2026-08-01", "kind": "day", "title": "Voice · Sat Aug 1", "message_count": 5, "updated_at": None},
    ]
    monkeypatch.setattr(conversations, "list_conversations", lambda: rows)
    r = c.get("/conversations", headers={**GOOD, **_ip(2)})
    assert r.status_code == 200
    got = r.json()["conversations"]
    assert len(got) == 1
    assert got[0]["id"] == "abc"


def test_create_conversation_success(client, monkeypatch):
    c, _srv = client
    monkeypatch.setattr(conversations, "create_conversation", lambda title, source: "new-id-1")
    r = c.post("/conversations", json={"title": "hello there"}, headers={**GOOD, **_ip(3)})
    assert r.status_code == 200
    assert r.json() == {"id": "new-id-1", "title": "hello there"}


def test_create_conversation_uses_placeholder_when_title_blank(client, monkeypatch):
    c, _srv = client
    seen = {}

    def fake_create(title, source):
        seen["title"] = title
        seen["source"] = source
        return "new-id-2"

    monkeypatch.setattr(conversations, "create_conversation", fake_create)
    r = c.post("/conversations", json={}, headers={**GOOD, **_ip(4)})
    assert r.status_code == 200
    assert seen["title"] == conversations._PLACEHOLDER_TITLE
    assert seen["source"] == "pwa"


def test_create_conversation_reports_db_outage(client, monkeypatch):
    c, _srv = client
    monkeypatch.setattr(conversations, "create_conversation", lambda title, source: None)
    r = c.post("/conversations", json={"title": "x"}, headers={**GOOD, **_ip(5)})
    assert r.status_code == 503


def test_get_conversation_messages(client, monkeypatch):
    c, _srv = client
    exchanges = [{"query": "hi", "response": "hello!", "created_at": None, "source": "pwa", "actions": None}]
    monkeypatch.setattr(conversations, "conversation_exchanges", lambda cid: exchanges)
    r = c.get("/conversations/abc/messages", headers={**GOOD, **_ip(6)})
    assert r.status_code == 200
    assert r.json()["messages"] == exchanges


# ---------------------------------------------------------------------
# Push-to-talk transcription
# ---------------------------------------------------------------------


class _FakeTranscript:
    def __init__(self, text: str, no_speech_probs: list[float] | None = None):
        self.text = text
        self.segments = (
            [{"no_speech_prob": p} for p in no_speech_probs] if no_speech_probs is not None else []
        )


class _FakeTranscriptions:
    def __init__(self, result):
        self._result = result
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class _FakeAudio:
    def __init__(self, transcriptions):
        self.transcriptions = transcriptions


class _FakeOpenAI:
    def __init__(self, result):
        self._result = result

    def __call__(self, api_key=None):
        self._transcriptions = _FakeTranscriptions(self._result)
        self.audio = _FakeAudio(self._transcriptions)
        return self


def test_transcribe_requires_auth(client):
    c, _ = client
    r = c.post("/transcribe", files={"file": ("a.webm", b"x" * 1000, "audio/webm")}, headers=_ip(7))
    assert r.status_code == 401


def test_transcribe_rejects_empty_upload(client):
    c, _ = client
    r = c.post("/transcribe", files={"file": ("a.webm", b"", "audio/webm")}, headers={**GOOD, **_ip(8)})
    assert r.status_code == 400


def test_transcribe_rejects_oversized_upload(client, monkeypatch):
    c, _srv = client
    monkeypatch.setattr(pwa, "_MAX_AUDIO_BYTES", 10)
    r = c.post(
        "/transcribe",
        files={"file": ("a.webm", b"x" * 1000, "audio/webm")},
        headers={**GOOD, **_ip(9)},
    )
    assert r.status_code == 400


def test_transcribe_requires_openai_key(client, monkeypatch):
    c, _ = client
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    r = c.post(
        "/transcribe",
        files={"file": ("a.webm", b"x" * 1000, "audio/webm")},
        headers={**GOOD, **_ip(10)},
    )
    assert r.status_code == 503


def test_transcribe_returns_real_speech(client, monkeypatch):
    c, _ = client
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake")
    fake = _FakeOpenAI(_FakeTranscript("what's the weather today", [0.01]))
    monkeypatch.setattr("openai.OpenAI", fake)
    r = c.post(
        "/transcribe",
        files={"file": ("a.webm", b"x" * 1000, "audio/webm")},
        headers={**GOOD, **_ip(11)},
    )
    assert r.status_code == 200
    assert r.json() == {"text": "what's the weather today"}
    # Whisper is called with the uploaded bytes as a file tuple, not decoded.
    assert fake._transcriptions.calls[0]["model"] == "whisper-1"


def test_transcribe_drops_non_speech_hallucination(client, monkeypatch):
    c, _ = client
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake")
    fake = _FakeOpenAI(_FakeTranscript("Thank you for watching.", [0.93]))
    monkeypatch.setattr("openai.OpenAI", fake)
    r = c.post(
        "/transcribe",
        files={"file": ("a.webm", b"x" * 1000, "audio/webm")},
        headers={**GOOD, **_ip(12)},
    )
    assert r.status_code == 200
    assert r.json() == {"text": ""}


def test_transcribe_surfaces_api_failure_as_502(client, monkeypatch):
    c, _ = client
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake")
    fake = _FakeOpenAI(RuntimeError("connection reset"))
    monkeypatch.setattr("openai.OpenAI", fake)
    r = c.post(
        "/transcribe",
        files={"file": ("a.webm", b"x" * 1000, "audio/webm")},
        headers={**GOOD, **_ip(13)},
    )
    assert r.status_code == 502


# ---------------------------------------------------------------------
# conversation_id passthrough on /ask + /ask/stream
# ---------------------------------------------------------------------


def test_ask_passes_conversation_id_through(client, monkeypatch):
    c, srv = client
    seen = {}

    def fake_run(text, **kw):
        seen.update(kw)
        return "ok"

    monkeypatch.setattr(srv, "core_run", fake_run)
    r = c.post(
        "/ask",
        json={"text": "hi", "conversation_id": "abc-123"},
        headers={**GOOD, **_ip(14)},
    )
    assert r.status_code == 200
    assert seen.get("conversation_id") == "abc-123"


def test_ask_conversation_id_defaults_to_none(client, monkeypatch):
    """Existing thin clients (aanya-voice, aanya-chat) never send this field —
    behaviour for them must be byte-identical to before this feature."""
    c, srv = client
    seen = {}
    monkeypatch.setattr(srv, "core_run", lambda text, **kw: (seen.update(kw), "ok")[1])
    r = c.post("/ask", json={"text": "hi"}, headers={**GOOD, **_ip(15)})
    assert r.status_code == 200
    assert seen.get("conversation_id") is None


def test_ask_stream_passes_conversation_id_through(client, monkeypatch):
    c, srv = client
    seen = {}

    def fake_run(text, **kw):
        seen.update(kw)
        return "ok"

    monkeypatch.setattr(srv, "core_run", fake_run)
    with c.stream(
        "POST",
        "/ask/stream",
        json={"text": "hi", "conversation_id": "conv-9"},
        headers={**GOOD, **_ip(16)},
    ) as resp:
        body = "".join(resp.iter_text())

    events = _parse_sse(body)
    assert any(e.get("type") == "answer" and e.get("answer") == "ok" for e in events)
    assert seen.get("conversation_id") == "conv-9"
