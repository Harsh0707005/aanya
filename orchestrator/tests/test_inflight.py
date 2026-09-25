"""Unit tests for the per-conversation in-flight ask registry."""

from __future__ import annotations

import threading
import time

import pytest

from orchestrator import inflight


@pytest.fixture(autouse=True)
def _clean_registry():
    inflight.reset_for_tests()
    yield
    inflight.reset_for_tests()


def test_begin_end_toggles_processing():
    assert inflight.is_processing("c1") is False
    inflight.begin("c1")
    assert inflight.is_processing("c1") is True
    inflight.end("c1")
    assert inflight.is_processing("c1") is False


def test_nested_counts_require_matching_ends():
    inflight.begin("c1")
    inflight.begin("c1")
    assert inflight.is_processing("c1") is True
    inflight.end("c1")
    assert inflight.is_processing("c1") is True
    inflight.end("c1")
    assert inflight.is_processing("c1") is False


def test_unset_conversation_id_is_noop():
    inflight.begin(None)
    inflight.begin("")
    assert inflight.is_processing(None) is False
    assert inflight.is_processing("") is False
    inflight.end(None)
    inflight.end("")


def test_keys_are_stringified():
    inflight.begin(42)
    assert inflight.is_processing("42") is True
    assert inflight.is_processing(42) is True
    inflight.end(42)
    assert inflight.is_processing(42) is False


def test_extra_end_does_not_go_negative():
    inflight.end("ghost")
    assert inflight.is_processing("ghost") is False
    inflight.begin("ghost")
    inflight.end("ghost")
    inflight.end("ghost")
    assert inflight.is_processing("ghost") is False


def test_stale_begin_without_end_ages_out(monkeypatch):
    """A leaked begin() must not leave processing=true forever."""
    inflight.begin("leaked")
    assert inflight.is_processing("leaked") is True
    # Pretend the begin happened just past the stale threshold.
    with inflight._lock:
        inflight._started_at["leaked"] = time.monotonic() - (inflight._STALE_AFTER_S + 5)
    assert inflight.is_processing("leaked") is False
    # And the entry is gone so a later begin starts clean.
    assert "leaked" not in inflight._counts
    inflight.begin("leaked")
    assert inflight.is_processing("leaked") is True
    inflight.end("leaked")


def test_concurrent_begin_end_is_consistent():
    n = 50
    barrier = threading.Barrier(n)

    def worker():
        barrier.wait()
        inflight.begin("race")
        time.sleep(0.001)
        inflight.end("race")

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert inflight.is_processing("race") is False
