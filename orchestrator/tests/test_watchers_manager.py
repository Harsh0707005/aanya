"""Tests for the live watcher manager (orchestrator/watchers/manager.py) —
the wake-up path: create/start/stop/remove a watcher instance, and fire an
event through to the task runner. The Postgres store is faked in-memory here
(see test_watchers_store.py for the real DB-backed CRUD tests) so these
stay hermetic and fast.
"""

import threading
import time

import pytest

from orchestrator.watchers import base
from orchestrator.watchers.manager import WatcherManager


class _FakeStore:
    """A minimal in-memory stand-in for orchestrator.watchers.store, with
    the same function signatures the manager actually calls."""

    def __init__(self):
        self.rows = {}
        self._next_id = 1
        self.events = []

    def create_watcher(self, type_name, name, config, instructions=""):
        wid = self._next_id
        self._next_id += 1
        row = {
            "id": wid, "type": type_name, "name": name, "config": dict(config or {}),
            "instructions": instructions or "", "status": "stopped",
            "last_event_at": None, "last_error": None, "created_at": "now",
        }
        self.rows[wid] = row
        return dict(row)

    def get_watcher(self, wid):
        row = self.rows.get(wid)
        return dict(row) if row else None

    def list_watchers(self):
        return [dict(r) for r in self.rows.values()]

    def list_running(self):
        return [dict(r) for r in self.rows.values() if r["status"] == "running"]

    def update_status(self, wid, status, last_error=None):
        if wid not in self.rows:
            return False
        self.rows[wid]["status"] = status
        if last_error is not None:
            self.rows[wid]["last_error"] = last_error
        return True

    def touch_last_event(self, wid):
        if wid in self.rows:
            self.rows[wid]["last_event_at"] = "now"

    def delete_watcher(self, wid):
        return self.rows.pop(wid, None) is not None

    def log_event(self, wid, payload):
        self.events.append((wid, payload))

    def recent_events(self, wid, limit=20):
        return [{"payload": p} for w, p in reversed(self.events) if w == wid][:limit]


@pytest.fixture
def fake_store(monkeypatch):
    fs = _FakeStore()
    monkeypatch.setattr("orchestrator.watchers.manager.store", fs)
    return fs


@pytest.fixture
def slow_type():
    """A watcher type whose _run just waits to be stopped — good enough to
    prove start/stop/status wiring without racing on real events."""

    @base.register_watcher_type("_test_manager_slow")
    class _Slow(base.BaseWatcher):
        config_schema = {"type": "object", "properties": {}, "required": []}

        def _run(self):
            self._stop_event.wait(5)

    yield "_test_manager_slow"
    base._TYPES.pop("_test_manager_slow", None)


@pytest.fixture
def firing_type():
    """A watcher type that emits exactly once, immediately."""

    @base.register_watcher_type("_test_manager_firing")
    class _Firing(base.BaseWatcher):
        config_schema = {"type": "object", "properties": {}, "required": []}

        def _run(self):
            self.emit({"hello": "world"})
            self._stop_event.wait(5)

    yield "_test_manager_firing"
    base._TYPES.pop("_test_manager_firing", None)


def test_create_rejects_unknown_type(fake_store):
    mgr = WatcherManager()
    result = mgr.create("nope_not_a_type", "x", {})
    assert "error" in result
    assert "unknown watcher type" in result["error"]
    assert fake_store.rows == {}


def test_create_validates_config_before_persisting(fake_store):
    @base.register_watcher_type("_test_needs_field")
    class _Needs(base.BaseWatcher):
        config_schema = {"type": "object", "properties": {"x": {}}, "required": ["x"]}

        def _run(self):
            self._stop_event.wait(5)

    try:
        result = WatcherManager().create("_test_needs_field", "x", {})
        assert "error" in result
        assert fake_store.rows == {}
    finally:
        base._TYPES.pop("_test_needs_field", None)


