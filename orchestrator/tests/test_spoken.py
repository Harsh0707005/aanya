"""spoken_summary is one tool-less completion. Failures return None."""

from __future__ import annotations

import importlib
import inspect
import time

import pytest
from fastapi.testclient import TestClient

from orchestrator.providers.base import Message, Response
from orchestrator.spoken import spoken_model_name, spoken_summary

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def _spoken_pass_on(monkeypatch):
    """The second model pass is opt-in now (AANYA_SPOKEN_PASS); these tests cover it."""
    monkeypatch.setenv("AANYA_SPOKEN_PASS", "1")


class _FakeProvider:
    def __init__(self, content="The server is healthy.", *, raises=False, delay=0.0, sink=None):
        self.content = content
        self.raises = raises
        self.delay = delay
        self.sink = sink if sink is not None else []

    def complete(self, messages, tools=None, system=None):
        self.sink.append({
            "messages": messages,
            "tools": tools,
            "system": system,
        })
        if self.delay:
            time.sleep(self.delay)
        if self.raises:
            raise RuntimeError("provider down")
        return Response(content=self.content, model="fake")


def _patch_provider(monkeypatch, provider):
    monkeypatch.setattr(
        "orchestrator.spoken._load_provider",
        lambda: provider,
    )


def test_normal_return_is_one_tool_less_call(monkeypatch):
    calls = []
    provider = _FakeProvider("  The server is healthy.  ", sink=calls)
    _patch_provider(monkeypatch, provider)
    out = spoken_summary("a very long written answer about the server", kind="answer")
    assert out == "The server is healthy."
    assert len(calls) == 1
    assert calls[0]["tools"] is None
    assert calls[0]["system"]
    assert isinstance(calls[0]["messages"][0], Message)
    assert calls[0]["messages"][0].role == "user"
    assert "a very long written answer" in calls[0]["messages"][0].content
    # The spoken string is the result. It is not fed back into another call.
    assert len(calls) == 1


def test_provider_raising_returns_none(monkeypatch):
    calls = []
    _patch_provider(monkeypatch, _FakeProvider(raises=True, sink=calls))
    assert spoken_summary("hello") is None
    assert len(calls) == 1
    assert calls[0]["tools"] is None


def test_empty_output_returns_none(monkeypatch):
    calls = []
    _patch_provider(monkeypatch, _FakeProvider("   ", sink=calls))
    assert spoken_summary("hello") is None
    assert len(calls) == 1


def test_timeout_returns_none(monkeypatch):
    calls = []
    _patch_provider(monkeypatch, _FakeProvider("too late", delay=0.6, sink=calls))
    started = time.monotonic()
    assert spoken_summary("hello", timeout_s=0.15) is None
    elapsed = time.monotonic() - started
    assert elapsed < 0.5
    assert len(calls) == 1
    assert calls[0]["tools"] is None


def test_completion_prompt_asks_for_the_outcome(monkeypatch):
    calls = []
    _patch_provider(monkeypatch, _FakeProvider("Mail is caught up.", sink=calls))
    out = spoken_summary(
        "Your task, check mail, is done. Three unread.",
        kind="completion",
        context="check my mail",
    )
    assert out == "Mail is caught up."
    system = calls[0]["system"]
    assert "outcome" in system.lower()
    assert "check my mail" in calls[0]["messages"][0].content
    assert len(calls) == 1
    assert calls[0]["tools"] is None


def test_unset_model_env_does_not_raise(monkeypatch):
    monkeypatch.delenv("AANYA_SPOKEN_MODEL", raising=False)
    assert spoken_model_name("deepseek") == "deepseek-chat"
    assert spoken_model_name("unknown-provider") is None
    monkeypatch.setenv("AANYA_SPOKEN_MODEL", "tiny-local")
    assert spoken_model_name("openai") == "tiny-local"


def test_does_not_reference_the_agent_loop():
    src = inspect.getsource(importlib.import_module("orchestrator.spoken"))
    assert "core.run" not in src
    assert "log_exchange" not in src
    assert "start_task" not in src
    assert "spoken_summary(" not in src.split("def spoken_summary", 1)[1].split("def _complete", 1)[0]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    yield TestClient(srv.app), srv


def _ip(n: int) -> dict:
    return {"X-Forwarded-For": f"10.9.0.{n}"}


def _parse_sse(text: str) -> list[dict]:
    import json
    events = []
    for block in text.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].lstrip()))
    return events


