"""Tests for the conversation API the desktop app and WhatsApp use:
conversation browsing (orchestrator/chat_api.py, reusing conversations.py),
push-to-talk transcription, and conversation_id passthrough on /ask +
/ask/stream. (The web app front-end itself was removed.)

Mirrors test_activity_stream.py's fixture shape (reload the server module per
test so per-IP rate-limit/lockout state never leaks between tests).
"""

from __future__ import annotations

import importlib
import json

import pytest
from fastapi.testclient import TestClient

from orchestrator import chat_api, conversations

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


@pytest.fixture
def api_client(monkeypatch):
    """Alias of ``client``, kept for the tests that use this name."""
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


def test_api_responses_have_no_store(client):
    c, _ = client
    r = c.get("/health")
    assert r.status_code == 200
    cc = r.headers.get("cache-control", "")
    assert "no-store" in cc and "no-cache" in cc
    assert r.headers.get("pragma") == "no-cache"
    assert r.headers.get("expires") == "0"


def test_health_reports_started_at_and_commit(client):
    """The app's Settings dialog surfaces these as a live "was my fix
    actually deployed" signal — must always include a parseable
    started_at even when git metadata (commit) isn't available (e.g. a
    non-git checkout, or the git binary missing)."""
    c, _ = client
    body = c.get("/health").json()
    assert "started_at" in body
    from datetime import datetime

    datetime.fromisoformat(body["started_at"])  # raises if not a real ISO timestamp
    assert "commit" in body  # may be None off a non-git checkout, but the key exists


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
    monkeypatch.setattr(conversations, "list_conversations", lambda limit=None, offset=0: rows)
    monkeypatch.setattr(conversations, "count_conversations", lambda: 1)
    r = c.get("/conversations", headers={**GOOD, **_ip(2)})
    assert r.status_code == 200
    got = r.json()["conversations"]
    assert len(got) == 1
    assert got[0]["id"] == "abc"


def test_list_conversations_paginates_with_limit_offset(client, monkeypatch):
    c, _srv = client
    calls = {}
    all_rows = [
        {"id": f"c{i}", "kind": "conversation", "title": f"t{i}", "message_count": 1, "updated_at": None}
        for i in range(35)
    ]

    def fake_list(limit=None, offset=0):
        calls["limit"] = limit
        calls["offset"] = offset
        return all_rows[offset : offset + limit] if limit is not None else all_rows

    monkeypatch.setattr(conversations, "list_conversations", fake_list)
    monkeypatch.setattr(conversations, "count_conversations", lambda: 35)

    # First page: default limit of 30, offset 0, has_more true.
    r = c.get("/conversations", headers={**GOOD, **_ip(7)})
    assert r.status_code == 200
    body = r.json()
    assert calls["limit"] == 30 and calls["offset"] == 0
    assert len(body["conversations"]) == 30
    assert body["total"] == 35
    assert body["has_more"] is True
    assert body["conversations"][0]["id"] == "c0"

    # Second page: explicit offset past the end, has_more false.
    r = c.get("/conversations?limit=30&offset=30", headers={**GOOD, **_ip(8)})
    assert r.status_code == 200
    body = r.json()
    assert calls["limit"] == 30 and calls["offset"] == 30
    assert len(body["conversations"]) == 5
    assert body["has_more"] is False


def test_list_conversations_clamps_pagination_params(client, monkeypatch):
    c, _srv = client
    calls = {}
    monkeypatch.setattr(conversations, "list_conversations",
                        lambda limit=None, offset=0: calls.update(limit=limit, offset=offset) or [])
    monkeypatch.setattr(conversations, "count_conversations", lambda: 0)
    r = c.get("/conversations?limit=99999&offset=-5", headers={**GOOD, **_ip(9)})
    assert r.status_code == 200
    assert calls["limit"] == 100   # clamped to max
    assert calls["offset"] == 0    # clamped to 0
    r = c.get("/conversations?limit=0", headers={**GOOD, **_ip(10)})
    assert r.status_code == 200
    assert calls["limit"] == 1     # clamped to min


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
    assert seen["source"] == "app"


def test_create_conversation_reports_db_outage(client, monkeypatch):
    c, _srv = client
    monkeypatch.setattr(conversations, "create_conversation", lambda title, source: None)
    r = c.post("/conversations", json={"title": "x"}, headers={**GOOD, **_ip(5)})
    assert r.status_code == 503


def test_rename_conversation_success(api_client, monkeypatch):
    c, _srv = api_client
    monkeypatch.setattr(
        conversations,
        "get_conversation",
        lambda cid: {"id": cid, "title": "old", "title_source": "seed"},
    )
    seen = {}

    def fake_set(cid, title, source="user"):
        seen["cid"] = cid
        seen["title"] = title
        seen["source"] = source
        return True

    monkeypatch.setattr(conversations, "set_conversation_title", fake_set)
    r = c.patch(
        "/conversations/abc",
        json={"title": "  Renamed Thread  "},
        headers={**GOOD, **_ip(11)},
    )
    assert r.status_code == 200
    assert r.json() == {
        "id": "abc",
        "title": "Renamed Thread",
        "title_source": "user",
    }
    assert seen == {"cid": "abc", "title": "Renamed Thread", "source": "user"}


def test_rename_conversation_rejects_blank_title(api_client, monkeypatch):
    c, _srv = api_client
    monkeypatch.setattr(
        conversations,
        "get_conversation",
        lambda cid: {"id": cid, "title": "old"},
    )
    r = c.patch(
        "/conversations/abc",
        json={"title": "   "},
        headers={**GOOD, **_ip(12)},
    )
    assert r.status_code == 400


