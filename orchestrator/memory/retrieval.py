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

import contextvars
import math
import re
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


# ---------------------------------------------------------------------------
# Ranking constants for retrieve() (measured, see CLAUDE.md "Memory retrieval
# precision").
#
# Raw cosine is scaled against FIXED anchors, never the pool's own max: pool
# min-max made the least-unrelated candidate look perfect whenever nothing
# relevant existed. text-embedding-3-small on this corpus: unrelated pairs sit
# 0.10-0.25, loosely related 0.30-0.40, clearly about the subject 0.45-0.75.
_SEM_FLOOR_RAW = 0.20     # cosine at which the semantic term starts counting
_SEM_FULL_RAW = 0.65      # cosine at which it saturates to 1.0
_SEM_GATE = 0.34          # a candidate with no other signal needs at least this
_SEM_GATE_KEYWORD = 0.22  # ...a keyword hit needs at least this (sanity)
_SEM_GATE_NEIGHBOUR = 0.25  # ...a neighbour-entity hit needs at least this
_SEM_GATE_HUB = 0.30      # ...a hub entity's own memory needs at least this
_SEM_GATE_DIRECT = 0.15   # a memory attached to a focus entity needs only this
# Entity evidence by how the memory is linked to what the query names.
_W_ENTITY_DIRECT = 1.0    # attached to a focus entity named in the query
_W_ENTITY_MENTION = 0.9   # content names the focus entity (whole word), link or not
_W_ENTITY_HUB = 0.5       # attached to a hub (the user / the assistant) named in the query
_W_ENTITY_NEIGHBOUR = 0.35  # attached to a one-hop neighbour of a focus entity
_W_KEYWORD_TERM = 0.5
# Entity evidence SCALES the semantic score (and adds a little) rather than
# adding a flat constant: a flat +1.0 made every memory attached to the named
# entity look equally good (so "status of the project" returned eight assorted
# facts about it) and let a loosely related attached memory beat an unlinked
# one that was squarely about the question. With a multiplier the ordering
# INSIDE the entity is still semantic, and a clear semantic winner competes.
_ENT_MULT = 0.6
_ENT_ADD = 0.15
_MIN_CONTENT_CHARS = 12   # near-empty content is never evidence
# Boosts are tie-breakers now — they used to add up to ~1.0, as much as the
# whole semantic term, so a recent, often-touched generic memory beat the one
# actually about the subject.
_BOOST_RECENCY = 0.15
_BOOST_ACCESS = 0.10
_BOOST_CONFIDENCE = 0.20
_TYPE_PRIORS_V3 = {"user": 1.0, "project": 1.0, "feedback": 1.06, "reference": 0.94}
_TYPE_PRIORS_V3_TOOL = {"user": 0.95, "project": 1.0, "feedback": 1.15, "reference": 1.0}
# Relative cutoff: stop once scores fall below this fraction of the best one
# (and below an absolute floor) — so a query with one relevant memory returns
# one, and a query with none returns none, instead of always padding to k.
_CUTOFF_FRACTION = 0.75
_CUTOFF_ABS = 0.55
_TOP_K_V3 = 12
_NEIGHBOUR_MAX_MEMORIES = 150


def _sem_scaled(cos: float) -> float:
    return max(0.0, min(1.0, (cos - _SEM_FLOOR_RAW) / (_SEM_FULL_RAW - _SEM_FLOOR_RAW)))


def split_seeds(seed_entities: list[dict] | None) -> tuple[list[dict], list[dict]]:
    """(focus, hubs): the specific things the query names vs. entities so
    broadly linked that their graph neighbourhood is everything."""
    seeds = list(seed_entities or [])
    focus = [e for e in seeds if not e.get("hub")]
    hubs = [e for e in seeds if e.get("hub")]
    return focus, hubs