def test_voice_stream_adds_spoken_without_changing_answer(client, monkeypatch):
    c, srv = client
    full = "The server is healthy and serving traffic on port eighty ten."
    monkeypatch.setattr(srv, "core_run", lambda text, **kw: full)
    monkeypatch.setattr(
        "orchestrator.spoken.spoken_and_display",
        lambda text, **kw: ("The server is healthy.", "Server healthy"),
    )
    with c.stream(
        "POST", "/ask/stream",
        json={"text": "status", "voice": True},
        headers={**GOOD, **_ip(1)},
    ) as resp:
        body = "".join(resp.iter_text())
    events = _parse_sse(body)
    answers = [e for e in events if e.get("type") == "answer"]
    assert len(answers) == 1
    assert answers[0]["answer"] == full
    assert answers[0]["spoken"] == "The server is healthy."
    assert answers[0]["display"] == "Server healthy"


def test_voice_stream_omits_spoken_when_summary_is_none(client, monkeypatch):
    c, srv = client
    full = "The server is healthy and serving traffic on port eighty ten."
    monkeypatch.setattr(srv, "core_run", lambda text, **kw: full)
    monkeypatch.setattr("orchestrator.spoken.spoken_and_display", lambda text, **kw: (None, None))
    with c.stream(
        "POST", "/ask/stream",
        json={"text": "status", "voice": True},
        headers={**GOOD, **_ip(2)},
    ) as resp:
        body = "".join(resp.iter_text())
    answer = next(e for e in _parse_sse(body) if e.get("type") == "answer")
    assert answer["answer"] == full
    assert "spoken" not in answer
    assert "display" not in answer


def test_text_stream_does_not_summarize(client, monkeypatch):
    c, srv = client
    full = "The server is healthy and serving traffic on port eighty ten."
    calls = []
    monkeypatch.setattr(srv, "core_run", lambda text, **kw: full)

    def boom(text, **kw):
        calls.append(text)
        return ("should not be used", "nope")

    monkeypatch.setattr("orchestrator.spoken.spoken_and_display", boom)
    with c.stream(
        "POST", "/ask/stream",
        json={"text": "status"},
        headers={**GOOD, **_ip(3)},
    ) as resp:
        body = "".join(resp.iter_text())
    answer = next(e for e in _parse_sse(body) if e.get("type") == "answer")
    assert answer["answer"] == full
    assert "spoken" not in answer
    assert "display" not in answer
    assert calls == []


def test_ask_voice_includes_spoken_and_plain_ask_stays_the_same(client, monkeypatch):
    c, srv = client
    monkeypatch.setattr(srv, "core_run", lambda text, **kw: f"answered:{text}")
    monkeypatch.setattr(
        "orchestrator.spoken.spoken_and_display",
        lambda text, **kw: ("short", "disp"),
    )
    plain = c.post("/ask", json={"text": "hi"}, headers={**GOOD, **_ip(4)})
    assert plain.status_code == 200
    assert plain.json() == {"answer": "answered:hi", "attachments": []}

    voiced = c.post(
        "/ask",
        json={"text": "hi", "voice": True},
        headers={**GOOD, **_ip(5)},
    )
    assert voiced.status_code == 200
    body = voiced.json()
    assert body["answer"] == "answered:hi"
    assert body["spoken"] == "short"
    assert body["display"] == "disp"
    assert body["attachments"] == []


def test_summarize_returns_spoken_and_does_not_run_the_agent(client, monkeypatch):
    c, srv = client
    seen = {}

    def fake(text, kind="answer", context="", timeout_s=None):
        seen["text"] = text
        seen["kind"] = kind
        seen["context"] = context
        return (
            "Both checks finished. One is ready and the other ran out of disk.",
            "1 ready, 1 failed",
        )

    monkeypatch.setattr("orchestrator.spoken.spoken_and_display", fake)

    def explode(*a, **k):
        raise AssertionError("core_run must not run for /summarize")

    monkeypatch.setattr(srv, "core_run", explode)
    r = c.post(
        "/summarize",
        json={
            "text": "Your task, alpha, is done. Alpha is ready.",
            "kind": "completion",
            "title": "check the two servers",
        },
        headers={**GOOD, **_ip(6)},
    )
    assert r.status_code == 200
    assert r.json() == {
        "spoken": "Both checks finished. One is ready and the other ran out of disk.",
        "display": "1 ready, 1 failed",
    }
    assert seen["kind"] == "completion"
    assert seen["context"] == "check the two servers"
    assert "Alpha is ready" in seen["text"]


def test_summarize_null_is_not_an_error(client, monkeypatch):
    c, srv = client
    monkeypatch.setattr("orchestrator.spoken.spoken_and_display", lambda *a, **k: (None, None))
    monkeypatch.setattr(srv, "core_run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no")))
    r = c.post(
        "/summarize",
        json={"text": "full result", "kind": "completion"},
        headers={**GOOD, **_ip(7)},
    )
    assert r.status_code == 200
    assert r.json() == {"spoken": None, "display": None}


def test_summarize_requires_auth(client):
    c, _srv = client
    r = c.post("/summarize", json={"text": "hi", "kind": "answer"}, headers=_ip(8))
    assert r.status_code == 401
