"""Hybrid, entity-aware memory retrieval.

Two-stage pipeline, the shape real search systems use once a single scoring
formula stops being enough to trust: (1) cheap candidate generation from
several independent signals, fused by reciprocal-rank fusion (RRF) so no one
signal's raw scale dominates just because it happens to be numerically bigger;
then (2) a feature-weighted rerank of that candidate pool using signals that
only make sense to compare *within* a shortlist (semantic similarity, keyword
match, entity overlap, recency, usage, confidence, type). Everything stays
pure Python/numpy over the ~2-3k rows this project actually has — no pgvector,
no new infrastructure — so it's fast enough to run on every turn.

  1. Entity resolution — if the query names/aliases an entity, pull EVERYTHING
     attached to it plus everything one hop away in the graph (the "connect the
     dots" path), regardless of raw similarity to the vague phrasing.
  2. Semantic — cosine similarity of the query embedding vs. every current
     memory (in Python, numpy).
  3. Keyword — Postgres full-text over memory content (catches exact tokens).
  4. Recency — exponential decay on last_accessed_at (falling back to
     created_at for a memory that's never been retrieved), so a fact touched
     last week outranks one from months ago even at equal semantic score.
  5. Usage — log(1+access_count), so memories that have actually proven useful
     before get a nudge over ones that merely exist.
  6. Confidence & type priors — user-stated facts and corrections/confirmed-
     approaches ("feedback"-type memories, this project's closest analog to a
     durable lesson) outweigh weaker inferences; a caller executing a tool can
     pass context="tool" to lean further into that.

Superseded and archived memories are excluded by default (a caller can pass
include_superseded/include_archived to search history or the cold-storage
tier on demand) and, when explicitly included, are strongly penalized rather
than ranked normally. Everything degrades gracefully: no embeddings key, no
DB, or no entities each just drops that signal.
"""

import math
from datetime import datetime, timezone

import numpy as np

from . import store
from .context_budget import assemble as _assemble_context
from .embeddings import embed

_TOP_K = 6

# The gate that decides whether a memory has genuine relevance at all — NOT
# the pool-relative min-max normalization used for ranking below (min-max over
# a large, always-populated pool always stretches whatever the top item is to
# 1.0, so it can never by itself tell "genuinely related" apart from "merely
# the least-unrelated thing in ~2,700 rows" — measured directly: a totally
# unrelated query like "what is the boiling point of water" surfaced eight
# confident-looking WhatsApp/project memories at combined scores >2.0 before
# this gate existed). A memory only counts as relevant if it clears an
# ABSOLUTE raw-cosine floor, or matched full-text search, or came in via the
# entity graph — reusing this project's own originally-calibrated semantic
# floor (0.3, from the pre-hybrid design) rather than inventing a new number.
# Measured on real data: an unrelated query's best raw cosine tops out
# ~0.12-0.20, while genuinely relevant queries cluster 0.32-0.74+.
_MIN_RAW_COSINE = 0.30

# Stage-1 candidate generation: how many items each ranked list contributes,
# and how many candidates survive RRF fusion into the stage-2 rerank pool.
_CANDIDATE_POOL = 150
_RRF_K = 60  # standard RRF damping constant

# Stage-2 rerank weights (do not need to sum to 1 — they're relative).
_W_SEMANTIC = 1.0
_W_KEYWORD = 0.7
_W_ENTITY = 1.1   # a graph hit is a strong signal of relevance
_W_RECENCY = 0.4
_W_ACCESS = 0.3
_W_CONFIDENCE = 0.35

_RECENCY_HALF_LIFE_DAYS = 21.0  # within the 14-30 day range asked for
_ACCESS_LOG_CAP = 50  # soft normalization cap for log1p(access_count)

_SUPERSEDED_PENALTY = -5.0  # dominates the score when explicitly included
_ARCHIVED_PENALTY = -3.0

# Type priors: which memory TYPES matter more by default, and how that shifts
# when the caller is about to act (context="tool"/"tool_execution") — a
# "feedback" memory (a correction, or an approach confirmed correct) is this
# project's closest analog to a durable lesson, so it leans harder there.
_TYPE_PRIORS = {"user": 1.0, "project": 1.0, "feedback": 1.15, "reference": 0.85}
_TYPE_PRIORS_TOOL_CONTEXT = {"user": 0.9, "project": 1.0, "feedback": 1.35, "reference": 1.0}


