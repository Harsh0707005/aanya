"""Re-teach / extend: record more and MERGE it into the earlier session,
newest teaching winning on overlap, the child row folded away."""
from __future__ import annotations

import os

import pytest

from orchestrator.learn import process, store

_DB = os.environ.get("DATABASE_URL", "")
needs_db = pytest.mark.skipif(not _DB, reason="needs DATABASE_URL")


def test_merge_knowledge_newest_wins_and_unions():
    base = {
        "title": "Use the portal", "summary": "How to log in.", "topic": "portal",
        "sites": [{"host": "portal.edu", "landmarks": [{"kind": "page", "note": "Login at /login"}]}],
        "procedures": [{"title": "Check grades", "steps_text": ["old way"]}],
        "facts": ["grades are under Academics"],
        "saved": {"workflows": [{"id": 1, "title": "Check grades"}], "memory_ids": [10]},
    }
    add = {
        "title": "", "summary": "Also where attendance is.", "topic": "portal",
        "sites": [{"host": "portal.edu", "landmarks": [{"kind": "page", "note": "Attendance at /att"}]}],
        "procedures": [{"title": "Check grades", "steps_text": ["corrected way"]}],  # same title -> newer wins
        "facts": ["attendance is under Academics too"],
        "saved": {"workflows": [{"id": 2, "title": "Check grades"}], "memory_ids": [11]},
    }
    m = process._merge_knowledge(base, add)
    # one site, both landmarks
    assert len(m["sites"]) == 1
    notes = {lm["note"] for lm in m["sites"][0]["landmarks"]}
    assert notes == {"Login at /login", "Attendance at /att"}
    # same-title procedure: the newer (corrected) one kept, not both
    grades = [p for p in m["procedures"] if p["title"] == "Check grades"]
    assert len(grades) == 1 and grades[0]["steps_text"] == ["corrected way"]
    # saved artifacts union (both workflow ids tracked for a later unlearn)
    assert {w["id"] for w in m["saved"]["workflows"]} == {1, 2}
    assert set(m["saved"]["memory_ids"]) == {10, 11}
    assert "Also where attendance is" in m["summary"]
    assert m["title"] == "Use the portal"  # base title preferred over empty


@needs_db
def test_extend_folds_child_into_parent_and_hides_child(monkeypatch):
    parent_id = store.create("portal demo")
    store.update(parent_id, status="learned", knowledge={
        "title": "portal demo", "summary": "login", "sites": [], "apps": [],
        "procedures": [{"title": "Check grades", "steps_text": ["old"]}], "facts": [],
        "saved": {"workflows": [], "memory_ids": []}})
    child_id = store.create("portal demo", extends_session_id=parent_id)

    child_knowledge = {"title": "portal demo", "summary": "and attendance",
                       "sites": [], "apps": [],
                       "procedures": [{"title": "Check attendance", "steps_text": ["new"]}],
                       "facts": [], "saved": {"workflows": [], "memory_ids": []}}
    monkeypatch.setattr(process, "process_session", lambda cid, provider=None: child_knowledge)

    try:
        process.process_extend(parent_id, child_id)
        parent = store.get(parent_id)
        assert parent["status"] == "learned"
        titles = {p["title"] for p in parent["knowledge"]["procedures"]}
        assert titles == {"Check grades", "Check attendance"}  # merged
        assert store.get(child_id) is None  # child row folded away
        # a child is never listed on its own
        listed = {r["id"] for r in store.list_sessions(200)}
        assert child_id not in listed and parent_id in listed
    finally:
        store.delete(parent_id)
        store.delete(child_id)


@needs_db
def test_extend_failure_leaves_the_original_intact(monkeypatch):
    parent_id = store.create("demo")
    original = {"title": "demo", "summary": "s", "sites": [], "apps": [],
                "procedures": [{"title": "A", "steps_text": ["x"]}], "facts": [],
                "saved": {"workflows": [], "memory_ids": []}}
    store.update(parent_id, status="learned", knowledge=original)
    child_id = store.create("demo", extends_session_id=parent_id)
    monkeypatch.setattr(process, "process_session", lambda cid, provider=None: None)  # re-teach failed
    try:
        process.process_extend(parent_id, child_id)
        parent = store.get(parent_id)
        assert parent["status"] == "learned"              # not stuck processing
        assert parent["knowledge"]["procedures"][0]["title"] == "A"  # untouched
        assert parent["error"]                            # but the failure is surfaced
        assert store.get(child_id) is None
    finally:
        store.delete(parent_id)
        store.delete(child_id)
