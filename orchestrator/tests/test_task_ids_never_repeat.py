"""A new process continues the helper ids above every saved one, so an id
never names two helpers (a restart used to start again at t1, and a new
helper's progress landed on an older message with the same id)."""
from orchestrator.tasks import store
from orchestrator.tasks import registry as _reg_module
import importlib
registry = importlib.import_module("orchestrator.tasks.registry")


def test_counter_starts_above_saved_ids(monkeypatch):
    monkeypatch.setattr(store, "highest_local_number", lambda: 41)
    r = registry.TaskRegistry()
    assert [r.create("a", "b").id, r.create("c", "d").id] == ["t42", "t43"]


def test_counter_starts_at_one_without_a_database(monkeypatch):
    def broken():
        raise RuntimeError("no db")
    monkeypatch.setattr(store, "highest_local_number", broken)
    assert registry.TaskRegistry().create("a", "b").id == "t1"


def test_highest_local_number_reads_saved_ids(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "")
    assert store.highest_local_number() == 0
