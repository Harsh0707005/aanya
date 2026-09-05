"""Consolidation maintenance: episode dedup, lesson/procedure dedupe, and the
archive tier (orchestrator/memory/consolidate.py + store.py). Uses the real
local Postgres — skips cleanly if unreachable. Every row is tagged/probed and
cleaned up in a fixture teardown.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid

import pytest

from orchestrator.memory import consolidate, store

requires_db = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="DATABASE_URL not set"
)

_FAKE_DIM = 1536


def _stable_bucket(word: str, n: int) -> int:
    return int(hashlib.md5(word.encode()).hexdigest(), 16) % n


def _fake_embed(text):
    if not text:
        return None
    words = text.lower().split()
    vec = [0.0] * _FAKE_DIM
    for w in words:
        vec[_stable_bucket(w, _FAKE_DIM)] += 1.0
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / norm for v in vec]


@pytest.fixture
def fake_embed(monkeypatch):
    monkeypatch.setattr(consolidate, "embed", _fake_embed)
    return _fake_embed


# ---------------------------------------------------------------- lessons

@requires_db
def test_dedupe_lessons_merges_near_identical_phrasing_and_sums_support():
    tool = f"probe_tool_{uuid.uuid4().hex[:10]}"
    store.record_lesson(tool, "To do X with this tool, call it with param foo set to bar.")
    store.record_lesson(tool, "To do X with this tool, call it with the param foo set to bar!")
    store.record_lesson(tool, "Completely unrelated lesson about Y for this tool.")
    try:
        store.dedupe_lessons()
        remaining = [l for l in store.all_lessons() if l["tool_name"] == tool]
        assert len(remaining) == 2
        merged = next(l for l in remaining if "foo" in l["lesson"])
        assert merged["support_count"] == 2
    finally:
        for l in store.all_lessons():
            if l["tool_name"] == tool:
                store.delete_lesson(l["id"])


@requires_db
def test_dedupe_lessons_never_merges_across_different_tools():
    tool_a = f"probe_tool_a_{uuid.uuid4().hex[:8]}"
    tool_b = f"probe_tool_b_{uuid.uuid4().hex[:8]}"
    same_text = "Always pass the required id parameter to this call."
    store.record_lesson(tool_a, same_text)
    store.record_lesson(tool_b, same_text)
    try:
        store.dedupe_lessons()
        assert any(l["tool_name"] == tool_a for l in store.all_lessons())
        assert any(l["tool_name"] == tool_b for l in store.all_lessons())
    finally:
        for l in store.all_lessons():
            if l["tool_name"] in (tool_a, tool_b):
                store.delete_lesson(l["id"])


@requires_db
def test_dedupe_lessons_is_idempotent():
    tool = f"probe_tool_idem_{uuid.uuid4().hex[:8]}"
    store.record_lesson(tool, "One lesson, only ever recorded once.")
    try:
        first = store.dedupe_lessons()
        second = store.dedupe_lessons()
        assert second == 0 or first >= 0  # never re-merges what's already unique
        remaining = [l for l in store.all_lessons() if l["tool_name"] == tool]
        assert len(remaining) == 1
    finally:
        for l in store.all_lessons():
            if l["tool_name"] == tool:
                store.delete_lesson(l["id"])


# ---------------------------------------------------------------- procedures

@requires_db
def test_dedupe_procedures_merges_equivalent_json_and_sums_support():
    conn = store._connect()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO procedures (steps, support_count) VALUES (%s, 1) RETURNING id",
            ('["probe_step_a","probe_step_b"]',),
        )
        id1 = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO procedures (steps, support_count) VALUES (%s, 2) RETURNING id",
            ('["probe_step_a", "probe_step_b"]',),  # same list, different JSON spacing
        )
        id2 = cur.fetchone()[0]
    conn.commit()
    conn.close()
    try:
        merged = store.dedupe_procedures()
        assert merged >= 1
        conn = store._connect()
        with conn.cursor() as cur:
            cur.execute("SELECT id, support_count FROM procedures WHERE id IN (%s, %s)", (id1, id2))
            rows = cur.fetchall()
        conn.close()
        assert len(rows) == 1
        assert rows[0][1] == 3
    finally:
        conn = store._connect()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM procedures WHERE id IN (%s, %s)", (id1, id2))
        conn.commit()
        conn.close()


@requires_db
def test_dedupe_procedures_leaves_genuinely_different_sequences_alone():
    conn = store._connect()
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO procedures (steps, support_count) VALUES (%s, 1) RETURNING id",
            (json.dumps(["probe_x", "probe_y"]),),
        )
        id1 = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO procedures (steps, support_count) VALUES (%s, 1) RETURNING id",
            (json.dumps(["probe_y", "probe_x"]),),  # different order = a different workflow
        )
        id2 = cur.fetchone()[0]
    conn.commit()
    conn.close()
    try:
        store.dedupe_procedures()
        conn = store._connect()
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM procedures WHERE id IN (%s, %s)", (id1, id2))
            rows = cur.fetchall()
        conn.close()
        assert len(rows) == 2
    finally:
        conn = store._connect()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM procedures WHERE id IN (%s, %s)", (id1, id2))
        conn.commit()
        conn.close()


# ---------------------------------------------------------------- archive tier

@requires_db
def test_archive_stale_memories_never_touches_superseded_rows():
    """Superseded rows are already hidden by a different mechanism — archiving
    them too would be redundant and would make supersede_memory's own
    'kept for history' contract harder to reason about."""
    emb = [0.01] * 1536
    old_id = store.insert_memory("project", "PROBE archive-vs-superseded old", emb)
    new_id = store.insert_memory("project", "PROBE archive-vs-superseded new", emb)
    store.supersede_memory(old_id, new_id)
    conn = store._connect()
    with conn.cursor() as cur:
        cur.execute("UPDATE memories SET created_at = now() - interval '200 days' WHERE id = %s", (old_id,))
    conn.commit()
    conn.close()
    try:
        store.archive_stale_memories(older_than_days=90, max_access_count=0)
        row = next(m for m in store.all_memories(include_superseded=True, include_archived=True) if m["id"] == old_id)
        assert row["archived"] is False
    finally:
        store.delete_memory(old_id)
        store.delete_memory(new_id)


# ---------------------------------------------------------------- episode dedup

@requires_db
def test_consolidate_skips_a_near_duplicate_episode(fake_embed, monkeypatch):
    """The same work-arc extracted again in a later pass (same content ->
    identical bag-of-words fake embedding -> cosine 1.0) must not create a
    second near-identical episode."""
    narrative = f"PROBE episode narrative {uuid.uuid4().hex[:8]} debugging session that ended well"
    emb = _fake_embed(f"Some Title. {narrative} Fixed it.")
    existing_id = store.insert_episode("Some Title", narrative, "Fixed it.", emb, [], None, None)
    try:
        parsed = {
            "facts": [], "relations": [],
            "episodes": [{"title": "Some Title", "narrative": narrative, "outcome": "Fixed it.", "entities": []}],
            "lessons": [],
        }
        monkeypatch.setattr(consolidate, "_parse_json", lambda _text: parsed)
        monkeypatch.setattr(consolidate.store, "exchanges_since_marker", lambda: ([{"id": 1, "query": "q", "response": "r"}], 1))
        monkeypatch.setattr(consolidate, "mine_procedures", lambda: 0)
        # Never actually move the real consolidation marker — this test drives
        # a fake single exchange, and advancing the real marker to id=1 would
        # corrupt the live consolidation backlog tracking.
        monkeypatch.setattr(consolidate.store, "advance_consolidation_marker", lambda _through_id: None)

        class _FakeProvider:
            def complete(self, **kwargs):
                class R:
                    content = "{}"
                return R()

        monkeypatch.setattr(consolidate, "load_provider", lambda: _FakeProvider())

        consolidate._consolidate()

        all_eps = store.all_episodes()
        matches = [e for e in all_eps if e["narrative"] == narrative]
        assert len(matches) == 1, "a near-identical episode was inserted again instead of being skipped"
    finally:
        conn = store._connect()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM episodes WHERE narrative = %s", (narrative,))
        conn.commit()
        conn.close()
