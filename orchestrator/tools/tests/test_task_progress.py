"""Tests for the task_progress tool — the worker-callable, MANAGER-VISIBLE
counterpart to task_note. Covers the tool handler directly (same style as
the other tool tests in this directory)."""

import pytest

from orchestrator.tasks import progress as task_progress
from orchestrator.tasks.registry import TaskRegistry
from orchestrator.tasks import runner
from orchestrator.tools.task_progress import _task_progress_tool


@pytest.fixture(autouse=True)
def _isolated_task_registry(monkeypatch):
    """See orchestrator/tests/test_task_progress.py — avoid leaking tasks
    created here into the shared global registry (e.g. test_server.py)."""
    monkeypatch.setattr(runner, "_registry", TaskRegistry())


def test_no_active_task_reports_error():
    task_progress.set_current(None)
    result = _task_progress_tool("doing a thing")
    assert result.startswith("error:")
    assert "no active background task" in result


def test_empty_update_reports_error():
    task_progress.set_current("t1")
    try:
        assert _task_progress_tool("").startswith("error:")
        assert _task_progress_tool("   ").startswith("error:")
    finally:
        task_progress.set_current(None)


def test_posts_to_the_current_task():
    task = runner.registry().create(title="probe", request="r")
    task_progress.set_current(task.id)
    try:
        result = _task_progress_tool("step 2/5: parsed the account list")
        assert "Progress noted" in result
        assert task.summary()["current_step"] == "progress: step 2/5: parsed the account list"  # tagged so the chat shows it as the helper's own words
    finally:
        task_progress.set_current(None)


def test_stale_task_id_reports_error():
    """If the ContextVar points at a task id that no longer exists in the
    registry (shouldn't normally happen, but be defensive), report that
    clearly instead of silently doing nothing."""
    task_progress.set_current("no-such-task-id")
    try:
        result = _task_progress_tool("hello")
        assert result.startswith("error:")
        assert "no longer exists" in result
    finally:
        task_progress.set_current(None)


def test_registered_with_required_update_param():
    from orchestrator.tools.registry import all_schemas

    schema = next(s for s in all_schemas() if s["name"] == "task_progress")
    assert schema["parameters"]["required"] == ["update"]