def _cosine_scores(query_embedding, memories: dict) -> dict:
    """memory_id -> raw cosine similarity, for memories that have a usable
    embedding. Not normalized — used both as a stable ranking key for stage-1
    candidate generation and as an input to stage-2 normalization."""
    q = np.asarray(query_embedding, dtype=np.float32)
    qn = np.linalg.norm(q)
    if qn == 0:
        return {}
    out = {}
    for m in memories.values():
        emb = m.get("embedding")
        if not emb or len(emb) != q.shape[0]:
            # A dimension mismatch means this row was embedded by a different
            # model (e.g. an embeddings-model migration) — skip rather than
            # crash the whole retrieval call over one incomparable vector.
            continue
        v = np.asarray(emb, dtype=np.float32)
        vn = np.linalg.norm(v)
        if vn == 0:
            continue
        out[m["id"]] = float(np.dot(q, v) / (qn * vn))
    return out


def _normalize(scores: dict) -> dict:
    if not scores:
        return {}
    vals = list(scores.values())
    lo, hi = min(vals), max(vals)
    if hi - lo < 1e-9:
        return {k: 1.0 for k in scores}
    return {k: (v - lo) / (hi - lo) for k, v in scores.items()}


def _rrf_fuse(ranked_lists: list[list[int]], k: int = _RRF_K) -> dict[int, float]:
    """Reciprocal-rank fusion: each list contributes 1/(k + rank) per member
    it ranks, summed across lists. A memory that shows up near the top of
    several independent signals rises even if no single signal's raw score
    would have put it first — and no signal's scale (a cosine in [-1,1] vs. a
    ts_rank that can be arbitrarily small) gets to dominate just by being
    numerically bigger, which a raw weighted sum over raw scores is prone to."""
    scores: dict[int, float] = {}
    for lst in ranked_lists:
        for rank, mid in enumerate(lst):
            scores[mid] = scores.get(mid, 0.0) + 1.0 / (k + rank + 1)
    return scores


def _recency_score(m: dict, half_life_days: float = _RECENCY_HALF_LIFE_DAYS) -> float:
    """Exponential decay on last_accessed_at (or created_at if it's never been
    retrieved) — a memory touched last week scores far higher than one from
    months ago, unlike a flat min-max normalization over created_at alone."""
    ts = m.get("last_accessed_at") or m.get("created_at")
    if ts is None:
        return 0.5
    age_days = (datetime.now(timezone.utc) - ts).total_seconds() / 86400.0
    age_days = max(0.0, age_days)
    return 0.5 ** (age_days / half_life_days)


def _access_score(m: dict, cap: int = _ACCESS_LOG_CAP) -> float:
    """log(1+access_count), soft-normalized against a fixed reference (never
    the pool's own max — that would make a single lightly-used candidate look
    maximally "proven" whenever nothing in the pool has real usage yet)."""
    count = m.get("access_count") or 0
    return min(1.0, math.log1p(max(0, count)) / math.log1p(cap))


