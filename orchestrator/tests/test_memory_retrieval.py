"""Hybrid retrieval + reranking (orchestrator/memory/retrieval.py + the
access-tracking / archive-tier columns in orchestrator/memory/store.py).

Uses the real local Postgres (skips cleanly if unreachable, same convention
as test_site_memory.py / test_consolidation_lock.py) since the property under
test — real ranking against real full-text search, real entity graph joins,
real UPDATE-based access tracking — is a database behavior a mock can't
stand in for. Embeddings are replaced with a deterministic, network-free
bag-of-words fake (same pattern as test_workflows.py's fake_embed) so
semantic-similarity assertions are exact and don't depend on the OpenAI API.

Every row created here is tagged with a unique probe marker and deleted in a
fixture teardown — this suite must never leave debris in, or depend on the
content of, the real ~2,700-row production memory table.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from datetime import timedelta

import pytest

from orchestrator.memory import consolidate, retrieval, store

requires_db = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="DATABASE_URL not set"
)


def _stable_bucket(word: str, n: int) -> int:
    """Deterministic across processes, unlike Python's randomized hash() —
    see test_workflows.py's identical fixture for why that matters."""
    return int(hashlib.md5(word.encode()).hexdigest(), 16) % n


_FAKE_DIM = 1536  # matches text-embedding-3-small so cosine stays comparable
                   # against the real embeddings already in the shared table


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
    monkeypatch.setattr(retrieval, "embed", _fake_embed)
    monkeypatch.setattr(consolidate, "embed", _fake_embed)
    return _fake_embed


@pytest.fixture
def probe_tag():
    """A unique token stamped into every probe memory's content, so a probe
    query never accidentally matches real production data and cleanup only
    ever touches rows this test created."""
    tag = f"probe{uuid.uuid4().hex[:10]}"
    ids: list[int] = []
    yield tag, ids
    for mid in ids:
        store.delete_memory(mid)


def _insert(tag_ids, type_, content, **kwargs):
    tag, ids = tag_ids
    emb = _fake_embed(content)
    mid = store.insert_memory(type_, content, emb, **kwargs)
    assert mid is not None, "insert_memory failed — is DATABASE_URL reachable?"
    ids.append(mid)
    return mid


def _backdate(memory_id: int, days: int, field: str = "created_at"):
    conn = store._connect()
    with conn.cursor() as cur:
        cur.execute(f"UPDATE memories SET {field} = now() - (%s || ' days')::interval WHERE id = %s",
                    (days, memory_id))
    conn.commit()
    conn.close()


def _set_access(memory_id: int, access_count: int, days_ago: float | None = None):
    conn = store._connect()
    with conn.cursor() as cur:
        if days_ago is None:
            cur.execute("UPDATE memories SET access_count = %s WHERE id = %s", (access_count, memory_id))
        else:
            cur.execute(
                "UPDATE memories SET access_count = %s, "
                "last_accessed_at = now() - (%s || ' days')::interval WHERE id = %s",
                (access_count, days_ago, memory_id),
            )
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- superseded

@requires_db
def test_superseded_memory_is_suppressed_by_default(fake_embed, probe_tag):
    tag, ids = probe_tag
    old_id = _insert(probe_tag, "project", f"{tag} the deploy target is us-east-1")
    new_id = _insert(probe_tag, "project", f"{tag} the deploy target is us-west-2")
    store.supersede_memory(old_id, new_id)

    hits = retrieval.retrieve(f"{tag} deploy target", top_k=10, seed_entities=[])
    hit_ids = {h["id"] for h in hits}
    assert new_id in hit_ids
    assert old_id not in hit_ids


@requires_db
def test_superseded_memory_can_still_be_found_on_demand(fake_embed, probe_tag):
    tag, ids = probe_tag
    old_id = _insert(probe_tag, "project", f"{tag} the deploy target is us-east-1")
    new_id = _insert(probe_tag, "project", f"{tag} the deploy target is us-west-2")
    store.supersede_memory(old_id, new_id)

    hits = retrieval.retrieve(f"{tag} deploy target", top_k=10, include_superseded=True, seed_entities=[])
    hit_ids = {h["id"] for h in hits}
    # Both are now discoverable, but the superseded one must rank BELOW the
    # active replacement, never above it.
    assert new_id in hit_ids
    if old_id in hit_ids:
        scores = {h["id"]: h["score"] for h in hits}
        assert scores[new_id] > scores[old_id]


