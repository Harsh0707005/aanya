"""AANYA_NO_LEARN=1 must keep the exchange/action log (audits need it) but
skip every durable-learning post-step. Used by benchmark runs (GAIA)."""

from __future__ import annotations

import threading

from orchestrator import core
from orchestrator.providers.base import Response


class _Once:
    """Provider that answers with plain text on the first call."""

    def complete(self, messages, tools=None, system=None):
        return Response(content="42", model="fake", tool_calls=[], raw={})


def _run(monkeypatch, no_learn: bool):
    calls = []
    monkeypatch.setattr(core, "load_provider", lambda *a, **k: _Once())
    monkeypatch.setattr(core, "_flush_lessons", lambda attempts: calls.append("lessons"))
    monkeypatch.setattr(core, "should_consolidate", lambda: calls.append("consolidate?") or True)
    monkeypatch.setattr(core, "trigger_background_consolidation", lambda: calls.append("consolidate"))
    monkeypatch.setattr(core, "_looks_like_a_big_task", lambda recs: calls.append("big?") or False)
    logged = []
    from orchestrator import logging_store
    monkeypatch.setattr(core, "log_exchange", lambda *a, **k: logged.append(a) or 1, raising=False)
    if no_learn:
        monkeypatch.setenv("AANYA_NO_LEARN", "1")
    else:
        monkeypatch.delenv("AANYA_NO_LEARN", raising=False)
    out = core.run("what is 6 times 7", source="task:gaia:test", cancel_event=threading.Event())
    return out, calls


def test_no_learn_flag_parsing(monkeypatch):
    monkeypatch.delenv("AANYA_NO_LEARN", raising=False)
    assert core._no_learn() is False
    for v in ("1", "true", "YES"):
        monkeypatch.setenv("AANYA_NO_LEARN", v)
        assert core._no_learn() is True
    monkeypatch.setenv("AANYA_NO_LEARN", "0")
    assert core._no_learn() is False


def test_learning_post_steps_run_by_default(monkeypatch):
    out, calls = _run(monkeypatch, no_learn=False)
    assert out == "42"
    assert "lessons" in calls and "consolidate" in calls


def test_learning_post_steps_skipped_under_no_learn(monkeypatch):
    out, calls = _run(monkeypatch, no_learn=True)
    assert out == "42"
    assert calls == []


def test_no_learn_logs_under_the_ephemeral_prefix(monkeypatch):
    """Other processes consolidate whatever is in `exchanges`, so a no-learn
    run must be recognisable in the table itself, not only in this process."""
    seen = {}
    monkeypatch.setattr(core, "load_provider", lambda *a, **k: _Once())
    monkeypatch.setattr(core, "log_exchange", lambda **kw: seen.update(kw) or None)
    monkeypatch.setenv("AANYA_NO_LEARN", "1")
    core.run("q", source="task:gaia:abc", cancel_event=threading.Event())
    assert seen["source"] == "ephemeral:task:gaia:abc"
    monkeypatch.delenv("AANYA_NO_LEARN")
    core.run("q", source="task:gaia:abc", cancel_event=threading.Event())
    assert seen["source"] == "task:gaia:abc"
    assert core._is_worker_source("ephemeral:task:gaia:abc")  # no conversation replay for it


def test_learning_readers_skip_ephemeral_rows():
    """Structural guard: every query that feeds learning excludes ephemeral: sources."""
    import inspect
    from orchestrator.memory import store
    for fn in (store.recent_work, store.recent_exchanges, store.exchanges_since_marker,
               store.actions_since_mined, store.tool_usage_weights):
        assert "ephemeral:%" in inspect.getsource(fn), fn.__name__
