"""Unit tests for orchestrator.coding_concurrency."""

from __future__ import annotations

import threading
import time

import pytest

from orchestrator import coding_concurrency as cc


@pytest.fixture(autouse=True)
def _reset_concurrency_state(monkeypatch):
    monkeypatch.delenv("AANYA_CODING_CONCURRENCY", raising=False)
    cc._reset_for_tests()
    yield
    cc._reset_for_tests()


def test_default_limit_is_one():
    assert cc.get_limit() == 1
    assert cc.get_status() == {"limit": 1, "active": 0, "queued": 0}


def test_env_var_sets_initial_limit(monkeypatch):
    monkeypatch.setenv("AANYA_CODING_CONCURRENCY", "4")
    cc._reset_for_tests()
    assert cc.get_limit() == 4


def test_env_var_invalid_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("AANYA_CODING_CONCURRENCY", "nope")
    cc._reset_for_tests()
    assert cc.get_limit() == 1


def test_set_limit_clamps_to_at_least_one():
    assert cc.set_limit(0) == 1
    assert cc.set_limit(-3) == 1
    assert cc.set_limit(5) == 5
    assert cc.get_limit() == 5


def test_acquire_increments_and_releases_active():
    with cc.acquire_coding_slot("cursor_agent", prompt="hi"):
        assert cc.get_status()["active"] == 1
        assert cc.get_status()["queued"] == 0
    assert cc.get_status()["active"] == 0


def test_second_waiter_queues_until_slot_frees():
    cc.set_limit(1)
    entered_second = threading.Event()
    release_first = threading.Event()
    errors: list[BaseException] = []

    def first():
        try:
            with cc.acquire_coding_slot("cursor_agent", prompt="one"):
                # Let the second thread reach the queue, then hold briefly.
                time.sleep(0.15)
                release_first.wait(timeout=2.0)
        except BaseException as exc:  # noqa: BLE001 — collect for assert
            errors.append(exc)

    def second():
        try:
            with cc.acquire_coding_slot("claude_code", prompt="two"):
                entered_second.set()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=first)
    t2 = threading.Thread(target=second)
    t1.start()
    time.sleep(0.05)  # first should hold the only slot
    t2.start()
    # While first holds, second must be queued (or about to be).
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        status = cc.get_status()
        if status["active"] == 1 and status["queued"] >= 1:
            break
        time.sleep(0.02)
    status = cc.get_status()
    assert status["active"] == 1
    assert status["queued"] >= 1
    assert not entered_second.is_set()

    release_first.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    assert entered_second.is_set()
    assert errors == []
    assert cc.get_status() == {"limit": 1, "active": 0, "queued": 0}


def test_raising_limit_wakes_waiters():
    cc.set_limit(1)
    entered = threading.Event()
    hold = threading.Event()
    errors: list[BaseException] = []

    def holder():
        try:
            with cc.acquire_coding_slot("cursor_agent"):
                hold.wait(timeout=3.0)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def waiter():
        try:
            with cc.acquire_coding_slot("claude_code"):
                entered.set()
                hold.wait(timeout=3.0)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t_hold = threading.Thread(target=holder)
    t_wait = threading.Thread(target=waiter)
    t_hold.start()
    time.sleep(0.05)
    t_wait.start()
    time.sleep(0.1)
    assert not entered.is_set()

    cc.set_limit(2)
    assert entered.wait(timeout=2.0)
    hold.set()
    t_hold.join(timeout=2.0)
    t_wait.join(timeout=2.0)
    assert errors == []


def test_cancel_while_queued_raises_without_taking_slot():
    cc.set_limit(1)
    cancel = threading.Event()
    holder_ready = threading.Event()
    waiter_done = threading.Event()
    raised: list[BaseException] = []

    def holder():
        with cc.acquire_coding_slot("cursor_agent"):
            holder_ready.set()
            # Keep the slot until the waiter has been cancelled.
            waiter_done.wait(timeout=3.0)

    def waiter():
        try:
            with cc.acquire_coding_slot("claude_code", cancel_event=cancel):
                raised.append(RuntimeError("should not have acquired"))
        except cc.CodingSlotCancelled as exc:
            raised.append(exc)
        finally:
            waiter_done.set()

    t_hold = threading.Thread(target=holder)
    t_wait = threading.Thread(target=waiter)
    t_hold.start()
    assert holder_ready.wait(timeout=2.0)
    t_wait.start()
    time.sleep(0.15)  # ensure waiter is blocked in the queue
    cancel.set()
    t_wait.join(timeout=2.0)
    t_hold.join(timeout=2.0)

    assert len(raised) == 1
    assert isinstance(raised[0], cc.CodingSlotCancelled)
    assert cc.get_status()["active"] == 0
    assert cc.get_status()["queued"] == 0