def test_rename_conversation_not_found(api_client, monkeypatch):
    c, _srv = api_client
    monkeypatch.setattr(conversations, "get_conversation", lambda cid: None)
    r = c.patch(
        "/conversations/missing",
        json={"title": "Nope"},
        headers={**GOOD, **_ip(13)},
    )
    assert r.status_code == 404


def test_rename_conversation_reports_db_outage(api_client, monkeypatch):
    c, _srv = api_client
    monkeypatch.setattr(
        conversations,
        "get_conversation",
        lambda cid: {"id": cid, "title": "old"},
    )
    monkeypatch.setattr(
        conversations, "set_conversation_title", lambda *a, **k: False
    )
    r = c.patch(
        "/conversations/abc",
        json={"title": "Nope"},
        headers={**GOOD, **_ip(14)},
    )
    assert r.status_code == 503


def test_rename_conversation_requires_auth(api_client):
    c, _srv = api_client
    r = c.patch("/conversations/abc", json={"title": "x"}, headers=_ip(15))
    assert r.status_code == 401


def test_delete_conversation_success(api_client, monkeypatch):
    c, _srv = api_client
    monkeypatch.setattr(
        conversations, "delete_conversation", lambda cid: (True, 3)
    )
    r = c.delete("/conversations/abc", headers={**GOOD, **_ip(16)})
    assert r.status_code == 200
    assert r.json() == {
        "deleted": True,
        "id": "abc",
        "detached_exchanges": 3,
    }


def test_delete_conversation_not_found(api_client, monkeypatch):
    c, _srv = api_client
    monkeypatch.setattr(
        conversations, "delete_conversation", lambda cid: (False, 0)
    )
    r = c.delete("/conversations/missing", headers={**GOOD, **_ip(17)})
    assert r.status_code == 404


def test_delete_conversation_reports_db_outage(api_client, monkeypatch):
    c, _srv = api_client
    monkeypatch.setattr(conversations, "delete_conversation", lambda cid: None)
    r = c.delete("/conversations/abc", headers={**GOOD, **_ip(18)})
    assert r.status_code == 503


def test_delete_conversation_requires_auth(api_client):
    c, _srv = api_client
    r = c.delete("/conversations/abc", headers=_ip(19))
    assert r.status_code == 401


def test_get_conversation_messages(client, monkeypatch):
    c, _srv = client
    exchanges = [{"query": "hi", "response": "hello!", "created_at": None, "source": "app", "actions": None}]
    monkeypatch.setattr(conversations, "conversation_exchanges", lambda cid: exchanges)
    monkeypatch.setattr(conversations, "get_conversation", lambda cid: {"id": cid})
    r = c.get("/conversations/abc/messages", headers={**GOOD, **_ip(6)})
    assert r.status_code == 200
    body = r.json()
    msgs = body["messages"]
    assert len(msgs) == 1
    assert msgs[0]["query"] == "hi"
    assert msgs[0]["response"] == "hello!"
    assert msgs[0]["activity"] == []
    assert msgs[0]["tasks"] == []
    assert body["processing"] is False


def test_get_conversation_messages_processing_flag(client, monkeypatch):
    """Re-attaching clients need processing=true while a run is in-flight."""
    from orchestrator import inflight

    c, _srv = client
    monkeypatch.setattr(conversations, "conversation_exchanges", lambda cid: [])
    monkeypatch.setattr(conversations, "get_conversation", lambda cid: {"id": cid})
    inflight.reset_for_tests()
    try:
        r = c.get("/conversations/conv-x/messages", headers={**GOOD, **_ip(61)})
        assert r.status_code == 200
        assert r.json()["processing"] is False

        inflight.begin("conv-x")
        r = c.get("/conversations/conv-x/messages", headers={**GOOD, **_ip(62)})
        assert r.status_code == 200
        assert r.json()["processing"] is True
        assert r.json()["messages"] == []

        inflight.end("conv-x")
        r = c.get("/conversations/conv-x/messages", headers={**GOOD, **_ip(63)})
        assert r.json()["processing"] is False
    finally:
        inflight.reset_for_tests()


