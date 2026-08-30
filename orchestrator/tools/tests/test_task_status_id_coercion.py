"""task_status / cancel_task must not crash on a numeric task id, and must
resolve the durable task_key form.

Real transcript (2026-08-30): the manager called task_status(task_id=3279)
with an INT — the tool did `(task_id or "").strip()`, and `3279.strip()`
raised `'int' object has no attribute 'strip'`, so the tool failed outright.
Separately, 3279 is the durable task_key (what list_tasks prints as
"was t1 under pid ..."), but task_status only ever tried it as a local id
and reported "no task with id 3279" even when the row existed.
"""

from __future__ import annotations

import orchestrator.tools.task_status as ts
import orchestrator.tools.cancel_task as ct


def test_int_task_id_does_not_crash(monkeypatch):
    monkeypatch.setattr(ts.tasks_store, "get_task", lambda k: None)
    monkeypatch.setattr(ts.tasks_store, "find_by_local_id", lambda i: None)
    out = ts._task_status(3279)  # an int, as the model actually sent
    assert isinstance(out, str) and out.startswith("error: no task with id '3279'")


def test_int_task_id_to_cancel_does_not_crash():
    out = ct._cancel_task(3279)
    assert isinstance(out, str) and "3279" in out


def test_numeric_id_is_resolved_via_the_durable_task_key(monkeypatch):
    row = {
        "id": 3279, "local_id": "t1", "title": "Read Nicolas's messages",
        "status": "done", "result": "the report", "error": None,
    }
    called = {}
    def _fake_get_task(k):
        called["key"] = k
        return row
    monkeypatch.setattr(ts.tasks_store, "get_task", _fake_get_task)
    # find_by_local_id must NOT be what answers a numeric id
    monkeypatch.setattr(ts.tasks_store, "find_by_local_id",
                        lambda i: (_ for _ in ()).throw(AssertionError("should not be reached for a numeric id")))
    out = ts._task_status(3279)
    assert called["key"] == 3279
    assert "task_key=3279" in out and "the report" in out


def test_non_numeric_id_still_uses_local_id_lookup(monkeypatch):
    monkeypatch.setattr(ts.tasks_store, "get_task",
                        lambda k: (_ for _ in ()).throw(AssertionError("get_task should not run for a non-numeric id")))
    monkeypatch.setattr(ts.tasks_store, "find_by_local_id",
                        lambda i: {"id": 7, "local_id": i, "title": "x", "status": "running",
                                   "result": None, "error": None})
    out = ts._task_status("t1")
    assert "t1" in out