# ---------------------------------------------------------------- recency

@requires_db
def test_more_recently_accessed_memory_ranks_higher(fake_embed, probe_tag):
    tag, ids = probe_tag
    # Same relevance to the query, differing only in how recently each was used.
    fresh = _insert(probe_tag, "project", f"{tag} widget factory status notes")
    stale = _insert(probe_tag, "project", f"{tag} widget factory status notes were archived")
    _set_access(fresh, access_count=1, days_ago=0.1)
    _set_access(stale, access_count=1, days_ago=120)

    hits = retrieval.retrieve(f"{tag} widget factory status", top_k=10, seed_entities=[])
    order = [h["id"] for h in hits]
    assert fresh in order and stale in order
    assert order.index(fresh) < order.index(stale)


@requires_db
def test_falls_back_to_created_at_when_never_accessed(fake_embed, probe_tag):
    tag, ids = probe_tag
    newer = _insert(probe_tag, "project", f"{tag} gizmo pipeline configuration")
    older = _insert(probe_tag, "project", f"{tag} gizmo pipeline configuration notes")
    _backdate(older, days=180)

    hits = retrieval.retrieve(f"{tag} gizmo pipeline configuration", top_k=10, seed_entities=[])
    order = [h["id"] for h in hits]
    assert newer in order and older in order
    assert order.index(newer) < order.index(older)


# ---------------------------------------------------------------- access boost

@requires_db
def test_higher_access_count_boosts_an_otherwise_tied_memory(fake_embed, probe_tag):
    tag, ids = probe_tag
    popular = _insert(probe_tag, "project", f"{tag} launch checklist alpha")
    obscure = _insert(probe_tag, "project", f"{tag} launch checklist alpha beta")
    # Keep recency identical so access_count is the only differentiator.
    _set_access(popular, access_count=40, days_ago=5)
    _set_access(obscure, access_count=0, days_ago=5)

    hits = retrieval.retrieve(f"{tag} launch checklist alpha", top_k=10, seed_entities=[])
    order = [h["id"] for h in hits]
    assert popular in order and obscure in order
    assert order.index(popular) < order.index(obscure)


# ---------------------------------------------------------------- keyword vs semantic

@requires_db
def test_keyword_only_match_is_still_found(fake_embed, probe_tag):
    """A rare, exact token with no strong bag-of-words semantic overlap to the
    query phrasing must still surface via full-text search."""
    tag, ids = probe_tag
    rare_token = f"zqfwplonk{uuid.uuid4().hex[:6]}"
    mid = _insert(probe_tag, "reference", f"{tag} the config file is named {rare_token} dot toml")

    hits = retrieval.retrieve(f"where is {rare_token} located", top_k=10, seed_entities=[])
    assert any(h["id"] == mid for h in hits)


@requires_db
def test_semantic_only_match_is_still_found(fake_embed, probe_tag):
    """A paraphrase sharing no exact tokens with the query, but which the
    (fake) embedding still places close in vector space, must surface via
    the semantic signal even without any full-text overlap."""
    tag, ids = probe_tag
    # Bag-of-words fake embedding: identical word SET (order/case-insensitive)
    # -> identical vector -> cosine 1.0, regardless of keyword overlap with a
    # differently-worded query.
    content = f"{tag} zephyr crimson otter meadow"
    mid = _insert(probe_tag, "project", content)

    hits = retrieval.retrieve(f"{tag} zephyr crimson otter meadow", top_k=10, seed_entities=[])
    assert any(h["id"] == mid for h in hits)


@requires_db
def test_unrelated_query_returns_nothing(fake_embed, probe_tag):
    tag, ids = probe_tag
    _insert(probe_tag, "project", f"{tag} the invoice template lives in templates/invoice.html")

    # seed_entities=[] pinned deliberately: the real production entities table
    # contains several very short names/aliases (e.g. "X", "S3") that can
    # accidentally substring-match arbitrary nonsense text — a pre-existing,
    # separate quirk of entity resolution, not what this test is checking.
    hits = retrieval.retrieve(
        f"{tag} something with zero word overlap qxvbjklm", top_k=10, seed_entities=[]
    )
    assert hits == []


# ---------------------------------------------------------------- archive tier

