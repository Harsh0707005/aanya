"""The brain restarts the watcher daemon when watchers should be running."""
from orchestrator.tools import watchers as watcher_tool
from orchestrator.watchers import keeper, store


def test_nothing_to_watch_starts_nothing(monkeypatch):
    started = []
    monkeypatch.setattr(store, "list_running", lambda: [])
    monkeypatch.setattr(watcher_tool, "_start_daemon", lambda: started.append(1))
    assert keeper.check_once() == "idle"
    assert started == []


def test_running_watchers_and_no_daemon_starts_it(monkeypatch):
    started = []
    monkeypatch.setattr(store, "list_running", lambda: [{"id": 1}])
    monkeypatch.setattr(watcher_tool, "_daemon_alive", lambda: False)
    monkeypatch.setattr(watcher_tool, "_start_daemon", lambda: started.append(1) or None)
    assert keeper.check_once() == "started"
    assert started == [1]


def test_daemon_already_up_is_left_alone(monkeypatch):
    started = []
    monkeypatch.setattr(store, "list_running", lambda: [{"id": 1}])
    monkeypatch.setattr(watcher_tool, "_daemon_alive", lambda: True)
    monkeypatch.setattr(watcher_tool, "_start_daemon", lambda: started.append(1))
    assert keeper.check_once() == "alive"
    assert started == []


def test_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("AANYA_WATCHER_KEEPER", "0")
    assert keeper._enabled() is False