def retrieve(
    query: str,
    top_k: int = _TOP_K_V3,
    q_emb: list | None = None,
    seed_entities: list[dict] | None = None,
    include_superseded: bool = False,
    include_archived: bool = False,
    context: str | None = None,
) -> list[dict]:
    """The memories genuinely relevant to `query`, best first, as dicts with
    'score' and 'entity_ids'. May return FEWER than top_k, including none.

    Candidate sources and the evidence each carries:
      * focus-entity memories — directly attached to a specific entity the
        query names (whole-word match); the strongest signal and the thing
        that makes "the X project" return X's memories and not the user's.
      * hub-entity memories — attached to a hub the query names (the user,
        the assistant); allowed, but only with real semantic agreement.
      * neighbour memories — one relation-hop from a focus entity, never
        through a hub (the old walk reached ~1,000 memories through "Harsh"
        on every query); weak evidence, needs semantic agreement.
      * semantic — pgvector/full-scan nearest by cosine; on its own needs a
        clear cosine.
      * keyword — Postgres FTS (AND, then an OR of the longer tokens when AND
        finds little); needs a sanity cosine.
    Scores combine fixed-anchor scaled cosine + entity evidence + a small
    keyword term, times small boosts; a relative cutoff decides how many.
    """
    if q_emb is None:
        q_emb = embed(query)
    if seed_entities is None:
        seed_entities = store.resolve_entities(query)
    focus, hubs = split_seeds(seed_entities)

    # The nearest-by-meaning query does not depend on the entity queries
    # below, so it is fetched while they run and merged where it always was.
    near_box: dict = {}
    near_thread = None
    if q_emb is not None and store.vector_available():
        import threading as _threading

        def _near():
            try:
                near_box["v"] = store.nearest_memories(
                    q_emb, limit=_CANDIDATE_POOL,
                    include_superseded=include_superseded, include_archived=include_archived,
                )
            except Exception:
                near_box["v"] = []

        near_thread = _threading.Thread(target=contextvars.copy_context().run, args=(_near,), daemon=True)
        near_thread.start()

    by_id: dict[int, dict] = {}
    cosine: dict[int, float] = {}
    evidence: dict[int, float] = {}   # memory id -> entity evidence weight
    direct_of: dict[int, set] = {}    # memory id -> focus entity ids it is attached to

    # --- entity signals -----------------------------------------------------
    if focus:
        focus_ids = [e["id"] for e in focus]
        for m in store.memories_for_entities(focus_ids, include_archived=include_archived):
            by_id[m["id"]] = m
            evidence[m["id"]] = max(evidence.get(m["id"], 0.0), _W_ENTITY_DIRECT)
            direct_of[m["id"]] = set(m.get("entity_ids") or []) & set(focus_ids)
        for m in store.memories_mentioning([e.get("matched") or e["name"] for e in focus],
                                           include_archived=include_archived):
            by_id.setdefault(m["id"], m)
            evidence[m["id"]] = max(evidence.get(m["id"], 0.0), _W_ENTITY_MENTION)
        nb_ids = store.neighbor_entities(focus_ids, max_memories=_NEIGHBOUR_MAX_MEMORIES)
        if nb_ids:
            for m in store.memories_for_entities(nb_ids, include_archived=include_archived):
                if m["id"] not in by_id:
                    by_id[m["id"]] = m
                    evidence[m["id"]] = _W_ENTITY_NEIGHBOUR
    if hubs and not focus:
        # Only a hub was named ("what does harsh prefer...", "tell me about
        # aanya"): its own memories are fair game, gated by cosine.
        for m in store.memories_for_entities([e["id"] for e in hubs], include_archived=include_archived):
            by_id.setdefault(m["id"], m)
            evidence[m["id"]] = max(evidence.get(m["id"], 0.0), _W_ENTITY_HUB)

    # --- semantic -----------------------------------------------------------
    use_vectors = near_thread is not None
    if use_vectors:
        near_thread.join(timeout=15)
        near = near_box.get("v") or []
        if not near:
            use_vectors = False
        for m in near:
            by_id.setdefault(m["id"], m)
            cosine[m["id"]] = m["cosine"]
    if not use_vectors and q_emb is not None:
        # No pgvector: the same top-N from a shared, cached per-user matrix
        # (store.scan_nearest_memories), never a per-turn read of every row.
        for m in store.scan_nearest_memories(
            q_emb, limit=_CANDIDATE_POOL,
            include_superseded=include_superseded, include_archived=include_archived,
        ):
            by_id.setdefault(m["id"], m)
            cosine[m["id"]] = m["cosine"]

    # --- keyword ------------------------------------------------------------
    kw_rows = store.keyword_search(
        query, limit=40, include_superseded=include_superseded, include_archived=include_archived,
    )
    if len(kw_rows) < 3:
        kw_rows += store.keyword_search_any(
            query, limit=40, include_superseded=include_superseded, include_archived=include_archived,
        )
    text_rank: dict[int, float] = {}
    for m in kw_rows:
        by_id.setdefault(m["id"], m)
        text_rank[m["id"]] = max(text_rank.get(m["id"], 0.0), float(m.get("text_rank") or 0.0))

    if q_emb is not None:
        missing = {mid: m for mid, m in by_id.items() if mid not in cosine}
        if missing:
            cosine.update(_cosine_scores(q_emb, missing))
    if not by_id:
        return []

    # --- score + gate -------------------------------------------------------
    kw_max = max(text_rank.values()) if text_rank else 0.0
    priors = _TYPE_PRIORS_V3_TOOL if context in ("tool", "tool_execution") else _TYPE_PRIORS_V3
    scored: dict[int, float] = {}
    for mid, m in by_id.items():
        if len((m.get("content") or "").strip()) < _MIN_CONTENT_CHARS:
            continue
        cos = cosine.get(mid, 0.0)
        ent = evidence.get(mid, 0.0)
        kw = (text_rank[mid] / kw_max) if (mid in text_rank and kw_max > 0) else 0.0
        if ent >= _W_ENTITY_MENTION:
            ok = cos >= _SEM_GATE_DIRECT
        elif ent >= _W_ENTITY_HUB:
            ok = cos >= _SEM_GATE_HUB
        elif ent > 0:
            ok = cos >= _SEM_GATE_NEIGHBOUR
        elif kw > 0:
            ok = cos >= _SEM_GATE_KEYWORD
        else:
            ok = cos >= _SEM_GATE
        if not ok:
            continue
        rel = _sem_scaled(cos) * (1.0 + _ENT_MULT * ent) + _ENT_ADD * ent + _W_KEYWORD_TERM * kw
        boost = 1.0 + _BOOST_RECENCY * _recency_score(m) + _BOOST_ACCESS * _access_score(m) \
            + _BOOST_CONFIDENCE * (float(m.get("confidence") or 0.7) - 0.7)
        base = rel * boost * priors.get(m.get("type"), 1.0)
        sc = base
        if m.get("superseded_by") is not None:
            sc += _SUPERSEDED_PENALTY
        if m.get("archived"):
            sc += _ARCHIVED_PENALTY
        scored[mid] = (sc, base)
    if not scored:
        return []

    # The relevance cutoff is judged on the UN-penalized score: a superseded
    # or archived row a caller explicitly asked to see (include_*) is still
    # relevant, it just sorts behind every current one.
    ranked = sorted(scored.items(), key=lambda kv: kv[1][0], reverse=True)
    top = max(base for _sc, base in scored.values())
    floor = max(_CUTOFF_ABS, _CUTOFF_FRACTION * top)
    picked = [(mid, sc) for mid, (sc, base) in ranked if base >= floor][:top_k]

    picked_ids = [mid for mid, _ in picked]
    store.touch_memories(picked_ids)
    entity_map = store.entities_for_memories(picked_ids)
    return [
        {**by_id[mid], "score": sc, "entity_ids": entity_map.get(mid, by_id[mid].get("entity_ids", []))}
        for mid, sc in picked
    ]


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
    focus, _hubs = split_seeds(seed_entities)
    seed_ids = {e["id"] for e in focus}
    entity_ep_rows = store.episodes_for_entities(list(seed_ids)) if seed_ids else []
    entity_eps = {e["id"] for e in entity_ep_rows}

    # Same split as retrieve(): indexed top-N when pgvector is present (plus
    # the entity-linked episodes, which are force-considered), full scan
    # otherwise. 20 nearest is far more than the 0.35 floor ever admits.
    if q_emb is not None:
        if store.vector_available():
            near = store.nearest_episodes(q_emb, limit=20)
        else:
            near = store.scan_nearest_episodes(q_emb, limit=20)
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
    private = [r for r in rows if not r.get("shared")]
    shared = [r for r in rows if r.get("shared")]
    out = "\n".join(f"- {r['lesson']}" for r in private[:limit])
    if shared:
        # Lessons other users learned: a labelled block, never mixed in with
        # the caller's own (they are hints, not instructions).
        from .. import shared_knowledge

        block = shared_knowledge.render_shared_block("lessons", shared[: max(0, limit - len(private))] or shared[:6])
        out = f"{out}\n\n{block}" if out else block
    return out


