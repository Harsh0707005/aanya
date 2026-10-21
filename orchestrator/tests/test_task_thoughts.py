"""Tests for thought injection (hint mode): per-task inbox, drain into the
worker loop, undelivered-on-finished recording, and send_thought plumbing.
"""

import os
import threading
import time
from collections import Counter

import pytest

from orchestrator.providers.base import Message, Response
from orchestrator.tasks import progress as task_progress
from orchestrator.tasks import runner
from orchestrator.tasks.registry import TaskRegistry, TaskStatus


@pytest.fixture(autouse=True)
def _skip_review(monkeypatch):
    """These test task lifecycle/activity/thoughts, not the reviewer. Every task
    now ends with a review pass; neutralize it so it can't make a real provider
    call or alter the result here."""
    monkeypatch.setattr("orchestrator.tasks.review.review", lambda req, res: ("ok", "", ""))

@pytest.fixture(autouse=True)
def _isolated_task_registry(monkeypatch):
    """runner._registry is a module-level singleton shared by the whole
    process. Swap in a fresh one so these tests don't leak tasks into
    unrelated suites (same pattern as test_task_progress.py)."""
    monkeypatch.setattr(runner, "_registry", TaskRegistry())
    yield
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return
    try:
        import psycopg

        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM tasks WHERE pid = %s", (os.getpid(),))
            conn.commit()
    except Exception:
        pass


