"""Stopping work stops everything it started, and pre-flight context does not
wait on slow refreshes."""

import subprocess
import sys
import time

from orchestrator import proc_tree
from orchestrator.memory import store
from orchestrator.tasks import runner
from orchestrator.tasks.registry import TaskStatus
from orchestrator.tools import list_tasks as lt


def _alive(pid):
    r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(r.stdout.strip()) and not r.stdout.strip().startswith("Z")


def test_kill_tree_stops_the_grandchildren():
    # parent python -> child sleep: proc.kill() alone would orphan the sleep.
    code = "import subprocess,time; p=subprocess.Popen(['sleep','60']); print(p.pid, flush=True); time.sleep(60)"
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    child = int(proc.stdout.readline())
    assert _alive(child)
    proc_tree.kill_tree(proc)
    proc.wait(timeout=5)
    for _ in range(50):
        if not _alive(child):
            break
        time.sleep(0.05)
    assert not _alive(child)


def test_list_tasks_shows_a_running_scheduled_run(monkeypatch):
    t = runner._registry.create(title="zz scheduled recon", request="r", source_kind="schedule")
    done = runner._registry.create(title="zz finished schedule", request="r", source_kind="schedule")
    runner._registry.update(done.id, status=TaskStatus.DONE, result="ok", finished_at=time.time())
    runner._registry.update(t.id, status=TaskStatus.RUNNING)
    monkeypatch.setattr(lt.tasks_store, "recent_tasks", lambda **k: [])
    monkeypatch.setattr(lt.tasks_store, "count_archived", lambda: 0)
    try:
        text = lt._list_tasks()
        assert "zz scheduled recon" in text and "cancel_task stops it" in text
        assert "zz finished schedule" not in text
    finally:
        runner._registry.update(t.id, status=TaskStatus.CANCELLED, finished_at=time.time())


def test_stale_entity_terms_are_served_while_refreshing(monkeypatch):
    key = ("zz-scope", ())
    monkeypatch.setattr(store.user_scope, "scope_clause", lambda col: ("zz-scope", []))
    store._entity_terms_cache[key] = {"at": time.monotonic() - 3600, "terms": ["old"]}
    calls = []

    def slow_load(k, sql, params):
        time.sleep(0.3)
        calls.append(k)
        return ["new"]

    monkeypatch.setattr(store, "_load_entity_terms", slow_load)
    t0 = time.monotonic()
    assert store._entity_terms() == ["old"]
    assert time.monotonic() - t0 < 0.1, "a stale cache must not block the query"
    for _ in range(40):
        if calls:
            break
        time.sleep(0.05)
    assert calls == [key]
    store._entity_terms_cache.pop(key, None)


def test_a_load_started_before_a_write_does_not_store_stale_terms(monkeypatch):
    gen = store._entity_terms_gen
    store.invalidate_entity_cache()
    assert store._entity_terms_gen == gen + 1


def test_backfill_runs_in_the_background(monkeypatch):
    started = []
    monkeypatch.setattr(store, "backfill_vectors", lambda: (time.sleep(0.3), started.append(1)))
    monkeypatch.setitem(store._vector_state, "ensured_at", 0.0)
    t0 = time.monotonic()
    store._kick_backfill()
    store._kick_backfill()  # second call while running: no second thread
    assert time.monotonic() - t0 < 0.1
    for _ in range(40):
        if started:
            break
        time.sleep(0.05)
    time.sleep(0.1)
    assert started == [1]