def test_ask_stream_marks_conversation_processing(client, monkeypatch):
    """While /ask/stream's worker is running, the in-flight registry is set.

    TestClient's ``stream()`` context can block until the body finishes, so
    the request runs on a background thread and we assert mid-flight from
    the main thread.
    """
    import threading
    import time

    from orchestrator import inflight

    c, srv = client
    inflight.reset_for_tests()
    started = threading.Event()
    release = threading.Event()
    done = threading.Event()
    errors: list[BaseException] = []

    def slow_run(text, **kw):
        started.set()
        release.wait(timeout=10)
        return "done"

    monkeypatch.setattr(srv, "core_run", slow_run)

    def _drive():
        try:
            with c.stream(
                "POST",
                "/ask/stream",
                json={"text": "hi", "conversation_id": "conv-inflight"},
                headers={**GOOD, **_ip(64)},
            ) as resp:
                for _ in resp.iter_text():
                    pass
        except BaseException as exc:
            errors.append(exc)
        finally:
            done.set()

    try:
        t = threading.Thread(target=_drive, daemon=True)
        t.start()
        assert started.wait(timeout=5), "worker never started"
        # Mid-flight: registry must show this conversation as processing.
        assert inflight.is_processing("conv-inflight") is True
        release.set()
        assert done.wait(timeout=10), "stream never finished"
        assert not errors, f"stream thread failed: {errors}"
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and inflight.is_processing("conv-inflight"):
            time.sleep(0.05)
        assert inflight.is_processing("conv-inflight") is False
    finally:
        release.set()
        inflight.reset_for_tests()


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
    monkeypatch.setattr(chat_api, "_MAX_AUDIO_BYTES", 10)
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
    """Callers that never send this field (WhatsApp, curl) —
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


# ---------------------------------------------------------------------
# Chat message shaping: thoughts + background-task outcomes
# ---------------------------------------------------------------------


def test_format_chat_messages_groups_worker_result_onto_parent(monkeypatch):
    # find_by_local_id hits the real DB otherwise -- make these tests
    # hermetic and exercise the "no durable row" fallback path explicitly.
    monkeypatch.setattr("orchestrator.tasks.store.find_by_local_id", lambda tid: None)
    exchanges = [
        {
            "id": 1,
            "query": "check my email",
            "response": "I'll start that in the background.",
            "created_at": None,
            "source": "api",
            "actions": None,
            "trace": json.dumps({
                "activity": [{"text": "→ using tool: start_task(title=check email)"}],
                "tasks": [{"id": "t1", "title": "check email", "status": "started"}],
            }),
        },
        {
            "id": 2,
            "query": "check Gmail for unread",
            "response": "3 unread on primary.",
            "created_at": None,
            "source": "task:t1:check email",
            "actions": None,
            "trace": None,
        },
    ]
    msgs = chat_api.format_chat_messages(exchanges)
    assert len(msgs) == 1
    assert msgs[0]["query"] == "check my email"
    assert msgs[0]["outcome"] == "3 unread on primary."
    assert msgs[0]["activity"][0]["text"].startswith("→ using tool: start_task")
    assert any((t.get("id") == "t1" and t.get("result") == "3 unread on primary.") for t in msgs[0]["tasks"])


def test_format_chat_messages_replays_persisted_trace_without_worker_row(monkeypatch):
    monkeypatch.setattr("orchestrator.tasks.store.find_by_local_id", lambda tid: None)
    exchanges = [
        {
            "query": "deploy it",
            "response": "Working on deploy in the background.",
            "created_at": None,
            "source": "api",
            "actions": None,
            "trace": json.dumps({
                "activity": [
                    {"text": "→ using tool: cursor_agent(prompt=deploy)"},
                    {"text": "→ tool cursor_agent done"},
                ],
                "tasks": [{"id": "t2", "title": "deploy", "status": "done", "result": "deployed."}],
                "outcome": "deployed.",
            }),
        },
    ]
    msgs = chat_api.format_chat_messages(exchanges)
    assert len(msgs) == 1
    assert msgs[0]["outcome"] == "deployed."
    assert len(msgs[0]["activity"]) == 2
    assert msgs[0]["tasks"][0]["id"] == "t2"


def test_format_chat_messages_attaches_worker_to_dispatching_turn_not_later_one(monkeypatch):
    """A follow-up while t1 was still running must not steal t1's result."""
    monkeypatch.setattr("orchestrator.tasks.store.find_by_local_id", lambda tid: None)
    exchanges = [
        {
            "id": 1,
            "query": "check my email",
            "response": "I've started that in the background.",
            "created_at": None,
            "source": "api",
            "actions": None,
            "trace": json.dumps({
                "activity": [{"text": "→ using tool: start_task(title=check email)"}],
                "tasks": [{"id": "t1", "title": "check email", "status": "started"}],
            }),
        },
        {
            "id": 2,
            "query": "what's 2+2",
            "response": "4",
            "created_at": None,
            "source": "api",
            "actions": None,
            "trace": None,
        },
        {
            "id": 3,
            "query": "check Gmail for unread",
            "response": "3 unread on primary.",
            "created_at": None,
            "source": "task:t1:check email",
            "actions": None,
            "trace": json.dumps({
                "activity": [{"text": "using gmail integration...", "task_id": "t1"}],
            }),
        },
    ]
    msgs = chat_api.format_chat_messages(exchanges)
    assert len(msgs) == 2
    assert msgs[0]["query"] == "check my email"
    assert msgs[0]["outcome"] == "3 unread on primary."
    assert any(t.get("id") == "t1" and t.get("result") == "3 unread on primary." for t in msgs[0]["tasks"])
    assert msgs[1]["query"] == "what's 2+2"
    assert not msgs[1].get("outcome")


def test_format_chat_messages_shows_failed_not_done_for_a_genuinely_failed_task(monkeypatch):
    """Real bug: the worker's own task:-sourced exchange always exists on ANY
    terminal outcome (success or failure), but the status was hardcoded to
    "done" regardless -- a failed task was misrepresented as successful in
    the chat UI. tasks_store carries the real status."""
    from datetime import datetime, timezone

    created = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(
        "orchestrator.tasks.store.find_by_local_id",
        lambda tid: {"status": "failed", "error": "disk full", "result": None, "created_at": created}
        if tid == "t1" else None,
    )
    exchanges = [
        {
            "id": 1, "query": "back up the DB", "response": "Started that in the background.",
            "created_at": created, "source": "api", "actions": None,
            "trace": json.dumps({"tasks": [{"id": "t1", "title": "back up", "status": "started"}]}),
        },
        {
            "id": 2, "query": "run the backup", "response": "(failed) disk full",
            "created_at": created, "source": "task:t1:back up", "actions": None, "trace": None,
        },
    ]
    msgs = chat_api.format_chat_messages(exchanges)
    task = next(t for t in msgs[0]["tasks"] if t["id"] == "t1")
    assert task["status"] == "failed"
    assert task["error"] == "disk full"
    # The worker's own exchange response already describes the failure
    # (core.run()'s own "(failed) ..." convention), so that's what surfaces
    # as the outcome -- the synthesized "Task failed: {error}" text is only
    # a fallback for when there's no result text at all (see the next test).
    assert msgs[0]["outcome"] == "(failed) disk full"


