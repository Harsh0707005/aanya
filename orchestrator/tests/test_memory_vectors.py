"""pgvector-backed nearest-neighbour retrieval (store.nearest_memories /
nearest_episodes + the dual-write side tables) and its full-scan fallback.

Same conventions as test_memory_retrieval.py: real local Postgres (skipped
without DATABASE_URL), deterministic bag-of-words fake embeddings, every row
tagged with a unique probe marker and deleted in teardown. The vector-path
tests additionally skip when pgvector is not installed in the test database —
the fallback tests run everywhere, because that is the path the server takes.
"""

from __future__ import annotations

import hashlib
import os
import uuid

import pytest

from orchestrator.memory import consolidate, retrieval, store

requires_db = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="DATABASE_URL not set"
)

_FAKE_DIM = 1536


def _bucket(word: str) -> int:
    return int(hashlib.md5(word.encode()).hexdigest(), 16) % _FAKE_DIM


def _fake_embed(text):
    if not text:
        return None
    vec = [0.0] * _FAKE_DIM
    for w in text.lower().split():
        vec[_bucket(w)] += 1.0
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / norm for v in vec]


@pytest.fixture
def fake_embed(monkeypatch):
    monkeypatch.setattr(retrieval, "embed", _fake_embed)
    monkeypatch.setattr(consolidate, "embed", _fake_embed)
    return _fake_embed


@pytest.fixture
def probe():
    tag = f"vprobe{uuid.uuid4().hex[:10]}"
    mem_ids: list[int] = []
    ep_ids: list[int] = []
    yield tag, mem_ids, ep_ids
    for mid in mem_ids:
        store.delete_memory(mid)
    if ep_ids:
        conn = store._connect()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM episodes WHERE id = ANY(%s)", (ep_ids,))
        conn.commit()
        conn.close()


def _insert(probe_, type_, content, **kw):
    tag, ids, _ = probe_
    mid = store.insert_memory(type_, content, _fake_embed(content), **kw)
    assert mid is not None, "insert_memory failed — is DATABASE_URL reachable?"
    ids.append(mid)
    return mid


def _vector_db() -> bool:
    store._vector_state["available"] = None  # drop the per-process cache
    return store.vector_available()


def _count_vec(table, col, row_id):
    conn = store._connect()
    with conn.cursor() as cur:
        cur.execute(f"SELECT count(*) FROM {table} WHERE {col} = %s", (row_id,))
        n = cur.fetchone()[0]
    conn.close()
    return n


# ------------------------------------------------------------ dual-write

@requires_db
def test_insert_memory_dual_writes_its_vector(fake_embed, probe):
    if not _vector_db():
        pytest.skip("pgvector not installed in this database")
    tag = probe[0]
    mid = _insert(probe, "project", f"{tag} the deploy script lives in deploy/setup.sh")
    assert _count_vec("memory_vectors", "memory_id", mid) == 1


@requires_db
def test_update_memory_rewrites_the_vector_and_delete_cascades(fake_embed, probe):
    if not _vector_db():
        pytest.skip("pgvector not installed in this database")
    tag = probe[0]
    mid = _insert(probe, "project", f"{tag} alpha beta gamma")
    new_text = f"{tag} completely different words here"
    assert store.update_memory(mid, new_text, _fake_embed(new_text))
    near = store.nearest_memories(_fake_embed(new_text), limit=5)
    assert near and near[0]["id"] == mid and near[0]["cosine"] > 0.99
    store.delete_memory(mid)
    probe[1].remove(mid)
    assert _count_vec("memory_vectors", "memory_id", mid) == 0


@requires_db
def test_insert_episode_dual_writes_its_vector(fake_embed, probe):
    if not _vector_db():
        pytest.skip("pgvector not installed in this database")
    tag = probe[0]
    narrative = f"{tag} we fixed the payment webhook after three retries"
    eid = store.insert_episode(f"{tag} payment fix", narrative, "fixed", _fake_embed(narrative), [], None, None)
    assert eid is not None
    probe[2].append(eid)
    assert _count_vec("episode_vectors", "episode_id", eid) == 1
    near = store.nearest_episodes(_fake_embed(narrative), limit=5)
    assert near and near[0]["id"] == eid


# ------------------------------------------------------- nearest_memories

