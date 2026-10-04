"""Retrieval precision: whole-word entity resolution, hub exclusion from the
graph walk, fixed-anchor scoring with a relative cutoff, and the OR keyword
fallback. Real Postgres (scratch DB), probe rows tagged and deleted."""
from __future__ import annotations

import hashlib
import os
import uuid

import pytest

from orchestrator.memory import consolidate, retrieval, store

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL not set")

_DIM = 1536


def _bucket(w):
    return int(hashlib.md5(w.encode()).hexdigest(), 16) % _DIM


def _fake_embed(text):
    if not text:
        return None
    vec = [0.0] * _DIM
    for w in text.lower().split():
        vec[_bucket(w)] += 1.0
    n = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / n for v in vec]


@pytest.fixture
def fake_embed(monkeypatch):
    monkeypatch.setattr(retrieval, "embed", _fake_embed)
    monkeypatch.setattr(consolidate, "embed", _fake_embed)
    return _fake_embed


@pytest.fixture
def probe():
    tag = f"zq{uuid.uuid4().hex[:8]}"
    mem_ids, ent_ids = [], []
    yield tag, mem_ids, ent_ids
    for mid in mem_ids:
        store.delete_memory(mid)
    conn = store._connect()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM entity_aliases WHERE entity_id = ANY(%s)", (ent_ids,))
        cur.execute("DELETE FROM relations WHERE from_entity_id = ANY(%s) OR to_entity_id = ANY(%s)", (ent_ids, ent_ids))
        cur.execute("DELETE FROM memory_entities WHERE entity_id = ANY(%s)", (ent_ids,))
        cur.execute("DELETE FROM entities WHERE id = ANY(%s)", (ent_ids,))
    conn.commit()
    conn.close()
    store.invalidate_entity_cache()


def _mem(probe, content, type_="project", entities=()):
    tag, mem_ids, _ = probe
    mid = store.insert_memory(type_, content, _fake_embed(content))
    assert mid
    mem_ids.append(mid)
    for eid in entities:
        store.link_memory_entity(mid, eid)
    return mid


def _ent(probe, name, aliases=()):
    _, _, ent_ids = probe
    eid = store.get_or_create_entity(name)
    assert eid
    ent_ids.append(eid)
    for a in aliases:
        store.add_alias(eid, a)
    store.invalidate_entity_cache()
    return eid


# ----------------------------------------------------------------- resolver
def test_resolver_matches_whole_words_not_substrings(probe):
    tag, *_ = probe
    corp = _ent(probe, f"{tag}corp Clinic", aliases=["CC", f"{tag}cc"])
    names = lambda q: [e["name"] for e in store.resolve_entities(q)]
    assert f"{tag}corp Clinic" in names(f"did I apply to {tag}corp clinic")
    assert f"{tag}corp Clinic" in names(f"show {tag}cc results")        # alias, whole word
    assert f"{tag}corp Clinic" not in names("check my account balance")  # 'cc' inside 'account'
    assert f"{tag}corp Clinic" not in names(f"the {tag}corporation")    # prefix is not a match


def test_resolver_ignores_generic_terms_and_short_lowercase_aliases(probe):
    tag, *_ = probe
    eid = _ent(probe, f"{tag} box", aliases=["server", "she", "GTX"])
    names = lambda q: [e["name"] for e in store.resolve_entities(q)]
    assert f"{tag} box" not in names("restart the server please")
    assert f"{tag} box" not in names("she said hi")
    assert f"{tag} box" in names("is the GTX card ok")   # uppercase acronym alias, standalone token
    assert f"{tag} box" in names(f"what is the {tag} box")


def test_resolver_reports_specificity_and_hub(probe, monkeypatch):
    tag, *_ = probe
    big = _ent(probe, f"{tag}hubby")
    small = _ent(probe, f"{tag}hubby project alpha")
    monkeypatch.setattr(store, "_HUB_MEMORY_THRESHOLD", 2)
    for i in range(3):
        _mem(probe, f"{tag}hubby fact number {i}", entities=[big])
    store.invalidate_entity_cache()
    ents = store.resolve_entities(f"status of {tag}hubby project alpha")
    by = {e["name"]: e for e in ents}
    assert by[f"{tag}hubby project alpha"]["specificity"] > by[f"{tag}hubby"]["specificity"]
    assert by[f"{tag}hubby"]["hub"] is True and by[f"{tag}hubby project alpha"]["hub"] is False
    assert ents[0]["name"] == f"{tag}hubby project alpha"  # most specific first


# ----------------------------------------------------------------- ranking
def test_focus_entity_memories_beat_hub_neighbourhood(probe, fake_embed, monkeypatch):
    """The failure that motivated this: a question about one project returned
    the user's generic memories because the project was related to the user
    (a hub with hundreds of memories) and the one-hop walk pulled them all in."""
    tag, *_ = probe
    user = _ent(probe, f"{tag}person")
    proj = _ent(probe, f"{tag}widgetco")
    store.add_relation(proj, user, "owned_by")
    monkeypatch.setattr(store, "_HUB_MEMORY_THRESHOLD", 3)
    for i in range(4):  # recent, 'feedback', generic — everything the old boosts loved
        _mem(probe, f"{tag}person verifies claimed work before trusting it {i}", type_="feedback", entities=[user])
    on_topic = _mem(probe, f"{tag}widgetco status: the rebuild ships next week on the new stack", entities=[proj])
    store.invalidate_entity_cache()
    hits = retrieval.retrieve(f"what's the status of the {tag}widgetco project")
    ids = [h["id"] for h in hits]
    assert ids and ids[0] == on_topic
    assert not any(f"{tag}person verifies" in h["content"] for h in hits)