def test_format_chat_messages_synthesizes_outcome_when_the_exchange_has_no_response_text(monkeypatch):
    """When the worker's own exchange response is empty (e.g. an exception
    path that logged no text) but tasks_store has the real error, the chat
    bubble must still say SOMETHING instead of staying blank."""
    from datetime import datetime, timezone

    created = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(
        "orchestrator.tasks.store.find_by_local_id",
        lambda tid: {"status": "failed", "error": "disk full", "result": None, "created_at": created}
        if tid == "t1" else None,
    )
    exchanges = [
        {
            "id": 1, "query": "back up the DB", "response": "Started that in the background.",
            "created_at": created, "source": "api", "actions": None,
            "trace": json.dumps({"tasks": [{"id": "t1", "title": "back up", "status": "started"}]}),
        },
        {
            "id": 2, "query": "run the backup", "response": "",
            "created_at": created, "source": "task:t1:back up", "actions": None, "trace": None,
        },
    ]
    msgs = chat_api.format_chat_messages(exchanges)
    task = next(t for t in msgs[0]["tasks"] if t["id"] == "t1")
    assert task["status"] == "failed"
    assert msgs[0]["outcome"] == "Task failed: disk full"


def test_format_chat_messages_ignores_a_stale_reused_local_id_from_a_later_process(monkeypatch):
    """local_id (e.g. "t1") is only unique within one process lifetime -- a
    tasks_store row created AFTER this exchange belongs to some unrelated,
    later dispatch that happened to reuse the same id, not this one."""
    from datetime import datetime, timezone

    exchange_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    later_unrelated_row_time = datetime(2026, 6, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(
        "orchestrator.tasks.store.find_by_local_id",
        lambda tid: {
            "status": "failed", "error": "unrelated later failure", "result": None,
            "created_at": later_unrelated_row_time,
        },
    )
    exchanges = [
        {
            "id": 1, "query": "check email", "response": "Started in the background.",
            "created_at": exchange_time, "source": "api", "actions": None,
            "trace": json.dumps({"tasks": [{"id": "t1", "title": "check email", "status": "started"}]}),
        },
        {
            "id": 2, "query": "check gmail", "response": "3 unread.",
            "created_at": exchange_time, "source": "task:t1:check email", "actions": None, "trace": None,
        },
    ]
    msgs = chat_api.format_chat_messages(exchanges)
    task = next(t for t in msgs[0]["tasks"] if t["id"] == "t1")
    # Must fall back to the exchange's own (correct) data, not the stale row.
    assert task["status"] == "done"
    assert msgs[0]["outcome"] == "3 unread."


def test_format_chat_messages_catches_up_an_interrupted_task_with_no_worker_exchange(monkeypatch):
    """A task INTERRUPTED by its process dying mid-work never logs its own
    exchange at all (core.run() only logs on completion) -- without the
    tasks_store catch-up, the manager's ack bubble has nothing to update
    from and stays stuck on "started" forever."""
    from datetime import datetime, timezone

    created = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(
        "orchestrator.tasks.store.find_by_local_id",
        lambda tid: {"status": "interrupted", "error": None, "result": None, "created_at": created}
        if tid == "t9" else None,
    )
    monkeypatch.setattr("orchestrator.tasks.store.INTERRUPTED", "interrupted")
    exchanges = [
        {
            "id": 1, "query": "deploy the new build", "response": "Started that in the background.",
            "created_at": created, "source": "api", "actions": None,
            "trace": json.dumps({"tasks": [{"id": "t9", "title": "deploy", "status": "started"}]}),
        },
    ]
    msgs = chat_api.format_chat_messages(exchanges)
    assert len(msgs) == 1
    task = next(t for t in msgs[0]["tasks"] if t["id"] == "t9")
    assert task["status"] == "interrupted"
    assert "interrupted" in msgs[0]["outcome"].lower()


def test_format_chat_messages_never_leaks_the_internal_timestamp_key(monkeypatch):
    monkeypatch.setattr("orchestrator.tasks.store.find_by_local_id", lambda tid: None)
    exchanges = [{
        "id": 1, "query": "hi", "response": "hello", "created_at": None,
        "source": "api", "actions": None, "trace": None,
    }]
    msgs = chat_api.format_chat_messages(exchanges)
    assert "_created_at_raw" not in msgs[0]


def test_format_chat_messages_reused_local_ids_attach_to_correct_dispatchers(monkeypatch):
    """Local ids (t1) are reused across dispatches — outcomes must land on
    the dispatcher that started THAT title, not clobber a follow-up or an
    earlier t1 with a different title. Activity mentions of t1 must not
    hijack the parent map either."""
    from datetime import datetime, timezone

    monkeypatch.setattr("orchestrator.tasks.store.find_by_local_id", lambda tid: None)
    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 1, 1, 12, 1, tzinfo=timezone.utc)
    t2 = datetime(2026, 1, 1, 12, 2, tzinfo=timezone.utc)
    t3 = datetime(2026, 1, 1, 12, 3, tzinfo=timezone.utc)
    t4 = datetime(2026, 1, 1, 12, 4, tzinfo=timezone.utc)
    t5 = datetime(2026, 1, 1, 12, 5, tzinfo=timezone.utc)
    exchanges = [
        {
            "id": 1, "query": "check my email",
            "response": "I've started that in the background.",
            "created_at": t0, "source": "api", "actions": None,
            "trace": json.dumps({
                "activity": [{"text": "→ using tool: start_task(title=check email)"}],
                "tasks": [{"id": "t1", "title": "check email", "status": "started"}],
            }),
        },
        {
            "id": 2, "query": "what are you doing",
            "response": "Still working on t1.",
            "created_at": t1, "source": "api", "actions": None,
            # Unrelated message whose activity mentions t1 — old bug hijacked
            # the by_task map onto this follow-up.
            "trace": json.dumps({
                "activity": [{"text": "user asked about t1 status"}],
            }),
        },
        {
            "id": 3, "query": "check Gmail for unread",
            "response": "3 unread on primary.",
            "created_at": t2, "source": "task:t1:check email", "actions": None, "trace": None,
        },
        {
            "id": 4, "query": "remove the mic",
            "response": "Started that in the background.",
            "created_at": t3, "source": "api", "actions": None,
            "trace": json.dumps({
                "activity": [{"text": "→ using tool: start_task(title=remove mic)"}],
                "tasks": [{"id": "t1", "title": "remove mic", "status": "started"}],
            }),
        },
        {
            "id": 5, "query": "status?",
            "response": "Working on it.",
            "created_at": t4, "source": "api", "actions": None, "trace": None,
        },
        {
            "id": 6, "query": "remove mic UI",
            "response": "Mic controls removed.",
            "created_at": t5, "source": "task:t1:remove mic", "actions": None, "trace": None,
        },
    ]
    msgs = chat_api.format_chat_messages(exchanges)
    assert len(msgs) == 4
    email = next(m for m in msgs if m["query"] == "check my email")
    follow = next(m for m in msgs if m["query"] == "what are you doing")
    mic = next(m for m in msgs if m["query"] == "remove the mic")
    status = next(m for m in msgs if m["query"] == "status?")
    assert email["outcome"] == "3 unread on primary."
    assert any(t.get("id") == "t1" and t.get("title") == "check email"
               and t.get("result") == "3 unread on primary." for t in email["tasks"])
    assert not follow.get("outcome")
    assert not any(t.get("result") for t in (follow.get("tasks") or []))
    assert mic["outcome"] == "Mic controls removed."
    assert any(t.get("id") == "t1" and t.get("title") == "remove mic"
               and t.get("result") == "Mic controls removed." for t in mic["tasks"])
    assert not status.get("outcome")


