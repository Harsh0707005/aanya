"""Unit tests for orchestrator.coding_concurrency."""

from __future__ import annotations

import threading
import time

import pytest

from orchestrator import coding_concurrency as cc


@pytest.fixture(autouse=True)
def _reset_concurrency_state(monkeypatch):
    monkeypatch.delenv("AANYA_CODING_CONCURRENCY", raising=False)
    # These tests exercise the explicit ceiling; keep live machine load out.
    monkeypatch.setenv("AANYA_CAPACITY", "off")
    from orchestrator import capacity

    capacity._reset_for_tests()
    cc._reset_for_tests()
    yield
    cc._reset_for_tests()
    capacity._reset_for_tests()


def _counts():
    st = cc.get_status()
    return {"limit": st["limit"], "active": st["active"], "queued": st["queued"]}


def test_default_has_no_ceiling():
    assert cc.get_limit() is None
    assert _counts() == {"limit": None, "active": 0, "queued": 0}
    assert cc.get_status()["mode"] == "capacity"


def test_default_starts_many_agents_when_capacity_allows():
    holders = [cc.acquire_coding_slot("cursor_agent") for _ in range(6)]
    for h in holders:
        h.__enter__()
    assert cc.get_status()["active"] == 6
    for h in holders:
        h.__exit__(None, None, None)
    assert cc.get_status()["active"] == 0


def test_env_var_sets_initial_limit(monkeypatch):
    monkeypatch.setenv("AANYA_CODING_CONCURRENCY", "4")
    cc._reset_for_tests()
    assert cc.get_limit() == 4


def test_env_var_invalid_or_zero_means_no_ceiling(monkeypatch):
    monkeypatch.setenv("AANYA_CODING_CONCURRENCY", "nope")
    cc._reset_for_tests()
    assert cc.get_limit() is None
    monkeypatch.setenv("AANYA_CODING_CONCURRENCY", "0")
    cc._reset_for_tests()
    assert cc.get_limit() is None


def test_set_limit_zero_or_negative_removes_the_ceiling():
    assert cc.set_limit(5) == 5
    assert cc.get_limit() == 5
    assert cc.set_limit(0) is None
    assert cc.set_limit(-3) is None
    assert cc.get_limit() is None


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
    assert _counts() == {"limit": 1, "active": 0, "queued": 0}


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


# ------------------------------------------------------- capacity admission


def test_waits_while_capacity_says_no_and_starts_when_it_frees(monkeypatch):
    from orchestrator import capacity

    monkeypatch.delenv("AANYA_CAPACITY", raising=False)
    room = {"ok": False}
    monkeypatch.setattr(
        capacity, "check", lambda kind, running: (room["ok"] or running == 0, "memory low (test)")
    )
    notes: list[str] = []
    entered = threading.Event()
    release = threading.Event()

    def first():
        with cc.acquire_coding_slot("cursor_agent"):
            release.wait(3)

    def second():
        with cc.acquire_coding_slot("claude_code", on_wait=lambda r, w: notes.append(r)):
            entered.set()

    t1 = threading.Thread(target=first)
    t1.start()
    time.sleep(0.05)
    t2 = threading.Thread(target=second)
    t2.start()
    time.sleep(0.3)
    assert not entered.is_set()  # no room: queued, not started
    assert notes == ["memory low (test)"]  # and the wait was reported
    assert cc.get_status()["waiting_because"] == "memory low (test)"
    room["ok"] = True  # load drops; nothing finished, the poll notices
    assert entered.wait(2.0)
    release.set()
    t1.join(2)
    t2.join(2)


def test_first_agent_always_starts_even_when_capacity_says_no(monkeypatch):
    from orchestrator import capacity

    monkeypatch.delenv("AANYA_CAPACITY", raising=False)
    monkeypatch.setattr(capacity, "sample", lambda: capacity.Sample(8, 80.0, 8192, 10))
    with cc.acquire_coding_slot("cursor_agent"):
        assert cc.get_status()["active"] == 1