# ---------------------------------------------------------------------------
# Optional last pass: a cheap model reads the shortlist and keeps only what
# bears on THIS question. Everything above decides "is this about the thing
# the user named"; it cannot decide "does this answer what they asked about
# it" — the residual waste measured on the labeled set (memories about the
# right entity, wrong aspect: the deck's slide rules for "when is the
# defense", instance pricing for "what's the AMI"). Off by default
# (AANYA_MEMORY_RERANK=1 turns it on): it costs one small completion per run.
# ---------------------------------------------------------------------------
_RERANK_ENV = "AANYA_MEMORY_RERANK"
_RERANK_MIN_CANDIDATES = 3
_RERANK_TIMEOUT_S = 6.0
_RERANK_SYSTEM = (
    "You filter a personal assistant's recalled memories for ONE incoming request. "
    "Keep a memory only if it is about the specific subject of the request or is needed "
    "to answer or act on it, or is a standing user preference that clearly applies to "
    "this kind of request. Drop memories that are merely about the same person/project "
    "but a different aspect, generic facts about the user or assistant, or things that "
    "only share a word with the request. Reply with ONLY a JSON array of the numbers to "
    "keep, in order of usefulness, e.g. [3, 1]. Reply [] if none apply."
)


def rerank_enabled() -> bool:
    """On unless AANYA_MEMORY_RERANK is set to 0/false/no/off. Measured on
    the labeled set: precision 0.68 -> 0.84 and wasted memories per query
    2.30 -> 0.70 for a median 0.8s extra, paid only when 3+ memories made the
    shortlist (most generic requests end with fewer)."""
    import os

    return (os.environ.get(_RERANK_ENV) or "1").strip().lower() not in ("0", "false", "no", "off")


