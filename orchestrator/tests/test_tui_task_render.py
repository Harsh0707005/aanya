"""TUI history rendering: background-task exchanges must not use the user bubble."""

from __future__ import annotations

import pytest
from textual.containers import Vertical
from textual.widgets import Static

from orchestrator import tui


def test_is_task_source():
    assert tui._is_task_source("task:t1:Check email") is True
    assert tui._is_task_source("task:t2:Fix TUI: input box") is True
    assert tui._is_task_source("manager") is False
    assert tui._is_task_source("tui") is False
    assert tui._is_task_source(None) is False
    assert tui._is_task_source("") is False
    assert tui._is_task_source("schedule:t1:Nightly") is False


def test_task_title_from_source_keeps_colons_in_title():
    assert tui._task_title_from_source("task:t2:Fix TUI: input box") == "Fix TUI: input box"
    assert tui._task_title_from_source("task:t1:Check email") == "Check email"
    assert tui._task_title_from_source("task:t9:") == "background task"
    assert tui._task_title_from_source("task:only") == "background task"


@pytest.mark.anyio
async def test_append_exchange_task_uses_turn_task_not_turn_you():
    app = tui.AanyaTUI()
    async with app.run_test() as pilot:
        app._clear_thread()
        app._append_exchange(
            "Install the GPU driver and verify.",
            "Driver installed; nvidia-smi ok.",
            source="task:t2:Fix TUI: input box",
        )
        await pilot.pause()

        thread = app.query_one("#thread")
        blocks = list(thread.query(".turn-task"))
        assert len(blocks) == 1
        assert isinstance(blocks[0], Vertical)
        assert not list(thread.query(".turn-you"))
        assert not list(thread.query(".turn-aanya"))

        joined = "\n".join(w.render().plain for w in thread.query(Static))
        assert "background task" in joined
        assert "Fix TUI: input box" in joined
        assert "Install the GPU driver" in joined
        assert "Driver installed" in joined


@pytest.mark.anyio
async def test_append_exchange_normal_keeps_user_bubble():
    app = tui.AanyaTUI()
    async with app.run_test() as pilot:
        app._clear_thread()
        app._append_exchange("hello", "hi there", source="manager")
        await pilot.pause()

        thread = app.query_one("#thread")
        assert list(thread.query(".turn-you"))
        assert list(thread.query(".turn-aanya"))
        assert not list(thread.query(".turn-task"))


@pytest.mark.anyio
async def test_load_exchanges_mixes_task_and_user_turns():
    app = tui.AanyaTUI()
    async with app.run_test() as pilot:
        app._load_exchanges(
            [
                {"query": "user said this", "response": "aanya replied", "source": None},
                {
                    "query": "worker instruction",
                    "response": "worker result",
                    "source": "task:t1:Some Title",
                },
            ]
        )
        await pilot.pause()

        thread = app.query_one("#thread")
        assert len(list(thread.query(".turn-you"))) == 1
        assert len(list(thread.query(".turn-aanya"))) == 1
        assert len(list(thread.query(".turn-task"))) == 1
