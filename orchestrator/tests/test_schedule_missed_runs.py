"""A run missed while aanya was closed is skipped, not fired on startup."""
import os
from datetime import timedelta

import pytest

from orchestrator.schedules import spec, store

needs_db = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs DATABASE_URL")


def _claim_until(sid):
    seen = []
    while True:
        job = store.claim_due()
        if job is None:
            return None, seen
        seen.append(job["id"])
        if job["id"] == sid:
            return job, seen


@needs_db
def test_missed_recurring_run_is_skipped_and_moved_forward():
    sid = store.create("missed-recurring", "Do it.", "interval", {"seconds": 1200},
                       spec.local_now() - timedelta(hours=2))
    try:
        job, _ = _claim_until(sid)
        assert job is None
        row = store.get_schedule(sid)
        assert row["enabled"] and row["last_run_at"] is None
        assert row["next_run_at"] > spec.local_now()
    finally:
        store.cancel(sid)


@needs_db
def test_missed_one_off_is_turned_off_without_running():
    sid = store.create("missed-once", "Do it.", "once", {}, spec.local_now() - timedelta(minutes=30))
    try:
        job, _ = _claim_until(sid)
        assert job is None
        row = store.get_schedule(sid)
        assert row["enabled"] is False and row["last_run_at"] is None
    finally:
        store.cancel(sid)


@needs_db
def test_a_run_that_is_only_just_due_still_fires():
    sid = store.create("just-due", "Do it.", "interval", {"seconds": 1200},
                       spec.local_now() - timedelta(seconds=30))
    try:
        job, _ = _claim_until(sid)
        assert job and job["id"] == sid
    finally:
        store.cancel(sid)


@needs_db
def test_grace_zero_restores_catch_up(monkeypatch):
    monkeypatch.setattr(store, "_MISSED_GRACE_SECONDS", 0)
    sid = store.create("catch-up", "Do it.", "interval", {"seconds": 1200},
                       spec.local_now() - timedelta(hours=2))
    try:
        job, _ = _claim_until(sid)
        assert job and job["id"] == sid
    finally:
        store.cancel(sid)
