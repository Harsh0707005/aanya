"""Background threads must run as the user whose request started them.

A bare ``threading.Thread`` starts with an empty contextvars context, so any
user-scoped read/write on it falls back to the OWNER (user_scope.
effective_user_id). Each test binds a non-owner id, runs the code path that
spawns a thread, and records what ``current_user_id()`` the thread saw.
"""

from __future__ import annotations

import threading
import time
import uuid

from orchestrator import user_scope


def _wait(cond, timeout: float = 5.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end and not cond():
        time.sleep(0.01)


def test_conversation_title_worker_runs_as_the_caller(monkeypatch):
    from orchestrator import conversations

    seen: list = []
    done = threading.Event()
    monkeypatch.setattr(conversations, "_read_title_source", lambda cid: None)

    def _exchanges(cid):
        seen.append(user_scope.current_user_id())
        done.set()
        return []

    monkeypatch.setattr(conversations, "conversation_exchanges", _exchanges)
    uid = uuid.uuid4()
    cid = f"probe-{uuid.uuid4()}"
    with user_scope.acting_as(uid):
        conversations.maybe_generate_title(cid)
    assert done.wait(5)
    assert seen == [uid]


def test_rerank_filter_thread_runs_as_the_caller(monkeypatch):
    from orchestrator.memory import retrieval

    seen: list = []

    class _Provider:
        def complete(self, **kw):
            seen.append(user_scope.current_user_id())

            class R:
                content = "[1, 2, 3]"

            return R()

    monkeypatch.setattr(retrieval, "_rerank_provider", lambda: _Provider())
    hits = [{"id": i, "content": f"m{i}"} for i in range(1, 6)]
    uid = uuid.uuid4()
    with user_scope.acting_as(uid):
        out = retrieval.llm_filter("q", hits, timeout_s=5)
    assert seen == [uid]
    assert [h["id"] for h in out] == [1, 2, 3]


def test_task_worker_runs_as_the_dispatcher(monkeypatch):
    import orchestrator.core as core
    from orchestrator.tasks import runner
    from orchestrator.tasks.registry import TaskStatus

    seen: list = []

    def _run(query, **kw):
        seen.append(user_scope.current_user_id())
        return "ok"

    monkeypatch.setattr(core, "run", _run)
    monkeypatch.setattr(runner, "_persist", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_emit_terminal", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_emit", lambda *a, **k: None)
    uid = uuid.uuid4()
    with user_scope.acting_as(uid):
        task = runner.dispatch("identity-probe", "say ok")
    _wait(lambda: task.status in (TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED))
    assert seen == [uid]
    assert task.user_id == uid


def test_learn_processing_runs_as_the_uploader(monkeypatch):
    from orchestrator.learn import process

    seen: list = []
    monkeypatch.setattr(process, "process_session", lambda sid: seen.append(user_scope.current_user_id()))
    uid = uuid.uuid4()
    with user_scope.acting_as(uid):
        t = process.start_background(123)
    t.join(5)
    assert seen == [uid]


def test_schedule_precheck_runs_as_the_job_owner(monkeypatch):
    from orchestrator.schedules import runner
    from orchestrator.tools import registry

    seen: list = []
    monkeypatch.setattr("orchestrator.tools.load_tools", lambda: None)
    monkeypatch.setattr(registry, "execute", lambda tool, args: seen.append(user_scope.current_user_id()) or "ok")
    uid = uuid.uuid4()
    out = runner.run_precheck_tool("noop", {}, timeout=5, user_id=uid)
    assert out == "ok"
    assert seen == [uid]