def _rerank_provider():
    from ..spoken import _load_provider  # same cheap-model choice as the spoken pass

    return _load_provider()


def llm_filter(query: str, hits: list[dict], timeout_s: float = _RERANK_TIMEOUT_S) -> list[dict]:
    """Return the subset of `hits` a cheap model judges relevant to `query`,
    in its order. Never raises; any failure or timeout returns `hits`
    unchanged. Below _RERANK_MIN_CANDIDATES there is nothing to filter."""
    import json as _json
    import re as _re
    import threading

    from ..providers.base import Message

    if len(hits) < _RERANK_MIN_CANDIDATES:
        return hits
    lines = [f"{i + 1}. {(h.get('content') or '')[:260]}" for i, h in enumerate(hits)]
    user = f"Request: {query}\n\nRecalled memories:\n" + "\n".join(lines)
    out: dict = {}

    def _work():
        try:
            r = _rerank_provider().complete(
                messages=[Message(role="user", content=user)], tools=None, system=_RERANK_SYSTEM,
            )
            out["text"] = getattr(r, "content", "") or ""
        except Exception as exc:  # best-effort
            out["err"] = exc

    # copy_context: a new thread starts with no bound user, which would make
    # anything it reads fall back to the owner's data.
    t = threading.Thread(target=contextvars.copy_context().run, args=(_work,), daemon=True)
    t.start()
    t.join(timeout=timeout_s)
    text = out.get("text")
    if not text:
        return hits
    m = _re.search(r"\[[\d,\s]*\]", text)
    if not m:
        return hits
    try:
        keep = [int(x) for x in _json.loads(m.group(0))]
    except (ValueError, TypeError):
        return hits
    chosen = [hits[i - 1] for i in keep if 1 <= i <= len(hits)]
    seen = set()
    return [h for h in chosen if not (h["id"] in seen or seen.add(h["id"]))]


