"""Two consolidation runs overlapping duplicated the entire batch.

Reported live while explaining how memory works. A consolidation pass that
printed "consolidated 5 exchange(s): 9 memories" had in fact created **70**
rows, because the running voice process spawned its own detached pass over the
same backlog at the same time.

Why the existing dedup could not save it: consolidation snapshots
`store.all_memories()` ONCE, up front, and dedups new facts against that list.
Two concurrent runs each hold their own stale snapshot, so neither ever sees
the rows the other is inserting. Measured afterwards, the duplicate pairs
scored 0.949 and 0.959 cosine — comfortably above the 0.90 dedup threshold —
so a single process would have caught them trivially. The defect was
concurrency, not threshold calibration.

(Separately, and NOT what this file tests: some genuine paraphrases score far
below the threshold — two memories both saying "Harsh prefers Cursor for code
fixes" scored 0.7475 — so no single cosine cutoff can catch semantic
duplication without also merging unrelated facts. That needs a different
mechanism, not a smaller number.)

Uses the real local Postgres: advisory locks are a database primitive and
mutual exclusion between separate connections is the whole property under
test, so a fake proves nothing. Skips cleanly if it isn't reachable.
"""

from __future__ import annotations

import os

import pytest


def _db_available() -> bool:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return False
    try:
        import psycopg

        with psycopg.connect(dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        return True
    except Exception:
        return False


requires_db = pytest.mark.skipif(not _db_available(), reason="DATABASE_URL not usable")


@requires_db
def test_a_second_consolidation_is_locked_out_while_one_runs():
    """The core property: while one holds it, nobody else may consolidate.

    Each consolidation_lock() opens its OWN connection, and Postgres advisory
    locks are per-session — so this is genuinely the cross-process case, not
    merely two calls inside one process sharing a connection.
    """
    from orchestrator.memory import store

    with store.consolidation_lock() as first:
        assert first is True, "the first run must be allowed to proceed"
        with store.consolidation_lock() as second:
            assert second is False, (
                "a second consolidation ran concurrently — this is exactly what "
                "duplicated 5 exchanges into 70 memories"
            )


@requires_db
def test_the_lock_is_released_so_the_next_run_can_proceed():
    """A lock that never releases would silently stop memory forming at all —
    a worse failure than duplicates, and a much quieter one."""
    from orchestrator.memory import store

    with store.consolidation_lock() as first:
        assert first is True
    with store.consolidation_lock() as again:
        assert again is True, "lock was not released when the block exited"


@requires_db
def test_the_lock_releases_even_when_the_run_raises():
    """Consolidation makes an LLM call and touches many tables; if an
    exception could strand the lock, one bad run would block memory formation
    until the process died."""
    from orchestrator.memory import store

    with pytest.raises(RuntimeError):
        with store.consolidation_lock() as got:
            assert got is True
            raise RuntimeError("boom — simulating a failed consolidation")

    with store.consolidation_lock() as again:
        assert again is True, "an exception stranded the advisory lock"


@requires_db
def test_skipped_run_does_not_advance_the_marker(monkeypatch):
    """A locked-out run must be a no-op, NOT a silent data-loss: if it
    advanced the marker without extracting anything, that backlog of
    exchanges would never be consolidated by anyone."""
    from orchestrator.memory import consolidate, store

    advanced = []
    monkeypatch.setattr(
        store, "advance_consolidation_marker", lambda mid: advanced.append(mid)
    )
    # Hold the lock so main() takes the locked-out path.
    with store.consolidation_lock() as held:
        assert held is True
        consolidate.main()

    assert advanced == [], "a skipped consolidation advanced the marker anyway"


def test_main_is_wrapped_in_the_lock():
    """Structural guard: the lock has to be around main()'s real work, not
    merely defined. Cheap enough to run without a database."""
    import inspect

    from orchestrator.memory import consolidate

    src = inspect.getsource(consolidate.main)
    assert "consolidation_lock" in src
    assert "_consolidate()" in src