def test_create_runs_preflight_and_aborts_on_failure(fake_store):
    @base.register_watcher_type("_test_preflight_fail")
    class _Fails(base.BaseWatcher):
        @classmethod
        def preflight(cls, config):
            return "preflight refused"

        def _run(self):
            self._stop_event.wait(5)

    try:
        result = WatcherManager().create("_test_preflight_fail", "x", {})
        assert result.get("error") == "preflight refused"
        assert fake_store.rows == {}
    finally:
        base._TYPES.pop("_test_preflight_fail", None)


def test_create_starts_watcher_and_marks_running(fake_store, slow_type):
    mgr = WatcherManager()
    result = mgr.create(slow_type, "my watcher", {})
    assert "watcher" in result
    w = result["watcher"]
    assert w["status"] == "running"
    assert w["alive"] is True
    mgr.stop(w["id"])


def test_stop_marks_stopped_and_kills_thread(fake_store, slow_type):
    mgr = WatcherManager()
    w = mgr.create(slow_type, "stoppable", {})["watcher"]
    assert mgr.status(w["id"])["alive"] is True
    mgr.stop(w["id"])
    st = mgr.status(w["id"])
    assert st["status"] == "stopped"
    assert st["alive"] is False


def test_remove_stops_and_deletes(fake_store, slow_type):
    mgr = WatcherManager()
    w = mgr.create(slow_type, "removable", {})["watcher"]
    mgr.remove(w["id"])
    assert mgr.status(w["id"]) is None
    assert fake_store.rows == {}


def test_start_on_a_stopped_watcher_restarts_it(fake_store, slow_type):
    mgr = WatcherManager()
    w = mgr.create(slow_type, "restartable", {})["watcher"]
    mgr.stop(w["id"])
    assert mgr.status(w["id"])["alive"] is False
    result = mgr.start(w["id"])
    assert result.get("ok") is True
    assert mgr.status(w["id"])["alive"] is True
    mgr.stop(w["id"])


def test_start_unknown_id_errors(fake_store):
    result = WatcherManager().start(999)
    assert "error" in result


def test_resume_all_restarts_previously_running_rows(fake_store, slow_type):
    # Simulate a daemon restart: a row is 'running' in the store but has no
    # live thread in a brand-new manager instance.
    row = fake_store.create_watcher(slow_type, "orphaned", {})
    fake_store.update_status(row["id"], "running")

    mgr = WatcherManager()
    assert mgr.status(row["id"])["alive"] is False
    mgr.resume_all()
    assert mgr.status(row["id"])["alive"] is True
    mgr.stop(row["id"])


def test_on_event_dispatches_to_task_runner_with_watcher_source(fake_store, firing_type, monkeypatch):
    dispatched = []
    monkeypatch.setattr(
        "orchestrator.tasks.runner.dispatch",
        lambda **kwargs: dispatched.append(kwargs),
    )

    mgr = WatcherManager()
    w = mgr.create(firing_type, "fires once", {}, instructions="tell me about it")["watcher"]

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not dispatched:
        time.sleep(0.02)
    mgr.stop(w["id"])

    assert len(dispatched) == 1
    call = dispatched[0]
    assert call["source_kind"] == "watcher"
    assert "fires once" in call["title"]
    assert "hello" in call["request"] and "world" in call["request"]
    assert "tell me about it" in call["request"]
    # The event was persisted too.
    assert fake_store.events and fake_store.events[0][1] == {"hello": "world"}
    assert fake_store.rows[w["id"]]["last_event_at"] is not None


def test_on_event_default_instructions_when_none_given(fake_store, firing_type, monkeypatch):
    dispatched = []
    monkeypatch.setattr("orchestrator.tasks.runner.dispatch", lambda **kwargs: dispatched.append(kwargs))

    mgr = WatcherManager()
    w = mgr.create(firing_type, "fires once no instr", {})["watcher"]
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not dispatched:
        time.sleep(0.02)
    mgr.stop(w["id"])

    assert dispatched
    assert "Handle this autonomously" in dispatched[0]["request"]