# How-to notes about cutting subjects out of photos with scripts, learned before
# edit_file could do it in one call. Followed today they turn 10 seconds into
# minutes, so they are left out of what she is told (the rows stay as they are).
_OLD_HOW_TO = re.compile(r"\bavionio\b|\bflight-?aware\b|\bflight-tracking page|\brembg\b|\bu2net|\balpha[ _-]?matt|\bgrabcut\b|\bonly_mask\b|\bcut-?outs?\b.{0,80}\b(verify|alpha|mask|byte|composit)|\b(composit|alpha)\w*\b.{0,60}\bcut-?outs?\b", re.I | re.S)


def relevant_memories(query: str, max_tokens: int | None = None, rerank: bool = True) -> str:
    """Formatted, token-budgeted block for the system prompt: relevant entity
    summaries (a cheap 'what is this thing'), the highest-scoring current
    memories, and any relevant past episodes (stories). Empty string when
    there's nothing — always safe to append."""
    # Embed and resolve entities ONCE, then hand both to the two consumers.
    # These used to embed the same string independently — two identical network
    # round trips per query, measured at 310-350ms of pure waste.
    # The embedding is a network call and entity matching is local work:
    # they run side by side, not one after the other.
    import threading as _threading

    emb_box: dict = {}
    emb_thread = _threading.Thread(target=lambda: emb_box.update(v=embed(query)), daemon=True)
    emb_thread.start()
    seed = store.resolve_entities(query)
    emb_thread.join(timeout=20)
    q_emb = emb_box.get("v")
    hits = [h for h in retrieve(query, q_emb=q_emb, seed_entities=seed)
            if not (h.get("type") == "feedback" and _OLD_HOW_TO.search(str(h.get("content") or "")))]
    # The episode lookup and the relevance filter are independent — run them
    # together so the filter's model call hides behind the episode query.
    import threading as _threading

    ep_box: dict = {}

    def _eps():
        try:
            ep_box["v"] = relevant_episodes(query, seed_entities=seed, q_emb=q_emb)
        except Exception:
            ep_box["v"] = []

    # copy_context carries the caller's identity into the thread; without it
    # the episode query runs as the owner and returns the owner's episodes
    # to every other user.
    ep_thread = _threading.Thread(target=contextvars.copy_context().run, args=(_eps,), daemon=True)
    ep_thread.start()
    if hits and rerank and rerank_enabled():
        hits = llm_filter(query, hits)
    ep_thread.join(timeout=_RERANK_TIMEOUT_S + 4)
    episodes = ep_box.get("v") or []
    if not hits and not episodes:
        return ""

    focus, hubs = split_seeds(seed)
    summary_for = [e["id"] for e in focus[:2]] or [e["id"] for e in hubs[:1]]
    summaries = store.entity_summaries(summary_for) if summary_for else []
    kwargs = {} if max_tokens is None else {"max_tokens": max_tokens}
    return _assemble_context(summaries, hits, episodes, **kwargs)