def retrieve(
    query: str,
    top_k: int = _TOP_K,
    q_emb: list | None = None,
    seed_entities: list[dict] | None = None,
    include_superseded: bool = False,
    include_archived: bool = False,
    context: str | None = None,
) -> list[dict]:
    """Return the most relevant current memories for `query` as dicts (with a
    'score' and 'entity_ids'), fusing all signals. Empty if the store is
    unavailable/empty.

    `q_emb` and `seed_entities` let a caller that has ALREADY computed them
    hand them in. Embedding is a network round trip (~350ms), so recomputing it
    for the same string is pure latency on the critical path.

    `include_superseded`/`include_archived` opt into history / the cold-
    storage tier for an explicit on-demand search — those rows are still
    strongly penalized in ranking even when included, so they only surface
    ahead of an active memory if nothing else is remotely relevant.

    `context` (e.g. "tool"/"tool_execution") shifts the type priors toward
    corrections/confirmed-approaches ("feedback"-type memories) when the
    caller is about to act rather than just converse.
    """
    if q_emb is None:
        q_emb = embed(query)

    # Two ways to get the semantic candidates. With pgvector present, ask the
    # HNSW index for the top-_CANDIDATE_POOL by cosine — one indexed query
    # instead of shipping every embedding into Python (that full load alone
    # measured 1.8s at ~8k memories, and it grows with every memory). Without
    # it (the server, or before the extension is installed) do exactly what
    # this function always did: load everything and score it here.
    by_id: dict[int, dict] = {}
    cosine: dict[int, float] = {}
    semantic_ranked: list[int] = []
    use_vectors = q_emb is not None and store.vector_available()
    if use_vectors:
        near = store.nearest_memories(
            q_emb, limit=_CANDIDATE_POOL,
            include_superseded=include_superseded, include_archived=include_archived,
        )
        for m in near:
            by_id[m["id"]] = m
            cosine[m["id"]] = m["cosine"]
        semantic_ranked = [m["id"] for m in near]  # already distance-ordered
        if not near:
            # The index answered nothing (transient DB error, or a side table
            # that is empty because backfill hasn't run yet). Never let that
            # silently degrade recall — take the full-scan path for this call.
            use_vectors = False
    if not use_vectors:
        all_mem = store.all_memories(include_superseded=include_superseded, include_archived=include_archived)
        if not all_mem:
            return []
        by_id = {m["id"]: m for m in all_mem}

    # --- signal: entity graph (seeds stage-1 AND is force-included later) ---
    entity_hits: set[int] = set()
    if seed_entities is None:
        seed_entities = store.resolve_entities(query)
    matched_entity_ids = [e["id"] for e in seed_entities]
    if matched_entity_ids:
        _all_ids, graph_mems = store.entity_neighborhood(matched_entity_ids, include_archived=include_archived)
        for m in graph_mems:
            by_id.setdefault(m["id"], m)
            entity_hits.add(m["id"])

    # --- signal: semantic (raw cosine) ---
    if not use_vectors:
        cosine = _cosine_scores(q_emb, by_id) if q_emb is not None else {}
        semantic_ranked = [mid for mid, _ in sorted(cosine.items(), key=lambda kv: kv[1], reverse=True)]

    # --- signal: keyword (already rank-ordered by Postgres) ---
    kw_rows = store.keyword_search(
        query, limit=_CANDIDATE_POOL,
        include_superseded=include_superseded, include_archived=include_archived,
    )
    for m in kw_rows:
        by_id.setdefault(m["id"], m)
    keyword_ranked = [m["id"] for m in kw_rows]
    text_rank_map = {m["id"]: m.get("text_rank", 0.0) for m in kw_rows}
    if use_vectors:
        # Entity-graph / keyword candidates the index didn't rank still carry
        # their FLOAT4[] embedding — score only those few here, so the 0.3
        # relevance gate and the rerank see the same cosine either way.
        missing = {mid: m for mid, m in by_id.items() if mid not in cosine}
        if missing:
            cosine.update(_cosine_scores(q_emb, missing))

    # --- stage 1: RRF-fuse the three ranked lists into a candidate pool ---
    rrf_scores = _rrf_fuse([semantic_ranked[:_CANDIDATE_POOL], keyword_ranked, list(entity_hits)])
    if not rrf_scores and not entity_hits:
        return []
    candidate_ids = {mid for mid, _ in sorted(rrf_scores.items(), key=lambda kv: kv[1], reverse=True)[:_CANDIDATE_POOL]}
    candidate_ids |= entity_hits  # entity hits always survive into the rerank pool

    # --- stage 2: feature-weighted rerank, normalized within the pool ---
    semantic_n = _normalize({mid: cosine.get(mid, 0.0) for mid in candidate_ids})
    keyword_n = _normalize({mid: text_rank_map.get(mid, 0.0) for mid in candidate_ids})
    priors = _TYPE_PRIORS_TOOL_CONTEXT if context in ("tool", "tool_execution") else _TYPE_PRIORS

    scored: dict[int, float] = {}
    for mid in candidate_ids:
        m = by_id[mid]
        is_entity_hit = mid in entity_hits
        is_keyword_hit = mid in text_rank_map
        is_semantic_hit = cosine.get(mid, 0.0) >= _MIN_RAW_COSINE
        if not (is_entity_hit or is_keyword_hit or is_semantic_hit):
            # In the candidate pool via RRF noise only (e.g. it happened to be
            # in the raw top-150 by cosine even though that cosine is nowhere
            # near genuinely related) — no real relevance signal, drop it.
            continue
        relevance = (
            _W_SEMANTIC * semantic_n.get(mid, 0.0)
            + _W_KEYWORD * keyword_n.get(mid, 0.0)
            + _W_ENTITY * (1.0 if is_entity_hit else 0.0)
        )
        boost = (
            _W_RECENCY * _recency_score(m)
            + _W_ACCESS * _access_score(m)
            + _W_CONFIDENCE * float(m.get("confidence") or 0.7)
        )
        s = (relevance + boost) * priors.get(m.get("type"), 1.0)
        if m.get("superseded_by") is not None:
            s += _SUPERSEDED_PENALTY
        if m.get("archived"):
            s += _ARCHIVED_PENALTY
        scored[mid] = s

    ranked = sorted(scored.items(), key=lambda kv: kv[1], reverse=True)
    picked = ranked[:top_k]

    picked_ids = [mid for mid, _ in picked]
    store.touch_memories(picked_ids)
    entity_map = store.entities_for_memories(picked_ids)
    return [{**by_id[mid], "score": sc, "entity_ids": entity_map.get(mid, [])} for mid, sc in picked]


