"""Hybrid, entity-aware memory retrieval.

Replaces pure cosine-only recall with a fusion of complementary signals, so a
vague query ("how's the food thing going") or one with an exact token
("zqfwplonk_config") both surface the right memories — something neither
semantic nor keyword search does well alone:

  1. Entity resolution — if the query names/aliases an entity, pull EVERYTHING
     attached to it plus everything one hop away in the graph (the "connect the
     dots" path), regardless of raw similarity to the vague phrasing.
  2. Semantic — cosine similarity of the query embedding vs. every current
     memory (in Python, numpy — same as before).
  3. Keyword — Postgres full-text over memory content (catches exact tokens).
  4. Recency & confidence — newer, higher-confidence, and previously-useful
     memories get a boost.

Scores from each signal are min-max normalized and combined with weights, then
the top-K are returned. Everything degrades gracefully: no embeddings key, no
DB, or no entities each just drops that signal.
"""

import numpy as np

from . import store
from .embeddings import embed

_TOP_K = 6
_MIN_SCORE = 0.18  # combined-score floor to include a memory at all

# Signal weights (do not need to sum to 1 — they're relative).
_W_SEMANTIC = 1.0
_W_KEYWORD = 0.7
_W_ENTITY = 1.1   # a graph hit is a strong signal of relevance
_W_RECENCY = 0.25
_W_CONFIDENCE = 0.35


def _cosine_scores(query_embedding, memories: dict) -> dict:
    """memory_id -> cosine similarity in [0,1]-ish, for memories that have a
    usable embedding."""
    q = np.asarray(query_embedding, dtype=np.float32)
    qn = np.linalg.norm(q)
    if qn == 0:
        return {}
    out = {}
    for m in memories.values():
        emb = m.get("embedding")
        if not emb:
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


def _recency_scores(memories: dict) -> dict:
    """More-recent memories score higher; unknown timestamps score neutral."""
    out = {}
    times = []
    for m in memories.values():
        ts = m.get("created_at")
        if ts is not None:
            times.append(ts.timestamp())
    if not times:
        return {}
    lo, hi = min(times), max(times)
    span = hi - lo
    for m in memories.values():
        ts = m.get("created_at")
        if ts is None:
            out[m["id"]] = 0.5
        elif span < 1e-9:
            out[m["id"]] = 1.0
        else:
            out[m["id"]] = (ts.timestamp() - lo) / span
    return out


def retrieve(
    query: str,
    top_k: int = _TOP_K,
    q_emb: list | None = None,
    seed_entities: list[dict] | None = None,
) -> list[dict]:
    """Return the most relevant current memories for `query` as dicts (with a
    'score'), fusing all signals. Empty if the store is unavailable/empty.

    `q_emb` and `seed_entities` let a caller that has ALREADY computed them
    hand them in. Embedding is a network round trip (~350ms), so recomputing it
    for the same string is pure latency on the critical path.
    """
    all_mem = store.all_memories()
    if not all_mem:
        return []
    by_id = {m["id"]: m for m in all_mem}

    # --- signal 1: entity graph ---
    entity_hits: set[int] = set()
    if seed_entities is None:
        seed_entities = store.resolve_entities(query)
    matched_entity_ids = [e["id"] for e in seed_entities]
    if matched_entity_ids:
        _all_ids, graph_mems = store.entity_neighborhood(matched_entity_ids)
        for m in graph_mems:
            by_id.setdefault(m["id"], m)  # ensure it's scorable even if edge-case-filtered
            entity_hits.add(m["id"])

    # --- signal 2: semantic ---
    if q_emb is None:
        q_emb = embed(query)
    semantic = _normalize(_cosine_scores(q_emb, by_id)) if q_emb is not None else {}

    # --- signal 3: keyword ---
    kw_rows = store.keyword_search(query)
    for m in kw_rows:
        by_id.setdefault(m["id"], m)
    keyword = _normalize({m["id"]: m.get("text_rank", 0.0) for m in kw_rows})

    # --- signals 4/5: recency & confidence ---
    recency = _recency_scores(by_id)
    confidence = {m["id"]: float(m.get("confidence") or 0.7) for m in by_id.values()}

    # --- fuse ---
    scored: dict[int, float] = {}
    for mid, m in by_id.items():
        s = (
            _W_SEMANTIC * semantic.get(mid, 0.0)
            + _W_KEYWORD * keyword.get(mid, 0.0)
            + _W_ENTITY * (1.0 if mid in entity_hits else 0.0)
            + _W_RECENCY * recency.get(mid, 0.0)
            + _W_CONFIDENCE * confidence.get(mid, 0.0)
        )
        scored[mid] = s

    ranked = sorted(scored.items(), key=lambda kv: kv[1], reverse=True)
    # Entity-graph hits are always worth including even below the generic floor;
    # otherwise apply the floor so unrelated queries surface nothing.
    picked = [
        (mid, sc) for mid, sc in ranked
        if sc >= _MIN_SCORE or mid in entity_hits
    ][:top_k]

    store.touch_memories([mid for mid, _ in picked])
    return [{**by_id[mid], "score": sc} for mid, sc in picked]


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
    episodes = store.all_episodes()
    if not episodes:
        return []
    seed_ids = {e["id"] for e in (seed_entities or [])}
    entity_eps = {e["id"] for e in store.episodes_for_entities(list(seed_ids))} if seed_ids else set()

    if q_emb is None:
        q_emb = embed(query)
    scored = []
    q = np.asarray(q_emb, dtype=np.float32) if q_emb is not None else None
    qn = np.linalg.norm(q) if q is not None else 0.0
    for ep in episodes:
        sem = 0.0
        if qn > 0 and ep.get("embedding"):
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


def relevant_memories(query: str) -> str:
    """Formatted block for the system prompt: relevant entity summaries (a cheap
    'what is this thing'), the specific memories, and any relevant past episodes
    (stories). Empty string when there's nothing — always safe to append."""
    # Embed and resolve entities ONCE, then hand both to the two consumers.
    # These used to embed the same string independently — two identical network
    # round trips per query, measured at 310-350ms of pure waste.
    seed = store.resolve_entities(query)
    q_emb = embed(query)
    hits = retrieve(query, q_emb=q_emb, seed_entities=seed)
    episodes = relevant_episodes(query, seed_entities=seed, q_emb=q_emb)
    if not hits and not episodes:
        return ""

    lines: list[str] = []

    # Lead with entity summaries for entities the query touches — the rolling
    # "what is X" paragraph, so the model gets the gestalt cheaply.
    summaries = store.entity_summaries([e["id"] for e in seed]) if seed else []
    for e in summaries:
        lines.append(f"- [{e['type']}] {e['name']}: {e['summary']}")

    for m in hits:
        conf = m.get("confidence") or 0.7
        tag = m["type"] if conf >= 0.85 else f"{m['type']}, unconfirmed"
        lines.append(f"- ({tag}) {m['content']}")

    if episodes:
        lines.append("")
        lines.append("Relevant past episodes (things we did together):")
        for ep in episodes:
            outcome = f" Outcome: {ep['outcome']}" if ep.get("outcome") else ""
            lines.append(f"- {ep['title']}: {ep['narrative']}{outcome}")

    return "\n".join(lines)