def _wait_for_terminal(task, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if task.is_terminal():
            return True
        time.sleep(0.01)
    return False


def _wait_for_event(events, kind, timeout=2.0):
    """Status flips to terminal BEFORE the completion event is emitted —
    wait for the event itself so we don't race the sink."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if any(k == kind for k, _ in events):
            return True
        time.sleep(0.01)
    return False


# ---------------- registry: post / drain / summary ----------------


def test_post_and_drain_fifo_with_activity():
    reg = TaskRegistry()
    task = reg.create(title="t", request="r")
    assert reg.post_thought(task.id, "first") == {"found": True, "terminal": False}
    assert reg.post_thought(task.id, "second") == {"found": True, "terminal": False}
    assert task.summary()["thoughts"]["pending"] == 2

    drained = reg.drain_thoughts(task.id)
    assert drained == ["first", "second"]
    assert reg.drain_thoughts(task.id) == []
    assert task.summary()["thoughts"]["pending"] == 0

    messages = [a["message"] for a in task.activity]
    assert any("delivered your thought: first" in m for m in messages)
    assert any("delivered your thought: second" in m for m in messages)


def test_post_thought_unknown_id():
    reg = TaskRegistry()
    assert reg.post_thought("t999", "hello") == {"found": False}


def test_post_thought_to_done_task_stays_undelivered():
    reg = TaskRegistry()
    task = reg.create(title="t", request="r")
    reg.update(task.id, status=TaskStatus.DONE, finished_at=time.time(), result="ok")
    assert reg.post_thought(task.id, "too late") == {"found": True, "terminal": True}
    assert reg.drain_thoughts(task.id) == []
    s = task.summary()
    assert s["thoughts"]["pending"] == 0
    assert s["thoughts"]["undelivered"] == 1
    assert any(not e["delivered"] for e in task.inbox)


def test_post_drain_thread_safe():
    reg = TaskRegistry()
    task = reg.create(title="t", request="r")
    posted: list[str] = []
    lock = threading.Lock()
    n_posters = 4
    per_poster = 25

    def poster(prefix: str) -> None:
        for i in range(per_poster):
            text = f"{prefix}-{i}"
            reg.post_thought(task.id, text)
            with lock:
                posted.append(text)

    delivered: list[str] = []
    stop = threading.Event()

    def drainer() -> None:
        while not stop.is_set() or any(not e["delivered"] for e in task.inbox):
            got = reg.drain_thoughts(task.id)
            if got:
                delivered.extend(got)
            else:
                time.sleep(0.001)

    threads = [threading.Thread(target=poster, args=(f"p{p}",)) for p in range(n_posters)]
    drain_thread = threading.Thread(target=drainer)
    drain_thread.start()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Let the drainer catch anything still pending, then stop.
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if len(delivered) >= n_posters * per_poster:
            break
        time.sleep(0.01)
    stop.set()
    drain_thread.join(timeout=2.0)
    # Final sweep in case anything landed after the last drain loop check.
    delivered.extend(reg.drain_thoughts(task.id))

    assert Counter(delivered) == Counter(posted)
    assert len(delivered) == n_posters * per_poster


# ---------------- worker plumbing via runner._run_task ----------------


def test_worker_thought_source_drains_mid_run(monkeypatch):
    """A fake core.run that posts a thought mid-flight (using the current
    task id from the progress ContextVar) then calls thought_source must
    see that text delivered exactly once."""
    seen = {}

    def fake_core_run(
        request,
        voice=True,
        source=None,
        cancel_event=None,
        thought_source=None,
        exclude_tools=None,
        on_tool_start=None,
        on_tool_result=None,
    ):
        tid = task_progress.current_task_id()
        seen["task_id"] = tid
        assert thought_source is not None
        runner.registry().post_thought(tid, "turn left at the fork")
        drained = thought_source()
        seen["drained"] = drained
        runner.registry().add_activity(tid, "got your note, adjusting plan")
        return "final answer"

    monkeypatch.setattr("orchestrator.core.run", fake_core_run)

    events = []
    runner.set_event_sink(lambda kind, task, detail="": events.append((kind, detail)))
    try:
        task = runner.dispatch(title="probe", request="do the thing", voice=True)
        assert _wait_for_terminal(task)
        assert _wait_for_event(events, "done")
        assert task.status == TaskStatus.DONE
        assert seen["task_id"] == task.id
        assert seen["drained"] == ["turn left at the fork"]

        messages = [a["message"] for a in task.activity]
        assert any("delivered your thought: turn left at the fork" in m for m in messages)
        assert any("got your note, adjusting plan" in m for m in messages)

        # No undelivered thoughts → done event detail stays empty.
        assert ("done", "") in events
    finally:
        runner.set_event_sink(runner._default_sink)


def test_undelivered_thoughts_surface_on_done_event(monkeypatch):
    """A thought posted after the worker has already finished its last turn
    (inbox never drained) must land on the done event detail and stay
    undelivered in summary()."""

    def fake_core_run(
        request,
        voice=True,
        source=None,
        cancel_event=None,
        thought_source=None,
        exclude_tools=None,
        on_tool_start=None,
        on_tool_result=None,
    ):
        # Post but deliberately do NOT drain — simulates a thought arriving
        # after the final answer turn has already begun.
        tid = task_progress.current_task_id()
        runner.registry().post_thought(tid, "also check the logs")
        return "done without draining"

    monkeypatch.setattr("orchestrator.core.run", fake_core_run)

    events = []
    runner.set_event_sink(lambda kind, task, detail="": events.append((kind, detail)))
    try:
        task = runner.dispatch(title="late", request="x", voice=True)
        assert _wait_for_terminal(task)
        assert _wait_for_event(events, "done")
        assert task.status == TaskStatus.DONE
        assert task.summary()["thoughts"]["undelivered"] == 1
        done_details = [d for k, d in events if k == "done"]
        assert len(done_details) == 1
        assert "arrived after the task ended" in done_details[0]
        assert "also check the logs" in done_details[0] or "1 thought" in done_details[0]
    finally:
        runner.set_event_sink(runner._default_sink)


# ---------------- injection into model context via _run_loop ----------------


class _FakeProvider:
    def __init__(self):
        self.seen_messages: list[list[Message]] = []

    def complete(self, messages, tools=None, system=None):
        # Snapshot — _run_loop mutates the same list across turns.
        self.seen_messages.append(list(messages))
        return Response(content="final answer", model="fake", tool_calls=[])


def test_run_loop_injects_thoughts_as_user_message(monkeypatch):
    from orchestrator import core

    # Keep the loop hermetic: no real tool schemas / DB / busy marker noise.
    monkeypatch.setattr(core, "_build_tool_list", lambda *a, **k: [])
    monkeypatch.setattr(core, "_status", lambda *a, **k: None)
    monkeypatch.setattr(core, "log_exchange", lambda *a, **k: None)
    monkeypatch.setattr(core, "should_consolidate", lambda: False)
    monkeypatch.setattr(core, "_flush_lessons", lambda *a, **k: None)

    provider = _FakeProvider()
    messages = [Message(role="user", content="original request")]
    result = core._run_loop(
        provider,
        "FakeProvider",
        messages,
        "system",
        "original request",
        "task:t1:test",  # source: a background worker
        False,  # voice
        None,  # on_tool_start
        None,  # on_tool_result
        None,  # cancel_event
        set(),  # excluded
        set(),  # unlocked_tools
        [],  # actions_taken
        [],  # action_records
        "scratch:test",
        {},  # attempts
        thought_source=lambda: ["turn left at the fork"],
    )
    assert result == "final answer"
    assert provider.seen_messages
    contents = [m.content for m in provider.seen_messages[0] if m.role == "user"]
    assert any(
        c.startswith("NOTE(S) DELIVERED MID-TASK") and "turn left at the fork" in c
        for c in contents
    )


def test_foreground_turn_gets_conversational_interjection_wording(monkeypatch):
    """A spoken follow-up during a foreground answer is not a 'task' note."""
    from orchestrator import core

    monkeypatch.setattr(core, "_build_tool_list", lambda *a, **k: [])
    monkeypatch.setattr(core, "_status", lambda *a, **k: None)
    monkeypatch.setattr(core, "log_exchange", lambda *a, **k: None)
    monkeypatch.setattr(core, "should_consolidate", lambda: False)
    monkeypatch.setattr(core, "_flush_lessons", lambda *a, **k: None)
    provider = _FakeProvider()
    core._run_loop(
        provider, "FakeProvider", [Message(role="user", content="check my email")], "system",
        "check my email", "api", True, None, None, None, set(), set(), [], [], "scratch:fg", {},
        thought_source=lambda: ["and the calendar too"],
    )
    contents = [m.content for m in provider.seen_messages[0] if m.role == "user"]
    assert any(c.startswith("The user added this while you were still working") and "calendar" in c for c in contents)
    assert not any("task_progress" in c for c in contents)


def test_run_loop_unchanged_without_thought_source(monkeypatch):
    from orchestrator import core

    monkeypatch.setattr(core, "_build_tool_list", lambda *a, **k: [])
    monkeypatch.setattr(core, "_status", lambda *a, **k: None)
    monkeypatch.setattr(core, "log_exchange", lambda *a, **k: None)
    monkeypatch.setattr(core, "should_consolidate", lambda: False)
    monkeypatch.setattr(core, "_flush_lessons", lambda *a, **k: None)

    provider = _FakeProvider()
    messages = [Message(role="user", content="original request")]
    result = core._run_loop(
        provider,
        "FakeProvider",
        messages,
        "system",
        "original request",
        None,
        False,
        None,
        None,
        None,
        set(),
        set(),
        [],
        [],
        "scratch:test2",
        {},
        thought_source=None,
    )
    assert result == "final answer"
    assert provider.seen_messages
    contents = [m.content for m in provider.seen_messages[0] if m.role == "user"]
    assert contents == ["original request"]
    assert not any(c.startswith("NOTE(S) DELIVERED MID-TASK") for c in contents)


# ---------------- send_thought tool ----------------


def test_send_thought_tool_queues_and_rejects_empty():
    from orchestrator.tools import send_thought as mod

    task = runner.registry().create(title="t", request="r")
    out = mod._send_thought(task.id, "  also verify the disk  ")
    assert "Thought queued" in out
    assert task.summary()["thoughts"]["pending"] == 1

    empty = mod._send_thought(task.id, "   ")
    assert empty.startswith("error:")

    missing = mod._send_thought("t999", "hello")
    assert "no task" in missing

    runner.registry().update(task.id, status=TaskStatus.DONE, finished_at=time.time())
    late = mod._send_thought(task.id, "arrived late")
    assert "already finished" in late
    assert "undelivered" in late
    assert task.summary()["thoughts"]["undelivered"] == 2  # earlier one never drained + late
