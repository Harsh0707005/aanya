"""Worker management: API-outage retries, supervisor wake-ups, restart recovery."""

from __future__ import annotations

import os
import threading
import time

import pytest

from orchestrator import core
from orchestrator.providers.base import Response

requires_db = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs DATABASE_URL")


# ------------------------------------------------------------ API outage retry
class APIConnectionError(Exception):
    pass


class BadRequest(Exception):
    status_code = 400


class _Flaky:
    def __init__(self, failures, exc=APIConnectionError("Connection error.")):
        self.failures, self.exc, self.calls = failures, exc, 0

    def complete(self, messages, tools=None, system=None):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.exc
        return Response(content="ok", tool_calls=[], model="m", raw=None)


@pytest.fixture
def fast_delays(monkeypatch):
    monkeypatch.setattr(core, "_RETRY_DELAYS_PATIENT", (0.01,) * 9)
    monkeypatch.setattr(core, "_RETRY_DELAYS_FOREGROUND", (0.01,) * 3)


def test_worker_rides_out_an_outage(fast_delays):
    p = _Flaky(failures=6)  # the 22 "Connection error." failures were single blips
    r = core._complete_with_retry(p, [], None, None, patient=True)
    assert r.content == "ok" and p.calls == 7


def test_foreground_gives_up_sooner(fast_delays):
    p = _Flaky(failures=6)
    with pytest.raises(APIConnectionError):
        core._complete_with_retry(p, [], None, None, patient=False)
    assert p.calls == 4


def test_real_errors_are_not_retried(fast_delays):
    p = _Flaky(failures=1, exc=BadRequest("bad"))
    with pytest.raises(BadRequest):
        core._complete_with_retry(p, [], None, None, patient=True)
    assert p.calls == 1


def test_status_codes_decide_transient():
    class E(Exception):
        def __init__(self, code):
            self.status_code = code

    assert core._is_transient_api_error(E(429)) and core._is_transient_api_error(E(503))
    assert core._is_transient_api_error(E(529))
    assert not core._is_transient_api_error(E(401)) and not core._is_transient_api_error(E(404))
    assert core._is_transient_api_error(TimeoutError())


def test_cancel_stops_the_wait(monkeypatch):
    monkeypatch.setattr(core, "_RETRY_DELAYS_PATIENT", (30,) * 9)
    ev = threading.Event()
    threading.Timer(0.1, ev.set).start()
    t0 = time.time()
    assert core._complete_with_retry(_Flaky(failures=9), [], None, None, ev, patient=True) is None
    assert time.time() - t0 < 5


# ------------------------------------------------------- supervisor wake-ups
class _T:
    def __init__(self, tid, status="running", activity=None, started=None):
        from orchestrator.tasks.registry import TaskStatus

        self.id, self.status = tid, TaskStatus(status)
        self.activity = activity or []
        self.started_at = started or time.time()

    def is_terminal(self):
        return self.status.value in ("done", "failed", "cancelled")


def test_ordinary_tool_calls_do_not_count_as_change():
    from orchestrator.tasks import supervisor as sv

    now = time.time()
    a = _T("t1", activity=[{"ts": now - 5, "message": "using run shell..."}])
    before = sv._signature([a], now)
    a.activity += [{"ts": now, "message": "run shell done — ok"}, {"ts": now, "message": "using browser..."}]
    assert sv._signature([a], now) == before


def test_failures_status_and_silence_do():
    from orchestrator.tasks import supervisor as sv
    from orchestrator.tasks.registry import TaskStatus

    now = time.time()
    a = _T("t1", activity=[{"ts": now - 5, "message": "using run shell..."}])
    base = sv._signature([a], now)
    a.activity.append({"ts": now, "message": "run shell failed — error: boom"})
    assert sv._signature([a], now) != base
    b = _T("t2", activity=[{"ts": now - 5, "message": "x"}])
    s1 = sv._signature([b], now)
    b.status = TaskStatus.DONE
    assert sv._signature([b], now) != s1
    c = _T("t3", activity=[{"ts": now - sv.STALL_AFTER - 5, "message": "x"}])
    assert '"t3", "running", 0.0, true' in sv._signature([c], now)


# ------------------------------------------------------- restart recovery
@pytest.fixture
def fresh_runner(monkeypatch):
    from orchestrator.tasks import runner

    monkeypatch.setattr(runner, "_orphan_sweep_done", False)
    monkeypatch.setattr(runner, "_auto_resume_done", False)
    monkeypatch.setattr(runner, "_swept_rows", [])
    return runner