def test_unrelated_query_returns_nothing_and_cutoff_allows_fewer_than_k(probe, fake_embed):
    tag, *_ = probe
    _mem(probe, f"{tag} the coffee machine descales itself on tuesdays")
    assert retrieval.retrieve(f"{tag} quantum chromodynamics lattice gauge") == []
    one = _mem(probe, f"{tag} reminders must use indian standard time never utc")
    hits = retrieval.retrieve(f"{tag} reminders indian standard time")
    assert [h["id"] for h in hits][:1] == [one]
    assert len(hits) < retrieval._TOP_K_V3


def test_keyword_or_fallback_finds_a_rare_token(probe, fake_embed):
    tag, *_ = probe
    rare = _mem(probe, f"{tag} the orderlyzz production droplet is reachable over the vpn tunnel")
    _mem(probe, f"{tag} unrelated note about cooking pasta")
    rows = store.keyword_search_any(f"what is the current state of the {tag} orderlyzz deployment")
    assert rare in {r["id"] for r in rows}


def test_hub_only_query_still_uses_the_hubs_own_memories(probe, fake_embed, monkeypatch):
    tag, *_ = probe
    hub = _ent(probe, f"{tag}selfhub")
    monkeypatch.setattr(store, "_HUB_MEMORY_THRESHOLD", 2)
    want = _mem(probe, f"{tag}selfhub prefers commit messages in the imperative mood", entities=[hub])
    for i in range(3):
        _mem(probe, f"{tag}selfhub other fact {i}", entities=[hub])
    store.invalidate_entity_cache()
    seeds = store.resolve_entities(f"how does {tag}selfhub like commit messages")
    assert seeds and seeds[0]["hub"]
    hits = retrieval.retrieve(f"how does {tag}selfhub like commit messages imperative mood", seed_entities=seeds)
    assert hits and hits[0]["id"] == want


def test_relevant_memories_shows_one_summary_for_the_focus_entity(probe, fake_embed):
    tag, *_ = probe
    a = _ent(probe, f"{tag}acme labs")
    store.update_entity_summary(a, f"{tag}acme labs is a research company making widgets")
    other = _ent(probe, f"{tag}unrelated co")
    store.update_entity_summary(other, "an unrelated company")
    _mem(probe, f"{tag}acme labs shipped widget two last month", entities=[a])
    store.invalidate_entity_cache()
    block = retrieval.relevant_memories(f"what is new at {tag}acme labs")
    assert f"{tag}acme labs is a research company" in block
    assert "unrelated company" not in block


# ----------------------------------------------------------------- LLM relevance filter
class _R:
    def __init__(self, text): self.content = text


def _hits(n):
    return [{"id": i, "content": f"memory number {i} about things"} for i in range(1, n + 1)]


def test_llm_filter_keeps_chosen_in_model_order(monkeypatch):
    class P:
        def complete(self, messages, tools=None, system=None):
            assert "Request: q" in messages[0].content
            return _R("Keeping these: [3, 1]")
    monkeypatch.setattr(retrieval, "_rerank_provider", lambda: P())
    out = retrieval.llm_filter("q", _hits(4))
    assert [h["id"] for h in out] == [3, 1]


def test_llm_filter_empty_answer_means_nothing_relevant(monkeypatch):
    class P:
        def complete(self, messages, tools=None, system=None): return _R("[]")
    monkeypatch.setattr(retrieval, "_rerank_provider", lambda: P())
    assert retrieval.llm_filter("q", _hits(5)) == []


def test_llm_filter_failures_and_timeouts_leave_hits_unchanged(monkeypatch):
    class Boom:
        def complete(self, *a, **k): raise RuntimeError("down")
    monkeypatch.setattr(retrieval, "_rerank_provider", lambda: Boom())
    hits = _hits(4)
    assert retrieval.llm_filter("q", hits) == hits

    import time as _t
    class Slow:
        def complete(self, *a, **k): _t.sleep(1.0); return _R("[1]")
    monkeypatch.setattr(retrieval, "_rerank_provider", lambda: Slow())
    assert retrieval.llm_filter("q", hits, timeout_s=0.1) == hits

    class Junk:
        def complete(self, *a, **k): return _R("sure thing")
    monkeypatch.setattr(retrieval, "_rerank_provider", lambda: Junk())
    assert retrieval.llm_filter("q", hits) == hits


def test_llm_filter_skips_small_shortlists_and_honours_the_flag(monkeypatch):
    called = []
    class P:
        def complete(self, *a, **k): called.append(1); return _R("[1]")
    monkeypatch.setattr(retrieval, "_rerank_provider", lambda: P())
    assert retrieval.llm_filter("q", _hits(2)) == _hits(2) and not called
    monkeypatch.setenv("AANYA_MEMORY_RERANK", "0")
    assert retrieval.rerank_enabled() is False
    monkeypatch.delenv("AANYA_MEMORY_RERANK")
    assert retrieval.rerank_enabled() is True
