"""Tests for the watcher plugin contract + type registry
(orchestrator/watchers/base.py).

The property under test: a new watcher source is added by dropping one file
into orchestrator/watchers/sources/ and registering itself via
@register_watcher_type — nothing else needs to change (the same auto-
discovery guarantee orchestrator/tools/__init__.py already has for tools).
"""

import threading
import time

import pytest

from orchestrator.watchers import base


def test_register_and_lookup():
    @base.register_watcher_type("_test_type_a")
    class _A(base.BaseWatcher):
        def _run(self):
            pass

    try:
        assert base.get_watcher_type("_test_type_a") is _A
        assert "_test_type_a" in base.all_watcher_types()
        assert _A.type_name == "_test_type_a"
    finally:
        base._TYPES.pop("_test_type_a", None)


def test_unknown_type_returns_none():
    assert base.get_watcher_type("does_not_exist_xyz") is None


def test_load_watcher_sources_discovers_the_three_builtins():
    # Importing the real source modules is exactly what the daemon does at
    # startup — this proves the auto-discovery wiring, not just the
    # decorator in isolation.
    base.load_watcher_sources()
    types = base.all_watcher_types()
    assert "gmail_imap" in types
    assert "browser_dom" in types
    assert "web_page" in types


def test_default_validate_config_checks_required_fields():
    class _Needs(base.BaseWatcher):
        config_schema = {"type": "object", "properties": {"x": {}}, "required": ["x"]}

        def _run(self):
            pass

    assert _Needs.validate_config({}) is not None
    assert "x" in _Needs.validate_config({})
    assert _Needs.validate_config({"x": "present"}) is None


def test_default_preflight_and_normalize_are_noops():
    class _Plain(base.BaseWatcher):
        def _run(self):
            pass

    assert _Plain.preflight({"a": 1}) is None
    assert _Plain.normalize_config({"a": 1}) == {"a": 1}


def test_start_stop_lifecycle_and_emit():
    events = []
    started = threading.Event()

    class _Loopy(base.BaseWatcher):
        def _run(self):
            started.set()
            while not self._stop_event.is_set():
                self.emit({"tick": True})
                if self._stop_event.wait(0.02):
                    break

    inst = _Loopy(1, "test", {}, "", emit=events.append)
    assert not inst.is_alive()
    inst.start()
    assert started.wait(2), "watcher thread never started"
    time.sleep(0.05)
    inst.stop(timeout=2)
    assert not inst.is_alive()
    assert len(events) >= 1
    # start() again after stop() must work (start/stop is not one-shot).
    started.clear()
    inst.start()
    assert started.wait(2)
    inst.stop(timeout=2)


def test_crash_inside_run_is_caught_and_recorded_not_raised():
    class _Boom(base.BaseWatcher):
        def _run(self):
            raise RuntimeError("boom")

    inst = _Boom(2, "boom", {}, "", emit=lambda p: None)
    inst.start()
    inst._thread.join(timeout=2)
    assert inst.last_error is not None
    assert "boom" in inst.last_error


def test_starting_an_already_running_watcher_is_a_noop():
    calls = []

    class _Counted(base.BaseWatcher):
        def _run(self):
            calls.append(1)
            self._stop_event.wait(1)

    inst = _Counted(3, "counted", {}, "", emit=lambda p: None)
    inst.start()
    time.sleep(0.05)
    inst.start()  # should not spawn a second thread
    time.sleep(0.05)
    inst.stop(timeout=2)
    assert calls == [1]
