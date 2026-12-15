"""Tests for activity mirroring + /ask/stream SSE on the server."""

from __future__ import annotations

import asyncio
import importlib
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from orchestrator import activity, ui

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

    importlib.reload(srv)
    # Fresh per-IP auth state so one test's lockout can't leak into another.
    srv._auth_failures.clear()
    srv._locked_until.clear()
    yield TestClient(srv.app), srv


def _ip(n: int) -> dict:
    return {"X-Forwarded-For": f"10.0.1.{n}"}


def _parse_sse(text: str) -> list[dict]:
    events = []
    for block in text.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].lstrip()))
    return events


def test_activity_publish_is_noop_without_subscribers():
    # Must not raise and must not retain state — local mode depends on this.
    activity.publish_line("→ should disappear")
    assert activity.has_subscribers() is False


def test_activity_session_receives_mirrored_lines():
    with activity.session() as session:
        ui.write_line("→ thinking (test)...")
        event = session.q.get(timeout=1)
        assert event == {"type": "activity", "text": "→ thinking (test)..."}
    assert activity.has_subscribers() is False


def test_activity_publish_line_includes_task_id_from_label(monkeypatch):
    """Background-worker lines should carry task_id so the app can route them."""
    monkeypatch.setattr(ui, "current_label", lambda: ("t3", "demo"))
    with activity.session() as session:
        activity.publish_line("┃ t3 using tool: run_shell")
        event = session.q.get(timeout=1)
        assert event["type"] == "activity"
        assert event["task_id"] == "t3"
        assert "run_shell" in event["text"]


def test_activity_session_routes_by_task_id():
    with activity.session() as session:
        session.note_task("t9")
        # Simulate a worker thread that isn't the session owner.
        def worker():
            activity.publish_line("┃ t9 doing work", task_id="t9")

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        event = session.q.get(timeout=1)
        assert "t9 doing work" in event["text"]
        assert event.get("task_id") == "t9"


def test_note_task_follows_copied_context_onto_a_pool_thread():
    """start_task often runs on a tool-pool thread (copy_context), not the
    /ask/stream owner thread. The session must still be noted so the SSE
    tail stays open and worker lines route to this stream."""
    import contextvars

    with activity.session() as session:
        token = activity.bind_current(session)
        try:
            def pool_work():
                activity.note_task("t4")
                activity.publish_line("┃ t4 using tool: run_shell", task_id="t4")

            ctx = contextvars.copy_context()
            t = threading.Thread(target=ctx.run, args=(pool_work,))
            t.start()
            t.join()
            assert "t4" in session.task_ids
            event = session.q.get(timeout=1)
            assert event.get("task_id") == "t4"
            assert "run_shell" in event["text"]
        finally:
            activity.reset_current(token)


def test_stream_tasks_done_discovers_tasks_spawned_during_the_request():
    from orchestrator.tasks import runner as task_runner
    from orchestrator.tasks.registry import TaskStatus
    from orchestrator.server import _stream_tasks_done

    session = activity.ActivitySession()
    session.preexisting_task_ids = {t.id for t in task_runner.registry().all()}
    assert _stream_tasks_done(session) is True

    task = task_runner.registry().create("spawned-during-request", "do it")
    try:
        assert _stream_tasks_done(session) is False
        assert task.id in session.task_ids
        task_runner.registry().update(task.id, status=TaskStatus.DONE, result="ok")
        assert _stream_tasks_done(session) is True
    finally:
        try:
            task_runner.registry().update(task.id, status=TaskStatus.DONE, result="cleanup")
        except Exception:
            pass


def test_open_stream_does_not_adopt_a_helper_a_later_message_started():
    """A stream stays open while its helper runs; a later message in the same
    conversation dispatches its own helper. The earlier stream must not take it
    (that put one result under several messages)."""
    from orchestrator.tasks import runner as task_runner
    from orchestrator.tasks.registry import TaskStatus
    from orchestrator.server import _stream_tasks_done

    with activity.session() as first, activity.session() as second:
        first.preexisting_task_ids = set()
        second.preexisting_task_ids = set()
        task = task_runner.registry().create("later-message-helper", "do it")
        try:
            token = activity.bind_current(second)
            try:
                activity.note_task(task.id)  # dispatched by the second message
            finally:
                activity.reset_current(token)
            assert task.id in second.task_ids
            assert _stream_tasks_done(first) is True
            assert task.id not in first.task_ids
            assert activity.claimed_by_other(task.id, first)
        finally:
            task_runner.registry().update(task.id, status=TaskStatus.DONE, result="ok")


