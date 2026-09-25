"""Hermetic tests for the multi-worker live/final status digest."""

from __future__ import annotations

from orchestrator.tasks.runner import dispatch_digest


def test_empty():
    assert dispatch_digest([]) == ""
    assert dispatch_digest(None) == ""  # type: ignore[arg-type]


def test_single_done_returns_raw_result():
    assert (
        dispatch_digest(
            [{"id": "t1", "title": "count files", "status": "done", "result": "42"}]
        )
        == "42"
    )


def test_single_failed_returns_error():
    out = dispatch_digest(
        [{"id": "t1", "title": "x", "status": "failed", "error": "boom"}]
    )
    assert out == "Task failed: boom"


def test_progress_while_some_still_running():
    out = dispatch_digest(
        [
            {"id": "t1", "title": "alpha", "status": "done", "result": "ok A"},
            {"id": "t2", "title": "beta", "status": "started"},
            {"id": "t3", "title": "gamma", "status": "queued"},
        ]
    )
    assert "2 running, 1 finished (of 3)." in out
    assert "✓ **alpha** — done: ok A" in out
    assert "… **beta** — started" in out
    assert "… **gamma** — queued" in out


def test_final_consolidates_all_outcomes():
    out = dispatch_digest(
        [
            {"id": "t1", "title": "alpha", "status": "done", "result": "ok A"},
            {"id": "t2", "title": "beta", "status": "failed", "error": "nope"},
            {"id": "t3", "title": "gamma", "status": "cancelled"},
        ]
    )
    assert "**alpha** — done" in out
    assert "ok A" in out
    assert "**beta** — failed: nope" in out
    assert "**gamma** — cancelled" in out
    # Not the progress header
    assert "running," not in out