def test_format_chat_messages_suspend_case_no_trace_attaches_via_ack_hint(monkeypatch):
    """iOS suspend aborts the SSE stream → manager exchange has trace=None.
    Outcome must still attach to the dispatcher via ack-hint scan, not the
    follow-up that sits between dispatcher and worker."""
    from datetime import datetime, timezone

    monkeypatch.setattr("orchestrator.tasks.store.find_by_local_id", lambda tid: None)
    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 1, 1, 12, 1, tzinfo=timezone.utc)
    t2 = datetime(2026, 1, 1, 12, 2, tzinfo=timezone.utc)
    exchanges = [
        {
            "id": 1, "query": "fix the live 500",
            "response": (
                "Started — the fix task is running now in the background. "
                "Here's what it's doing: 1. **B…"
            ),
            "created_at": t0, "source": "api", "actions": None, "trace": None,
        },
        {
            "id": 2, "query": "what are you doing",
            "response": "Still on it.",
            "created_at": t1, "source": "api", "actions": None, "trace": None,
        },
        {
            "id": 3, "query": "fix live 500",
            "response": "Fixed the 500 — root cause was a null cursor.",
            "created_at": t2, "source": "task:t1:fix live 500",
            "actions": None, "trace": None,
        },
    ]
    msgs = chat_api.format_chat_messages(exchanges)
    assert len(msgs) == 2
    assert msgs[0]["query"] == "fix the live 500"
    assert msgs[0]["outcome"] == "Fixed the 500 — root cause was a null cursor."
    assert msgs[1]["query"] == "what are you doing"
    assert not msgs[1].get("outcome")


def test_format_chat_messages_followup_quoting_title_does_not_steal_outcome(monkeypatch):
    """Ack-hint match must beat bare title match — a follow-up that quotes
    the task title must not steal the outcome from the dispatcher."""
    from datetime import datetime, timezone

    monkeypatch.setattr("orchestrator.tasks.store.find_by_local_id", lambda tid: None)
    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 1, 1, 12, 1, tzinfo=timezone.utc)
    t2 = datetime(2026, 1, 1, 12, 2, tzinfo=timezone.utc)
    exchanges = [
        {
            "id": 1, "query": "fix it",
            "response": "Started — the fix task is running now in the background.",
            "created_at": t0, "source": "api", "actions": None, "trace": None,
        },
        {
            "id": 2, "query": "is it done?",
            "response": "is the 'Fix live 500' task done?",
            "created_at": t1, "source": "api", "actions": None, "trace": None,
        },
        {
            "id": 3, "query": "fix live 500",
            "response": "All fixed.",
            "created_at": t2, "source": "task:t1:Fix live 500",
            "actions": None, "trace": None,
        },
    ]
    msgs = chat_api.format_chat_messages(exchanges)
    assert msgs[0]["outcome"] == "All fixed."
    assert not msgs[1].get("outcome")