def test_ask_stream_emits_activity_then_answer(client, monkeypatch):
    c, srv = client

    def fake_run(text, **kw):
        # Emit the same way core.run does — through ui.write_line.
        ui.write_line("→ thinking (fake)...")
        ui.write_line(f"→ using tool: run_shell(command=echo {text})")
        return f"answered:{text}"

    monkeypatch.setattr(srv, "core_run", fake_run)

    with c.stream(
        "POST",
        "/ask/stream",
        json={"text": "hi"},
        headers={**GOOD, **_ip(1)},
    ) as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]
        body = "".join(resp.iter_text())

    events = _parse_sse(body)
    types = [e["type"] for e in events]
    assert "activity" in types
    assert types.count("answer") == 1
    assert types[-1] == "done"
    answer = next(e for e in events if e["type"] == "answer")
    assert answer["answer"] == "answered:hi"
    texts = [e["text"] for e in events if e["type"] == "activity"]
    assert any("thinking" in t for t in texts)
    assert any("run_shell" in t for t in texts)


def test_ask_stream_requires_auth(client):
    c, _ = client
    r = c.post("/ask/stream", json={"text": "hi"}, headers=_ip(2))
    assert r.status_code == 401


def test_ask_stream_forwards_voice_flag(client, monkeypatch):
    c, srv = client
    seen = {}

    def fake_run(text, **kw):
        seen.update(kw)
        return "ok"

    monkeypatch.setattr(srv, "core_run", fake_run)
    # Voice turns now take a second spoken+display pass. Keep this test on
    # the agent flag only — the spoken/display pass has its own tests.
    monkeypatch.setattr("orchestrator.spoken.spoken_and_display", lambda *a, **k: (None, None))
    with c.stream(
        "POST",
        "/ask/stream",
        json={"text": "hi", "voice": True},
        headers={**GOOD, **_ip(3)},
    ) as resp:
        body = "".join(resp.iter_text())

    events = _parse_sse(body)
    assert any(e.get("type") == "answer" and e.get("answer") == "ok" for e in events)
    assert seen.get("voice") is True
    assert seen.get("manager") is True


def test_ask_stream_error_becomes_error_event(client, monkeypatch):
    c, srv = client

    def boom(text, **kw):
        raise RuntimeError("model exploded")

    monkeypatch.setattr(srv, "core_run", boom)
    with c.stream(
        "POST",
        "/ask/stream",
        json={"text": "hi"},
        headers={**GOOD, **_ip(4)},
    ) as resp:
        body = "".join(resp.iter_text())

    events = _parse_sse(body)
    err = next(e for e in events if e["type"] == "error")
    assert "model exploded" in err["error"]
    assert events[-1]["type"] == "done"


def test_plain_ask_still_works_unchanged(client, monkeypatch):
    """The non-streaming /ask endpoint must stay byte-compatible for the phone UI
    (aside from the additive "attachments" field — always empty here since no
    conversation_id was sent, so there's no exchange to look up outbound
    files against)."""
    c, srv = client
    monkeypatch.setattr(srv, "core_run", lambda text, **kw: f"answered:{text}")
    r = c.post("/ask", json={"text": "hi"}, headers={**GOOD, **_ip(5)})
    assert r.status_code == 200
    assert r.json() == {"answer": "answered:hi", "attachments": []}


def test_write_line_still_prints_when_no_session(capsys):
    ui.write_line("→ local only")
    captured = capsys.readouterr()
    assert "→ local only" in captured.err


# ---------------------------------------------------------------------
# Threadpool-starvation fix: /ask/stream's generator used to sit inside a
# single blocking `next()` call for as long as nothing happened — up to the
# full 45-minute tail — which pins one of FastAPI's limited worker-pool
# threads (anyio's default capacity is 40, shared by EVERY sync endpoint,
# including GET /conversations and GET /tasks) for that whole time. That's
# what produced "hangs conversation listing while a background task
# streams". The fix makes the generator yield a heartbeat comment on every
# idle poll (~1s) instead of looping silently, so the thread — and the
# anyio capacity token with it — is released back to the pool between polls.
#
# `StreamingResponse.body_iterator` wraps a sync generator via
# `iterate_in_threadpool`, so it must be driven with `async for` inside a
# real event loop (not TestClient's `.stream()`, which just collects
# everything at once and can't observe timing/interleaving).
# ---------------------------------------------------------------------