def _run_recovery(runner, monkeypatch, swept, rows):
    from orchestrator.tasks import store

    monkeypatch.setattr(store, "mark_orphans_interrupted", lambda: swept)
    monkeypatch.setattr(store, "archive_stale_interrupted", lambda: [])
    monkeypatch.setattr(store, "rows_for_auto_resume", lambda ids, h: [r for r in rows if r["id"] in ids])
    dispatched = []

    def fake_dispatch(**kw):
        dispatched.append(kw)
        return type("T", (), {"id": f"t{len(dispatched)}"})()

    monkeypatch.setattr(runner, "dispatch", fake_dispatch)
    monkeypatch.setattr("orchestrator.tools.resume_task.build_resumed_request",
                        lambda row, notes="": f"RESUME {row['title']}")
    return runner.resume_interrupted_after_restart(), dispatched


def test_recent_conversation_work_is_resumed(fresh_runner, monkeypatch):
    monkeypatch.setenv("AANYA_AUTO_RESUME", "1")
    swept = [{"id": 1, "title": "a", "pid": 9, "local_id": "t1"},
             {"id": 2, "title": "b", "pid": 9, "local_id": "t2"},
             {"id": 3, "title": "c", "pid": 9, "local_id": "t3"}]
    rows = [
        {"id": 1, "title": "a", "request": "r", "source": "task:t1:a", "user_id": None, "resumes_so_far": 0},
        {"id": 2, "title": "b", "request": "r", "source": "schedule:t2:b", "user_id": None, "resumes_so_far": 0},
        {"id": 3, "title": "c", "request": "r", "source": "task:t3:c", "user_id": None, "resumes_so_far": 2},
    ]
    started, dispatched = _run_recovery(fresh_runner, monkeypatch, swept, rows)
    assert started == ["t1"]  # schedule skipped, a twice-resumed chain left for a person
    assert dispatched[0]["resumed_from"] == 1 and dispatched[0]["request"] == "RESUME a"


def test_recovery_still_works_if_a_dispatch_swept_first(fresh_runner, monkeypatch):
    monkeypatch.setenv("AANYA_AUTO_RESUME", "1")
    swept = [{"id": 1, "title": "a", "pid": 9, "local_id": "t1"}]
    rows = [{"id": 1, "title": "a", "request": "r", "source": "task:t1:a", "user_id": None, "resumes_so_far": 0}]
    from orchestrator.tasks import store

    monkeypatch.setattr(store, "mark_orphans_interrupted", lambda: swept)
    monkeypatch.setattr(store, "archive_stale_interrupted", lambda: [])
    fresh_runner._sweep_orphans_once()  # a dispatch got there first
    started, _ = _run_recovery(fresh_runner, monkeypatch, [], rows)
    assert started == ["t1"]


def test_recovery_can_be_switched_off(fresh_runner, monkeypatch):
    monkeypatch.setenv("AANYA_AUTO_RESUME", "0")
    swept = [{"id": 1, "title": "a", "pid": 9, "local_id": "t1"}]
    rows = [{"id": 1, "title": "a", "request": "r", "source": "task:t1:a", "user_id": None, "resumes_so_far": 0}]
    started, dispatched = _run_recovery(fresh_runner, monkeypatch, swept, rows)
    assert started == [] and dispatched == []


@requires_db
def test_resume_chain_depth_and_window_from_the_real_table():
    import psycopg

    from orchestrator.tasks import store

    store._connect().close()
    pid = 980_000_000 + os.getpid() % 1_000_000
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as c:
        try:
            a = c.execute("INSERT INTO tasks (pid, local_id, source, title, request, status) "
                          "VALUES (%s,'a','task:a:x','x','r','interrupted') RETURNING id", (pid,)).fetchone()[0]
            b = c.execute("INSERT INTO tasks (pid, local_id, source, title, request, status, resumed_from) "
                          "VALUES (%s,'b','task:b:x','Resume: x','r','interrupted',%s) RETURNING id", (pid, a)).fetchone()[0]
            old = c.execute("INSERT INTO tasks (pid, local_id, source, title, request, status, created_at) "
                            "VALUES (%s,'o','task:o:x','old','r','interrupted', now() - interval '3 days') "
                            "RETURNING id", (pid,)).fetchone()[0]
            got = {r["id"]: r["resumes_so_far"] for r in store.rows_for_auto_resume([a, b, old], 12)}
            assert got == {a: 0, b: 1}
        finally:
            c.execute("DELETE FROM tasks WHERE pid = %s", (pid,))


def test_nothing_is_resumed_unless_asked(fresh_runner, monkeypatch):
    monkeypatch.delenv("AANYA_AUTO_RESUME", raising=False)
    from orchestrator.tasks import store
    monkeypatch.setattr(store, "mark_orphans_interrupted",
                        lambda: [{"id": 1, "title": "a", "pid": 9, "local_id": "t1"}])
    assert fresh_runner.resume_interrupted_after_restart() == []