def test_format_chat_messages_dispatch_ack_started_running_now_and_same_id_collision(monkeypatch):
    """Production edge cases (851452/851454):

    1. Ack "Started — … is running now." (no "in the background") must match
       the dispatch-ack hint regex so the worker attaches to the right parent.
    2. Two different tasks can share local id t1; a later dispatcher that
       already owns t1 under a different title must be skipped so outcomes
       do not silently merge/overwrite across tasks.

    Exchange order mirrors production: A, B, B's worker (id=4), A's worker
    (id=5) — B's worker finishes first even though A dispatched first.
    """
    from datetime import datetime, timezone

    monkeypatch.setattr("orchestrator.tasks.store.find_by_local_id", lambda tid: None)

    # Sanity: the production ack must match; ordinary status chatter must not.
    assert chat_api._DISPATCH_ACK_HINT_RE.search(
        "Started — the fix task is running now. Here's what it's doing:"
    )
    assert not chat_api._DISPATCH_ACK_HINT_RE.search("What are you doing")
    assert not chat_api._DISPATCH_ACK_HINT_RE.search("Still running — ~30 minutes in")
    assert not chat_api._DISPATCH_ACK_HINT_RE.search("Done — corrected and verified")

    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 1, 1, 12, 1, tzinfo=timezone.utc)
    t2 = datetime(2026, 1, 1, 12, 2, tzinfo=timezone.utc)
    t3 = datetime(2026, 1, 1, 12, 3, tzinfo=timezone.utc)
    exchanges = [
        {
            "id": 1,
            "query": "fix this",
            "response": (
                "Started — the fix task is running now. Here's what it's doing: "
                "1. **Backend**: …"
            ),
            "created_at": t0,
            "source": "api",
            "actions": None,
            "trace": None,
        },
        {
            "id": 2,
            "query": "update your pwa",
            "response": (
                "Started. The removal task is running in the background: "
                "it'll strip the mic button"
            ),
            "created_at": t1,
            "source": "api",
            "actions": None,
            "trace": None,
        },
        {
            "id": 4,
            "query": "remove mic",
            "response": "Done — mic removed.",
            "created_at": t2,
            "source": "task:t1:Remove voice mic from PWA",
            "actions": None,
            "trace": None,
        },
        {
            "id": 5,
            "query": "fix pwa bg",
            "response": "Done — background processing fixed.",
            "created_at": t3,
            "source": "task:t1:Fix PWA background processing",
            "actions": None,
            "trace": None,
        },
    ]
    msgs = chat_api.format_chat_messages(exchanges)
    assert len(msgs) == 2
    a = next(m for m in msgs if m["query"] == "fix this")
    b = next(m for m in msgs if m["query"] == "update your pwa")
    assert a["outcome"] == "Done — background processing fixed."
    assert b["outcome"] == "Done — mic removed."
    assert a["tasks"] and a["tasks"][0]["id"] == "t1"
    assert a["tasks"][0]["title"] == "Fix PWA background processing"
    assert b["tasks"] and b["tasks"][0]["id"] == "t1"
    assert b["tasks"][0]["title"] == "Remove voice mic from PWA"
    # Neither outcome leaks onto the other message.
    assert a["outcome"] != b["outcome"]
    assert not any(
        (t.get("result") or "") == "Done — mic removed." for t in a["tasks"]
    )
    assert not any(
        (t.get("result") or "") == "Done — background processing fixed."
        for t in b["tasks"]
    )


def test_format_chat_messages_ignores_mismerged_terminal_trace_entry(monkeypatch):
    """OLD _persist_chat_trail could merge a finished task into the wrong
    exchange's trace (matched by local id in activity text). Terminal
    trace entries whose title is not mentioned in the parent response must
    not claim the by_task slot — the real dispatcher (ack-hint match) wins.
    """
    import json
    from datetime import datetime, timezone

    monkeypatch.setattr("orchestrator.tasks.store.find_by_local_id", lambda tid: None)

    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 1, 1, 12, 1, tzinfo=timezone.utc)
    t2 = datetime(2026, 1, 1, 12, 2, tzinfo=timezone.utc)
    mismerged_trace = json.dumps(
        {
            "tasks": [
                {
                    "id": "t1",
                    "task_id": "t1",
                    "title": "Remove voice mic from Aanya PWA",
                    "status": "done",
                    "result": "Done — the mic is gone.",
                }
            ],
            "outcome": "Done — the mic is gone.",
        }
    )
    exchanges = [
        {
            "id": 1,
            "query": "Now update your pwa",
            "response": (
                "Started. The removal task is running in the background: "
                "it'll strip the mic button"
            ),
            "created_at": t0,
            "source": "api",
            "actions": None,
            "trace": None,
        },
        {
            "id": 2,
            "query": "What are you doing",
            "response": (
                'Right now I\'m running the **"Fix live 500 after Next.js '
                'migration"** task (started ~2 min ago) — it\'s deep in the '
                "middle of a live investigation into why the deployed site errors."
            ),
            "created_at": t1,
            "source": "api",
            "actions": None,
            "trace": mismerged_trace,
        },
        {
            "id": 3,
            "query": "remove the mic",
            "response": "Done — the mic is gone.",
            "created_at": t2,
            "source": "task:t1:Remove voice mic from Aanya PWA",
            "actions": None,
            "trace": None,
        },
    ]
    msgs = chat_api.format_chat_messages(exchanges)
    assert len(msgs) == 2
    assert msgs[0]["id"] == 1
    assert msgs[0]["outcome"] == "Done — the mic is gone."
    assert msgs[0]["tasks"] and msgs[0]["tasks"][0]["id"] == "t1"
    assert msgs[1]["id"] == 2
    assert not msgs[1].get("tasks")
    assert not msgs[1].get("outcome")


def test_format_chat_messages_strips_start_task_tool_chatter(monkeypatch):
    """Raw start_task tool echo must leave the chat bubble and become a
    thought line; trailing model prose is kept."""
    monkeypatch.setattr("orchestrator.tasks.store.find_by_local_id", lambda tid: None)
    raw_echo = (
        'Started background task t1: "check email". It is running now in the '
        "background. Tell the user briefly that you've started it; do NOT "
        "report a result yet — you'll be notified when it finishes."
    )
    exchanges = [{
        "id": 1, "query": "check email", "response": raw_echo,
        "created_at": None, "source": "api", "actions": None, "trace": None,
    }]
    msgs = chat_api.format_chat_messages(exchanges)
    assert len(msgs) == 1
    assert "Tell the user briefly" not in msgs[0]["response"]
    assert "It is running now in the background" not in msgs[0]["response"]
    assert any(
        (a if isinstance(a, str) else a.get("text", "")).lower().startswith(
            "started background task t1"
        )
        for a in msgs[0]["activity"]
    )
    assert "Started background task t1 — check email (running in the background)." == msgs[0]["response"]

    # Variant: echo + trailing model text — keep the trailing prose.
    with_tail = raw_echo + " I've started that, will report when done."
    exchanges2 = [{
        "id": 2, "query": "check email", "response": with_tail,
        "created_at": None, "source": "api", "actions": None, "trace": None,
    }]
    msgs2 = chat_api.format_chat_messages(exchanges2)
    assert "Tell the user briefly" not in msgs2[0]["response"]
    assert "I've started that, will report when done." in msgs2[0]["response"]
    assert any(
        (a if isinstance(a, str) else a.get("text", "")).lower().startswith(
            "started background task t1"
        )
        for a in msgs2[0]["activity"]
    )