def test_ask_stream_heartbeats_while_the_turn_is_still_running(client, monkeypatch):
    """A slow (but not yet finished) turn must not sit in one silent,
    thread-pinning next() call — it should heartbeat at least once before
    the answer arrives."""
    c, srv = client

    def slow_run(text, **kw):
        time.sleep(1.3)  # crosses at least one 1.0s poll boundary
        return "done"

    monkeypatch.setattr(srv, "core_run", slow_run)

    async def drive():
        resp = srv.ask_stream(srv.AskRequest(text="hi"))
        chunks = []
        start = time.monotonic()
        async for chunk in resp.body_iterator:
            chunks.append(chunk)
            if '"type": "answer"' in chunk:
                break
        return chunks, time.monotonic() - start

    chunks, elapsed = asyncio.run(drive())
    assert elapsed >= 1.0
    heartbeats = [ch for ch in chunks if ch == srv._SSE_COMMENT]
    assert heartbeats, "expected at least one heartbeat before the slow turn's answer arrived"


def test_ask_stream_heartbeats_during_the_post_answer_task_tail(client, monkeypatch):
    """The tail loop (waiting on a background task this request spawned)
    must also heartbeat rather than block silently for the whole tail."""
    c, srv = client
    monkeypatch.setattr(srv, "core_run", lambda text, **kw: "quick answer")

    start = time.monotonic()

    def fake_tasks_done(session):
        # Stay "not done" for slightly over one poll interval, then finish.
        return time.monotonic() - start > 1.3

    monkeypatch.setattr(srv, "_stream_tasks_done", fake_tasks_done)

    async def drive():
        resp = srv.ask_stream(srv.AskRequest(text="hi"))
        chunks = []
        async for chunk in resp.body_iterator:
            chunks.append(chunk)
        return chunks

    chunks = asyncio.run(drive())
    heartbeats = [ch for ch in chunks if ch == srv._SSE_COMMENT]
    assert heartbeats, "expected heartbeat(s) during the post-answer background-task tail"
    # And the stream still terminates cleanly once the task finishes.
    assert any('"type": "done"' in ch for ch in chunks)


def test_startup_raises_the_shared_threadpool_capacity(client, monkeypatch):
    """Defense in depth alongside the heartbeat fix: the process-wide anyio
    worker-thread capacity (default 40, shared by every sync endpoint) is
    raised well above what a personal-scale server needs, so a handful of
    concurrent long-lived SSE streams can't starve ordinary requests even
    before the heartbeat fix's fairness kicks in."""
    c, srv = client
    monkeypatch.setattr(srv.deploy_queue, "start_watcher", lambda: None)
    monkeypatch.setattr(srv.deploy_queue, "startup_recovery", lambda: "none")

    async def check():
        await srv._startup()
        import anyio.to_thread

        return anyio.to_thread.current_default_thread_limiter().total_tokens

    tokens = asyncio.run(check())
    assert tokens == srv._THREAD_POOL_CAPACITY
    assert srv._THREAD_POOL_CAPACITY > 40  # meaningfully above anyio's own default


def test_ask_stream_leaves_a_task_an_earlier_message_started(client, monkeypatch):
    """A message sent while an earlier message's helper runs (in the same
    conversation) must not carry that helper's events: the app then showed its
    result under both messages."""
    from orchestrator.tasks import runner as task_runner
    from orchestrator.tasks.registry import TaskStatus

    c, srv = client
    conv = "conv-redirect-test"
    earlier = task_runner.registry().create("earlier build", "build v3", conversation_id=conv)
    try:
        def fake_run(text, **kw):
            task_runner._emit("done", earlier)
            return "sent through"

        monkeypatch.setattr(srv, "core_run", fake_run)
        with c.stream("POST", "/ask/stream", json={"text": "redirect it", "conversation_id": conv},
                      headers={**GOOD, **_ip(9)}) as resp:
            body = "".join(resp.iter_text())
        events = _parse_sse(body)
        assert not [e for e in events if e.get("type") == "task"], events
    finally:
        task_runner.registry().update(earlier.id, status=TaskStatus.DONE, result="cleanup")


def test_a_finished_turns_stream_never_gets_the_next_persons_lines():
    """A stream stays open after its thread ends and the system reuses thread
    numbers: matching on the number alone sent one person's activity to another."""
    import threading

    from orchestrator import activity

    with activity.session() as old:
        t = threading.Thread(target=lambda: setattr(old, "thread_id", threading.get_ident()))
        t.start(); t.join()
        leaked = []

        def later_turn():
            # Whatever number this thread was given, pretend it is the old one.
            old._thread._ident = threading.get_ident()
            leaked.append(old.wants(None))
        t2 = threading.Thread(target=later_turn); t2.start(); t2.join()
        assert leaked == [False]
        with activity.session() as mine:
            tok = activity.bind_current(mine)
            try:
                assert mine.wants(None) and not old.wants(None)
            finally:
                activity.reset_current(tok)