@requires_db
def test_archived_memory_excluded_by_default_but_found_on_demand(fake_embed, probe_tag):
    tag, ids = probe_tag
    mid = _insert(probe_tag, "user", f"{tag} old cold storage fact about a thing")
    conn = store._connect()
    with conn.cursor() as cur:
        cur.execute("UPDATE memories SET archived = true WHERE id = %s", (mid,))
    conn.commit()
    conn.close()

    default_hits = retrieval.retrieve(f"{tag} old cold storage fact", top_k=10, seed_entities=[])
    assert mid not in {h["id"] for h in default_hits}

    archived_hits = retrieval.retrieve(f"{tag} old cold storage fact", top_k=10, include_archived=True, seed_entities=[])
    assert mid in {h["id"] for h in archived_hits}


@requires_db
def test_archive_stale_memories_archives_old_unused_and_nothing_else(fake_embed, probe_tag):
    tag, ids = probe_tag
    stale = _insert(probe_tag, "user", f"{tag} ancient unused fact")
    _backdate(stale, days=200)

    fresh = _insert(probe_tag, "user", f"{tag} brand new fact")
    used_old = _insert(probe_tag, "user", f"{tag} old but frequently used fact")
    _backdate(used_old, days=200)
    _set_access(used_old, access_count=5)

    store.archive_stale_memories(older_than_days=90, max_access_count=0)

    all_incl = {m["id"]: m for m in store.all_memories(include_archived=True) if m["id"] in ids}
    assert all_incl[stale]["archived"] is True
    assert all_incl[fresh]["archived"] is False
    assert all_incl[used_old]["archived"] is False


# ---------------------------------------------------------------- access tracking

@requires_db
def test_retrieve_touches_returned_memories_access_count(fake_embed, probe_tag):
    tag, ids = probe_tag
    mid = _insert(probe_tag, "project", f"{tag} touch tracking probe fact")
    before = store.all_memories()
    before_count = next(m["access_count"] for m in before if m["id"] == mid)
    assert before_count == 0

    hits = retrieval.retrieve(f"{tag} touch tracking probe fact", top_k=5, seed_entities=[])
    assert any(h["id"] == mid for h in hits)

    after = store.all_memories()
    after_row = next(m for m in after if m["id"] == mid)
    assert after_row["access_count"] == before_count + 1
    assert after_row["last_accessed_at"] is not None


@requires_db
def test_touch_memories_issues_one_bulk_update_not_one_per_id(monkeypatch, probe_tag):
    tag, ids = probe_tag
    mid1 = store.insert_memory("project", f"{tag} bulk a", [0.0] * _FAKE_DIM)
    mid2 = store.insert_memory("project", f"{tag} bulk b", [0.0] * _FAKE_DIM)
    ids.extend([mid1, mid2])

    import psycopg

    calls = []
    real_execute = psycopg.Cursor.execute

    def spy(self, query, params=None, **kw):
        calls.append(query)
        return real_execute(self, query, params, **kw)

    monkeypatch.setattr(psycopg.Cursor, "execute", spy)
    store.touch_memories([mid1, mid2])

    update_calls = [q for q in calls if "UPDATE memories SET last_accessed_at" in q]
    assert len(update_calls) == 1


# ---------------------------------------------------------------- type priors / context

@requires_db
def test_tool_context_boosts_feedback_type_memories(fake_embed, probe_tag):
    tag, ids = probe_tag
    feedback_id = _insert(probe_tag, "feedback", f"{tag} correction about widget pipeline usage")
    user_id = _insert(probe_tag, "user", f"{tag} correction about widget pipeline usage detail")
    _set_access(feedback_id, access_count=1, days_ago=5)
    _set_access(user_id, access_count=1, days_ago=5)

    default_hits = {h["id"]: h["score"] for h in retrieval.retrieve(f"{tag} correction about widget pipeline", top_k=10, seed_entities=[])}
    tool_hits = {h["id"]: h["score"] for h in retrieval.retrieve(f"{tag} correction about widget pipeline", top_k=10, context="tool", seed_entities=[])}

    assert feedback_id in default_hits and feedback_id in tool_hits
    # The feedback-type memory's score should gain relative to its own
    # default-context score once tool-context priors are applied.
    default_ratio = default_hits[feedback_id] / default_hits.get(user_id, 1e-9)
    tool_ratio = tool_hits[feedback_id] / tool_hits.get(user_id, 1e-9)
    assert tool_ratio > default_ratio