def test_ask_stream_emits_structured_task_events(client, monkeypatch):
    c, srv = client
    from types import SimpleNamespace

    def fake_run(text, **kw):
        ui_mod = srv.ui
        ui_mod.write_line("→ using tool: start_task(title=demo)")
        # A task started from this chat carries its conversation, like a
        # real start_task call does. A task from ANOTHER conversation, running
        # at the same time, must not show up in this stream.
        task = SimpleNamespace(id="t-stream-test", title="demo", result="42 files", error=None, review=None,
                               conversation_id="conv-task")
        other = SimpleNamespace(id="t-other-chat", title="other", result="not yours", error=None, review=None,
                                conversation_id="conv-elsewhere")
        srv.task_runner._emit("started", task, "")
        srv.task_runner._emit("started", other, "")
        srv.task_runner._emit("done", other, "")
        srv.task_runner._emit("done", task, "")
        return "Started that in the background."

    monkeypatch.setattr(srv, "core_run", fake_run)
    with c.stream(
        "POST",
        "/ask/stream",
        json={"text": "count the files", "conversation_id": "conv-task"},
        headers={**GOOD, **_ip(17)},
    ) as resp:
        body = "".join(resp.iter_text())

    events = _parse_sse(body)
    types = [e["type"] for e in events]
    assert "task" in types
    started = next(e for e in events if e.get("type") == "task" and e.get("status") == "started")
    assert started["task_id"] == "t-stream-test"
    done = next(e for e in events if e.get("type") == "task" and e.get("status") == "done")
    assert done["result"] == "42 files"
    assert not any(e.get("task_id") == "t-other-chat" for e in events)
    assert types[-1] == "done"


def test_ask_stream_task_payload_matches_ws_hub(client):
    """SSE and WebSocket must carry the same completion fields so the app
    can share one handler."""
    from types import SimpleNamespace

    from orchestrator import ws_hub

    c, srv = client
    task = SimpleNamespace(
        id="t-align",
        title="align",
        result="done-now",
        error=None,
        conversation_id="conv-align",
        activity=[{"message": "wrapping up"}],
        review=None,
    )
    sse = srv._task_sse_event("done", task)
    ws = ws_hub.task_event("done", task)
    assert sse == ws
    assert sse["result"] == "done-now"
    assert sse["conversation_id"] == "conv-align"
    assert sse["current_step"] == "wrapping up"


def test_ask_stream_persists_trace_onto_the_manager_exchange(client, monkeypatch):
    c, srv = client
    captured = {}

    def fake_run(text, **kw):
        srv.ui.write_line("→ thinking (test)...")
        return "ok"

    monkeypatch.setattr(srv, "core_run", fake_run)
    monkeypatch.setattr(srv, "latest_user_exchange_id", lambda cid: 77)
    monkeypatch.setattr(
        srv,
        "update_exchange_trace",
        lambda eid, trace: captured.update({"id": eid, "trace": trace}),
    )
    with c.stream(
        "POST",
        "/ask/stream",
        json={"text": "hi", "conversation_id": "conv-trace"},
        headers={**GOOD, **_ip(18)},
    ) as resp:
        "".join(resp.iter_text())

    assert captured.get("id") == 77
    assert "activity" in captured.get("trace", {})
    texts = [a.get("text", "") for a in captured["trace"]["activity"]]
    assert any("thinking" in t for t in texts)


def test_ask_stream_forwards_worker_activity_after_manager_ack(client, monkeypatch):
    """The live bug: manager acks 't1 started', stream closes, worker thoughts
    never reach the app. After the fix the stream must stay open, emit the
    worker's tool lines, and include the structured done event with the result."""
    c, srv = client

    def fake_run(text, **kw):
        if kw.get("manager"):
            from orchestrator.tasks import runner

            runner.dispatch("count files", "count them", voice=False)
            return "Started background task — I'll handle it."
        source = kw.get("source") or "task:unknown"
        srv.ui.set_run_label(source)
        srv.ui.write_line("using tool: run_shell(command=find ~/Downloads | wc -l)")
        srv.ui.write_line("tool run_shell done")
        return "10,092 files"

    monkeypatch.setattr(srv, "core_run", fake_run)
    monkeypatch.setattr("orchestrator.core.run", fake_run)
    monkeypatch.setattr(srv, "_STREAM_TAIL_SECONDS", 8)
    # Every task is reviewed now; stub it so no live model call decides
    # whether the done event lands before the tail closes.
    monkeypatch.setattr("orchestrator.tasks.review.review", lambda req, res: ("ok", "", ""))

    with c.stream(
        "POST",
        "/ask/stream",
        json={"text": "how many files in downloads"},
        headers={**GOOD, **_ip(19)},
    ) as resp:
        body = "".join(resp.iter_text())

    events = _parse_sse(body)
    types = [e.get("type") for e in events]
    assert "answer" in types
    assert types[-1] == "done"
    activity_texts = " ".join(e.get("text") or "" for e in events if e.get("type") == "activity")
    assert "run_shell" in activity_texts
    done_events = [
        e for e in events
        if e.get("type") == "task" and e.get("status") == "done"
    ]
    assert done_events, "expected a structured task-done event with the worker result"
    assert any("10,092" in str(e.get("result") or "") for e in done_events)