@requires_db
def test_nearest_memories_respects_visibility_filters(fake_embed, probe):
    if not _vector_db():
        pytest.skip("pgvector not installed in this database")
    tag = probe[0]
    text = f"{tag} zebra quokka narwhal"
    live = _insert(probe, "project", text + " one")
    old = _insert(probe, "project", text + " two")
    store.supersede_memory(old, live)
    arch = _insert(probe, "project", text + " three")
    store.archive_memories([arch]) if hasattr(store, "archive_memories") else None
    conn = store._connect()
    with conn.cursor() as cur:
        cur.execute("UPDATE memories SET archived = true WHERE id = %s", (arch,))
    conn.commit(); conn.close()

    ids = [m["id"] for m in store.nearest_memories(_fake_embed(text), limit=10)]
    assert live in ids and old not in ids and arch not in ids
    ids_all = [m["id"] for m in store.nearest_memories(
        _fake_embed(text), limit=10, include_superseded=True, include_archived=True)]
    assert {live, old, arch} <= set(ids_all)


# ------------------------------------------------ vector path == fallback

@requires_db
def test_vector_and_fallback_paths_rank_identically(fake_embed, probe, monkeypatch):
    if not _vector_db():
        pytest.skip("pgvector not installed in this database")
    tag = probe[0]
    seeded = [
        _insert(probe, "project", f"{tag} the staging database runs on port five four three two"),
        _insert(probe, "project", f"{tag} staging database credentials rotate monthly"),
        _insert(probe, "user", f"{tag} harsh prefers terse answers"),
        _insert(probe, "reference", f"{tag} the staging dashboard url is internal"),
        _insert(probe, "feedback", f"{tag} always check the staging database before deploying"),
        _insert(probe, "project", f"{tag} unrelated kitchen recipe for lentil soup"),
    ]
    query = f"{tag} staging database"

    monkeypatch.setattr(store, "vector_available", lambda: False)
    fallback = [h["id"] for h in retrieval.retrieve(query, top_k=10) if h["id"] in seeded]
    monkeypatch.setattr(store, "vector_available", lambda: True)
    vector = [h["id"] for h in retrieval.retrieve(query, top_k=10) if h["id"] in seeded]

    assert fallback, "probe memories should be retrievable"
    assert vector == fallback


@requires_db
def test_vector_path_still_includes_entity_graph_and_keyword_candidates(fake_embed, probe, monkeypatch):
    """A memory the index would never rank (no semantic overlap) must still
    reach the rerank via the keyword signal, exactly as on the full-scan path."""
    if not _vector_db():
        pytest.skip("pgvector not installed in this database")
    tag = probe[0]
    kw_only = _insert(probe, "project", f"xylophone{tag} is the codename of the batch job")
    monkeypatch.setattr(store, "vector_available", lambda: True)
    # the query shares the rare token but the fake embedding of a different
    # sentence shape puts it outside any tight semantic neighbourhood
    hits = [h["id"] for h in retrieval.retrieve(f"what is xylophone{tag}", top_k=10)]
    assert kw_only in hits


# ---------------------------------------------------------------- fallback

@requires_db
def test_fallback_path_works_when_vectors_are_unavailable(fake_embed, probe, monkeypatch):
    tag = probe[0]
    mid = _insert(probe, "project", f"{tag} the api gateway timeout is thirty seconds")
    monkeypatch.setattr(store, "vector_available", lambda: False)
    called = {"nearest": 0}
    real_nearest = store.nearest_memories

    def spy(*a, **k):
        called["nearest"] += 1
        return real_nearest(*a, **k)

    monkeypatch.setattr(store, "nearest_memories", spy)
    hits = [h["id"] for h in retrieval.retrieve(f"{tag} api gateway timeout", top_k=5)]
    assert mid in hits
    assert called["nearest"] == 0, "fallback must not touch the vector path"


def test_vec_literal_rejects_wrong_dimension():
    assert store._vec_literal([0.1] * 3) is None
    assert store._vec_literal(None) is None
    lit = store._vec_literal([0.5] * store._VECTOR_DIM)
    assert lit.startswith("[0.5,") and lit.endswith("]")


def test_vector_available_is_false_without_a_database(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    store._vector_state["available"] = None
    assert store.vector_available() is False
    assert store.nearest_memories([0.1] * store._VECTOR_DIM) == []
    assert store.nearest_episodes([0.1] * store._VECTOR_DIM) == []
    store._vector_state["available"] = None
