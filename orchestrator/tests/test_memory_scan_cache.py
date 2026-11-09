"""The no-pgvector retrieval path reads ONE shared matrix per user
(store.scan_nearest_memories / scan_nearest_episodes), not every row per
turn. Real local Postgres; probe rows tagged and deleted in teardown."""

from __future__ import annotations

import hashlib
import os
import threading
import uuid

import numpy as np
import pytest

from orchestrator.memory import consolidate, retrieval, store

requires_db = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL not set")
_DIM = 1536


def _fake_embed(text):
    if not text:
        return None
    vec = [0.0] * _DIM
    for w in text.lower().split():
        vec[int(hashlib.md5(w.encode()).hexdigest(), 16) % _DIM] += 1.0
    n = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / n for v in vec]


@pytest.fixture
def fake_embed(monkeypatch):
    monkeypatch.setattr(retrieval, "embed", _fake_embed)
    monkeypatch.setattr(consolidate, "embed", _fake_embed)
    return _fake_embed


@pytest.fixture
def probe():
    store.invalidate_scan_cache()
    tag = f"scanprobe{uuid.uuid4().hex[:10]}"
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
    store.invalidate_scan_cache()


def _insert(probe_, content, type_="project"):
    tag, ids, _ = probe_
    mid = store.insert_memory(type_, content, _fake_embed(content))
    assert mid is not None
    ids.append(mid)
    return mid


@pytest.fixture
def build_spy(monkeypatch):
    calls = {"n": 0}
    real = store._build_scan_matrix

    def spy(*a, **k):
        calls["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(store, "_build_scan_matrix", spy)
    return calls


@requires_db
def test_scan_ranks_like_cosine_and_returns_row_shape(fake_embed, probe):
    tag = probe[0]
    a = _insert(probe, f"{tag} the staging database runs on port five four three two")
    b = _insert(probe, f"{tag} staging database credentials rotate monthly")
    c = _insert(probe, f"{tag} unrelated kitchen recipe for lentil soup")
    q = _fake_embed(f"{tag} staging database")
    out = [m for m in store.scan_nearest_memories(q, limit=500) if m["id"] in (a, b, c)]
    assert [m["id"] for m in out][:2] == sorted([a, b], key=lambda i: -[m["cosine"] for m in out if m["id"] == i][0])
    assert out[-1]["id"] == c
    first = out[0]
    assert {"id", "type", "content", "embedding", "cosine", "created_at"} <= set(first)
    qv = np.asarray(q, dtype=np.float32)
    ev = np.asarray(first["embedding"], dtype=np.float32)
    assert first["cosine"] == pytest.approx(float(qv @ ev / (np.linalg.norm(qv) * np.linalg.norm(ev))), abs=1e-4)


@requires_db
def test_matrix_is_built_once_and_rebuilt_after_a_write(fake_embed, probe, build_spy):
    tag = probe[0]
    _insert(probe, f"{tag} alpha fact")
    q = _fake_embed(f"{tag} alpha fact")
    store.invalidate_scan_cache()
    build_spy["n"] = 0
    for _ in range(5):
        store.scan_nearest_memories(q, limit=10)
    assert build_spy["n"] == 1, "five turns must share one matrix"
    new = _insert(probe, f"{tag} beta fact just written")
    hits = [m["id"] for m in store.scan_nearest_memories(_fake_embed(f"{tag} beta fact just written"), limit=10)]
    assert new in hits, "a write invalidates the cache so the new row is found"
    assert build_spy["n"] == 2


@requires_db
def test_concurrent_turns_share_one_build(fake_embed, probe, build_spy):
    tag = probe[0]
    mid = _insert(probe, f"{tag} gamma fact")
    q = _fake_embed(f"{tag} gamma fact")
    store.invalidate_scan_cache()
    build_spy["n"] = 0
    results: list = []
    lock = threading.Lock()

    def go():
        r = [m["id"] for m in store.scan_nearest_memories(q, limit=10)]
        with lock:
            results.append(r)

    threads = [threading.Thread(target=go) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert len(results) == 12 and all(mid in r for r in results)
    assert build_spy["n"] == 1


@requires_db
def test_retrieve_without_pgvector_uses_the_scan_not_all_memories(fake_embed, probe, monkeypatch):
    tag = probe[0]
    mid = _insert(probe, f"{tag} the api gateway timeout is thirty seconds")
    monkeypatch.setattr(store, "vector_available", lambda: False)
    seen = {"all": 0, "scan": 0}
    real_all, real_scan = store.all_memories, store.scan_nearest_memories

    def all_spy(*a, **k):
        seen["all"] += 1
        return real_all(*a, **k)

    def scan_spy(*a, **k):
        seen["scan"] += 1
        return real_scan(*a, **k)

    monkeypatch.setattr(store, "all_memories", all_spy)
    monkeypatch.setattr(store, "scan_nearest_memories", scan_spy)
    hits = [h["id"] for h in retrieval.retrieve(f"{tag} api gateway timeout", top_k=5)]
    assert mid in hits
    assert seen == {"all": 0, "scan": 1}


@requires_db
def test_scan_matches_the_pgvector_ranking(fake_embed, probe, monkeypatch):
    store._vector_state["available"] = None
    if not store.vector_available():
        pytest.skip("pgvector not installed in this database")
    tag = probe[0]
    seeded = {
        _insert(probe, f"{tag} the staging database runs on port five four three two"),
        _insert(probe, f"{tag} staging database credentials rotate monthly"),
        _insert(probe, f"{tag} harsh prefers terse answers", "user"),
        _insert(probe, f"{tag} always check the staging database before deploying", "feedback"),
        _insert(probe, f"{tag} unrelated kitchen recipe for lentil soup"),
    }
    q = _fake_embed(f"{tag} staging database")
    via_index = [m["id"] for m in store.nearest_memories(q, limit=400) if m["id"] in seeded]
    via_scan = [m["id"] for m in store.scan_nearest_memories(q, limit=400) if m["id"] in seeded]
    assert via_scan == via_index


@requires_db
def test_episodes_scan_and_fallback_path(fake_embed, probe, monkeypatch):
    tag, _m, ep_ids = probe
    text = f"{tag} we debugged the payment webhook for an hour and found the stale secret"
    eid = store.insert_episode(f"{tag} payment webhook", text, "fixed", _fake_embed(text), [], None, None)
    assert eid is not None
    ep_ids.append(eid)
    near = store.scan_nearest_episodes(_fake_embed(f"{tag} payment webhook secret"), limit=5)
    assert near and near[0]["id"] == eid and "cosine" in near[0]
    monkeypatch.setattr(store, "vector_available", lambda: False)
    seen = {"all": 0}
    real_all = store.all_episodes

    def all_spy(*a, **k):
        seen["all"] += 1
        return real_all(*a, **k)

    monkeypatch.setattr(store, "all_episodes", all_spy)
    eps = retrieval.relevant_episodes(f"{tag} payment webhook secret", top_k=3)
    assert any(e["id"] == eid for e in eps)
    assert seen["all"] == 0, "the fallback no longer reads every episode per turn"


def test_scan_is_empty_without_a_database(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    store.invalidate_scan_cache()
    assert store.scan_nearest_memories([0.1] * _DIM) == []
    assert store.scan_nearest_episodes([0.1] * _DIM) == []