def test_format_chat_messages_redirect_turn_does_not_repeat_task(monkeypatch):
    """A message sent while t1 ran (a redirect) also recorded t1 in its trace,
    with the result. The result must show once, on the message that started it."""
    monkeypatch.setattr("orchestrator.tasks.store.find_by_local_id", lambda tid: None)
    title = "demo v3"
    result = "v3 is in place."
    exchanges = [
        {
            "id": 1, "query": "make v3", "response": "Started v3.", "created_at": None,
            "source": "api", "actions": None,
            "trace": json.dumps({"tasks": [{"id": "t1", "title": title, "status": "slow"}]}),
        },
        {
            "id": 2, "query": "don't screen record, simulate it",
            "response": f"Sent through to {title}.", "created_at": None,
            "source": "api", "actions": None,
            "trace": json.dumps({
                "tasks": [{"id": "t1", "title": title, "status": "done", "result": result}],
                "outcome": result,
            }),
        },
        {
            "id": 3, "query": "build v3", "response": result, "created_at": None,
            "source": f"task:t1:{title}", "actions": None, "trace": None,
        },
    ]
    msgs = chat_api.format_chat_messages(exchanges)
    assert len(msgs) == 2
    assert msgs[0]["outcome"] == result
    assert [t["id"] for t in msgs[0]["tasks"]] == ["t1"]
    assert msgs[1]["tasks"] == []
    assert not msgs[1].get("outcome")


def test_messages_can_be_paged_and_trimmed_for_a_phone(monkeypatch):
    """limit keeps the newest messages, before pages back, lean drops what only
    the desktop draws; without them the response is as before."""
    from orchestrator import chat_api, conversations

    rows = [{"id": i, "query": f"q{i}", "response": f"a{i}", "activity": ["x"], "steps": [1], "actions": "z",
             "tasks": [{"id": "t1", "status": "done", "activity": ["long"], "steps": [1]}]} for i in range(1, 8)]
    monkeypatch.setattr(conversations, "get_conversation", lambda cid: {"id": cid})
    monkeypatch.setattr(conversations, "conversation_exchanges", lambda cid: [])
    monkeypatch.setattr(chat_api, "format_chat_messages", lambda ex: [dict(r) for r in rows])

    full = chat_api.get_conversation_messages("c1")
    assert [m["id"] for m in full["messages"]] == [1, 2, 3, 4, 5, 6, 7]
    assert full["has_more"] is False and "steps" in full["messages"][0]

    page = chat_api.get_conversation_messages("c1", limit=3, lean=True)
    assert [m["id"] for m in page["messages"]] == [5, 6, 7] and page["has_more"] is True
    assert "steps" not in page["messages"][0] and "activity" not in page["messages"][0]
    assert page["messages"][0]["tasks"] == [{"id": "t1", "status": "done"}]

    older = chat_api.get_conversation_messages("c1", limit=3, before=5, lean=True)
    assert [m["id"] for m in older["messages"]] == [2, 3, 4] and older["has_more"] is True
    last = chat_api.get_conversation_messages("c1", limit=3, before=2)
    assert [m["id"] for m in last["messages"]] == [1] and last["has_more"] is False


def test_lean_message_lists_apps_to_connect():
    from orchestrator import chat_api

    m = {"id": 1, "query": "q", "response": "a", "tasks": [{"id": "t1", "status": "done", "activity": ["┃ t1 x connect app slack: Slack · Work"]}],
         "activity": ["→ thinking", "\x1b[2mconnect app gmail: Gmail\x1b[0m", {"text": "connect app gmail: Gmail"}, "using app notion: Notion · Read page"]}
    lean = chat_api._lean_message(m)
    assert lean["connect"] == [{"slug": "gmail", "name": "Gmail", "account": None}, {"slug": "slack", "name": "Slack", "account": "Work"}]
    assert "connect" not in chat_api._lean_message({"id": 2, "query": "q", "response": "a", "activity": ["→ thinking"]})


def test_action_notes_are_not_shown_to_people():
    from orchestrator.memory.history import hide_action_notes

    end = "I'll send the file.\n\n[Actions I took this turn: task_status(task_id=t16); run_shell(command=ls [a-z]*)]"
    assert hide_action_notes(end) == "I'll send the file."
    cut = "Done.\n\n[Actions I took this turn: run_shell(command=cd ~/x && awk '/^<a id=...)"
    assert hide_action_notes(cut) == "Done."
    mid = "First part.\n\n[Actions it took: web_search(query=x)]\n\nSecond part stays."
    assert hide_action_notes(mid) == "First part.\n\nSecond part stays."
    assert hide_action_notes("Nothing to hide [Actions are fine].") == "Nothing to hide [Actions are fine]."


def test_a_helper_result_says_when_it_came_in():
    """So the app can show it after what was said meanwhile, not above it."""
    from datetime import datetime, timedelta, timezone

    from orchestrator import chat_api

    t = datetime(2026, 12, 15, 21, 50, tzinfo=timezone.utc)
    rows = [
        {"id": 1, "query": "Landed?", "response": "Checking now.", "source": "api", "created_at": t, "trace": {"tasks": [{"id": "t1", "title": "AI 128 check"}]}},
        {"id": 2, "query": "?", "response": "Still looking.", "source": "api", "created_at": t + timedelta(seconds=20), "trace": {}},
        {"id": 3, "query": "x", "response": "Landed at 03:29.", "source": "task:t1:AI 128 check", "created_at": t + timedelta(seconds=45), "trace": {}},
    ]
    out = chat_api.format_chat_messages(rows)
    assert [m["id"] for m in out] == [1, 2]
    assert out[0]["outcome"] == "Landed at 03:29." and out[0]["outcome_at"] > out[1]["created_at"]
    assert out[1]["outcome_at"] is None