def relevant_episodes(
    query: str,
    seed_entities: list[dict] | None = None,
    top_k: int = 2,
    q_emb: list | None = None,
) -> list[dict]:
    """The most relevant past episodes (stories) for `query`: semantic match on
    the episode embedding, boosted for episodes touching a resolved entity.

    `q_emb` is accepted so the caller can reuse an embedding it already has —
    see `retrieve`.
    """
    if q_emb is None:
        q_emb = embed(query)
    seed_ids = {e["id"] for e in (seed_entities or [])}
    entity_ep_rows = store.episodes_for_entities(list(seed_ids)) if seed_ids else []
    entity_eps = {e["id"] for e in entity_ep_rows}

    # Same split as retrieve(): indexed top-N when pgvector is present (plus
    # the entity-linked episodes, which are force-considered), full scan
    # otherwise. 20 nearest is far more than the 0.35 floor ever admits.
    if q_emb is not None and store.vector_available():
        near = store.nearest_episodes(q_emb, limit=20)
        episodes = {ep["id"]: ep for ep in near}
        for ep in entity_ep_rows:
            episodes.setdefault(ep["id"], ep)
        episodes = list(episodes.values())
    else:
        episodes = store.all_episodes()
    if not episodes:
        return []

    scored = []
    q = np.asarray(q_emb, dtype=np.float32) if q_emb is not None else None
    qn = np.linalg.norm(q) if q is not None else 0.0
    for ep in episodes:
        sem = 0.0
        if "cosine" in ep:
            sem = float(ep["cosine"])
        elif qn > 0 and ep.get("embedding"):
            v = np.asarray(ep["embedding"], dtype=np.float32)
            vn = np.linalg.norm(v)
            if vn > 0:
                sem = float(np.dot(q, v) / (qn * vn))
        score = sem + (0.5 if ep["id"] in entity_eps else 0.0)
        if score >= 0.35 or ep["id"] in entity_eps:
            scored.append((score, ep))
    scored.sort(key=lambda p: p[0], reverse=True)
    return [ep for _s, ep in scored[:top_k]]


def learned_workflows(min_support: int = 3, limit: int = 5) -> str:
    """A compact hint listing tool-workflows you've repeated often enough to be
    worth anticipating (e.g. after editing code you usually run the tests).
    Empty string when nothing has crossed the support threshold yet — so it's
    silent until there's a real, learned pattern, never speculative."""
    import json

    procs = store.top_procedures(min_support=min_support, limit=limit)
    lines = []
    for p in procs:
        try:
            steps = json.loads(p["steps"])
        except (ValueError, TypeError):
            continue
        if not isinstance(steps, list) or len(steps) < 2:
            continue
        lines.append(f"- {' → '.join(steps)} (seen {p['support_count']}×)")
    return "\n".join(lines)


def tool_lessons(tool_names, limit: int = 24) -> str:
    """Compact block of 'how to call this tool correctly' notes for the tools
    available this run, learned from calls that previously failed on a usage
    error. Empty when nothing has been learned — silent until there's something
    real to say."""
    rows = store.lessons_for_tools(tool_names)
    # store already ranks by support, then corrective-before-raw-dump; keep
    # that order and just cap. 8 was too few once 70+ tools each carried
    # lessons: the browser tools' corrective notes never made the cut while
    # the newest raw failure dumps did.
    return "\n".join(f"- {r['lesson']}" for r in rows[:limit])


def relevant_memories(query: str, max_tokens: int | None = None) -> str:
    """Formatted, token-budgeted block for the system prompt: relevant entity
    summaries (a cheap 'what is this thing'), the highest-scoring current
    memories, and any relevant past episodes (stories). Empty string when
    there's nothing — always safe to append."""
    # Embed and resolve entities ONCE, then hand both to the two consumers.
    # These used to embed the same string independently — two identical network
    # round trips per query, measured at 310-350ms of pure waste.
    seed = store.resolve_entities(query)
    q_emb = embed(query)
    hits = retrieve(query, q_emb=q_emb, seed_entities=seed)
    episodes = relevant_episodes(query, seed_entities=seed, q_emb=q_emb)
    if not hits and not episodes:
        return ""

    summaries = store.entity_summaries([e["id"] for e in seed]) if seed else []
    kwargs = {} if max_tokens is None else {"max_tokens": max_tokens}
    return _assemble_context(summaries, hits, episodes, **kwargs)
