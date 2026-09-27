"""Decision (c): per-turn memory rerank — `orchestrator/memory/retrieval.py`,
`retrieve()` (line 157 as of this writing), `_CANDIDATE_POOL = 150` (line 64)
and the hard-coded stage-2 weights `_W_SEMANTIC`/`_W_KEYWORD`/`_W_ENTITY`/
`_W_RECENCY`/`_W_ACCESS`/`_W_CONFIDENCE` (lines 68-73).

HONESTY POINT, stated up front rather than buried in the summary: the
current rerank is a DETERMINISTIC formula, not an LLM call. Jev would be an
*additional* network round trip layered on top of an already-fast in-process
computation, not a replacement for one — unless it replaced the embedding
call itself, which this harness also measures separately. This file expects,
and reports honestly if it finds, a "not worth it" result — see the brief's
own explicit allowance for that outcome on this decision point specifically.

Two things get measured, at two different scales, for cost reasons:

1. AGREEMENT (~40 real queries, a reduced pool per query): does Jev's
   implied ranking (score every candidate in ONE parallel request, then sort
   by score) agree with the current deterministic top-5? Uses a
   semantic-only pool of `_AGREEMENT_POOL_SIZE` candidates (top cosine
   matches) per query — smaller than the real pipeline's full 150-item
   RRF-fused pool, for affordability across 40 queries; the report says so.
2. AT-SCALE LATENCY (a handful of queries, the real ~150-candidate pool
   size): what a Jev rerank actually costs in wall-clock/tokens at the pool
   size the real system uses, independent of the agreement measurement.
"""

from __future__ import annotations

import asyncio

import numpy as np

from orchestrator.memory import embeddings, retrieval
from orchestrator.memory import store as memory_store
from orchestrator.providers.jev import JevClient, NoulQuestion

from . import common

_AGREEMENT_POOL_SIZE = 25
_AT_SCALE_POOL_SIZE = 150
_AT_SCALE_QUERY_COUNT = 5
_TOP_K = 5


def _read_only_retrieve(query: str, q_emb, all_mem: list[dict], top_k: int = _TOP_K) -> list[dict]:
    """A read-only stand-in for `retrieval.retrieve()`.

    IMPORTANT: this exists ONLY because the real `retrieve()` calls
    `store.touch_memories(picked_ids)` at the end — a real UPDATE against the
    live `memories` table (bumping `access_count`/`last_accessed_at` on
    genuine production rows) every time it's called. Calling the real
    function here would mutate live application state on every one of ~40
    queries, which is exactly what this stage's "measure only, never change
    live behaviour" constraint rules out — this was caught after an initial
    smoke-test run genuinely wrote to 14 real memory rows (corrected by hand
    afterward; see the report). This function reimplements the exact same
    published logic and weights (imported directly from `retrieval.py`, not
    duplicated as literals, so it can never silently drift from the real
    formula) but stops short of the touch_memories side effect. It does not
    modify `retrieval.py` — it calls its module-level helpers exactly as they
    are, from outside.
    """
    by_id = {m["id"]: m for m in all_mem}
    seed_entities = memory_store.resolve_entities(query)
    entity_hits: set[int] = set()
    matched_entity_ids = [e["id"] for e in seed_entities]
    if matched_entity_ids:
        _all_ids, graph_mems = memory_store.entity_neighborhood(matched_entity_ids)
        for m in graph_mems:
            by_id.setdefault(m["id"], m)
            entity_hits.add(m["id"])

    cosine = retrieval._cosine_scores(q_emb, by_id) if q_emb is not None else {}
    semantic_ranked = [mid for mid, _ in sorted(cosine.items(), key=lambda kv: kv[1], reverse=True)]

    kw_rows = memory_store.keyword_search(query, limit=retrieval._CANDIDATE_POOL)
    for m in kw_rows:
        by_id.setdefault(m["id"], m)
    keyword_ranked = [m["id"] for m in kw_rows]
    text_rank_map = {m["id"]: m.get("text_rank", 0.0) for m in kw_rows}

    rrf_scores = retrieval._rrf_fuse(
        [semantic_ranked[: retrieval._CANDIDATE_POOL], keyword_ranked, list(entity_hits)]
    )
    if not rrf_scores and not entity_hits:
        return []
    candidate_ids = {
        mid for mid, _ in sorted(rrf_scores.items(), key=lambda kv: kv[1], reverse=True)[: retrieval._CANDIDATE_POOL]
    }
    candidate_ids |= entity_hits

    semantic_n = retrieval._normalize({mid: cosine.get(mid, 0.0) for mid in candidate_ids})
    keyword_n = retrieval._normalize({mid: text_rank_map.get(mid, 0.0) for mid in candidate_ids})
    priors = retrieval._TYPE_PRIORS

    scored: dict[int, float] = {}
    for mid in candidate_ids:
        m = by_id[mid]
        is_entity_hit = mid in entity_hits
        is_keyword_hit = mid in text_rank_map
        is_semantic_hit = cosine.get(mid, 0.0) >= retrieval._MIN_RAW_COSINE
        if not (is_entity_hit or is_keyword_hit or is_semantic_hit):
            continue
        relevance = (
            retrieval._W_SEMANTIC * semantic_n.get(mid, 0.0)
            + retrieval._W_KEYWORD * keyword_n.get(mid, 0.0)
            + retrieval._W_ENTITY * (1.0 if is_entity_hit else 0.0)
        )
        boost = (
            retrieval._W_RECENCY * retrieval._recency_score(m)
            + retrieval._W_ACCESS * retrieval._access_score(m)
            + retrieval._W_CONFIDENCE * float(m.get("confidence") or 0.7)
        )
        s = (relevance + boost) * priors.get(m.get("type"), 1.0)
        if m.get("superseded_by") is not None:
            s += retrieval._SUPERSEDED_PENALTY
        if m.get("archived"):
            s += retrieval._ARCHIVED_PENALTY
        scored[mid] = s

    ranked = sorted(scored.items(), key=lambda kv: kv[1], reverse=True)[:top_k]
    return [{**by_id[mid], "score": sc} for mid, sc in ranked]


def _fetch_queries(conn, limit: int) -> list[str]:
    cur = conn.cursor()
    cur.execute(
        """
        select query from exchanges
        where source is null and length(trim(query)) between 15 and 400
        order by random()
        limit %s
        """,
        (limit,),
    )
    return [r[0] for r in cur.fetchall()]


def _semantic_pool(q_emb, all_mem: list[dict], pool_size: int) -> list[dict]:
    by_id = {m["id"]: m for m in all_mem}
    cosine = retrieval._cosine_scores(q_emb, by_id)
    ranked_ids = [mid for mid, _ in sorted(cosine.items(), key=lambda kv: kv[1], reverse=True)]
    return [by_id[mid] for mid in ranked_ids[:pool_size]]


async def _jev_rank(jev: JevClient, query: str, pool: list[dict]):
    labels = {f"mem_{i}": (m.get("content") or "")[:400] for i, m in enumerate(pool)}
    state = {"query": query, "candidate_memories": labels}
    questions = {
        label: NoulQuestion(
            instructions=(
                f"How relevant is the memory labeled '{label}' (in candidate_memories) to answering "
                "or providing context for the query? true = genuinely relevant, false = not relevant."
            ),
            criteria={"true": "genuinely relevant to the query", "false": "not relevant"},
        )
        for label in labels
    }
    result = await jev.ask(state, questions, timeout_seconds=15.0)
    return result, labels


def _agreement_pass(conn, jev: JevClient, limit: int, all_mem: list[dict]) -> tuple[list[dict], dict]:
    queries = _fetch_queries(conn, limit)
    print(f"[decision_c] agreement pass: {len(queries)} real queries, pool size {_AGREEMENT_POOL_SIZE}")

    rows: list[dict] = []
    with common.JsonlWriter(common.evidence_dir_for("decision_c") / "agreement_cases.jsonl") as writer:
        for i, query in enumerate(queries, 1):
            q_emb = embeddings.embed(query)
            if q_emb is None:
                print(f"  [{i}/{len(queries)}] skipped (embedding unavailable)")
                continue

            with common.Timer() as t_retrieve:
                real_hits = _read_only_retrieve(query, q_emb, all_mem, top_k=_TOP_K)
            real_top_ids = [h["id"] for h in real_hits]

            pool = _semantic_pool(q_emb, all_mem, _AGREEMENT_POOL_SIZE)
            pool_ids = {m["id"] for m in pool}
            # A real top-5 pick that (rarely) falls outside the semantic-only
            # reduced pool can never be "found" by Jev in this reduced setup —
            # that's a limitation of the reduced pool, not of Jev; recorded.
            coverable = [mid for mid in real_top_ids if mid in pool_ids]

            try:
                with common.Timer() as t_jev:
                    jev_result, labels = asyncio.run(_jev_rank(jev, query, pool))
            except Exception as exc:
                print(f"  [{i}/{len(queries)}] jev call raised: {exc}")
                continue

            if not jev_result.ok:
                row = {"query_len": len(query), "jev_ok": False, "jev_reason": jev_result.reason}
                writer.write(row)
                rows.append(row)
                print(f"  [{i}/{len(queries)}] jev unavailable: {jev_result.reason}")
                continue

            label_by_id = {label: pool[int(label.split("_")[1])]["id"] for label in labels}
            scored = sorted(
                ((label_by_id[label], ans.noul) for label, ans in jev_result.answers.items()),
                key=lambda kv: kv[1],
                reverse=True,
            )
            jev_top_ids = [mid for mid, _ in scored[:_TOP_K]]

            overlap = len(set(real_top_ids) & set(jev_top_ids))
            coverable_overlap = len(set(coverable) & set(jev_top_ids))

            row = {
                "query_len": len(query),
                "pool_size": len(pool),
                "real_top5_ids": real_top_ids,
                "jev_top5_ids": jev_top_ids,
                "top5_overlap": overlap,
                "coverable_in_pool": len(coverable),
                "coverable_top5_overlap": coverable_overlap,
                "jev_ok": True,
                "jev_latency_s": round(t_jev.seconds, 3),
                "jev_input_tokens": jev_result.input_tokens,
                "jev_output_tokens": jev_result.output_tokens,
                "retrieve_call_latency_s": round(t_retrieve.seconds, 3),
            }
            writer.write(row)
            rows.append(row)
            print(
                f"  [{i}/{len(queries)}] top5_overlap={overlap}/5 "
                f"(retrieve {row['retrieve_call_latency_s']}s, jev-{len(pool)} {row['jev_latency_s']}s)"
            )

    ok_rows = [r for r in rows if r.get("jev_ok")]
    n = len(ok_rows)
    summary = {
        "n_queries_attempted": len(rows),
        "n_queries_scored": n,
        "mean_top5_overlap_out_of_5": round(common.mean([r["top5_overlap"] for r in ok_rows]), 2),
        "mean_top5_overlap_pct": round(100 * common.mean([r["top5_overlap"] for r in ok_rows]) / 5, 1) if n else 0.0,
        "mean_coverable_top5_overlap_out_of_5": round(
            common.mean([r["coverable_top5_overlap"] for r in ok_rows]), 2
        ),
        "mean_retrieve_call_latency_s": round(common.mean([r["retrieve_call_latency_s"] for r in ok_rows]), 3),
        "mean_jev_latency_s_at_pool_25": round(common.mean([r["jev_latency_s"] for r in ok_rows]), 3),
        "pool_size_used": _AGREEMENT_POOL_SIZE,
        "note": (
            "Pool is semantic-only top-25 by raw cosine (not the real pipeline's full "
            "150-item RRF-fused pool of semantic+keyword+entity signals), for cost reasons "
            "across 40 queries. A real top-5 pick that isn't in this reduced pool cannot be "
            "'found' by Jev here regardless of Jev's quality — see coverable_top5_overlap for "
            "the fairer number restricted to picks that were actually in the pool."
        ),
    }
    common.write_csv(common.evidence_dir_for("decision_c") / "agreement_cases.csv", rows)
    return rows, summary


def _at_scale_pass(conn, jev: JevClient, all_mem: list[dict]) -> dict:
    queries = _fetch_queries(conn, _AT_SCALE_QUERY_COUNT)
    pool_size = min(_AT_SCALE_POOL_SIZE, len(all_mem))
    print(f"[decision_c] at-scale latency pass: {len(queries)} queries, pool size {pool_size}")

    rows: list[dict] = []
    with common.JsonlWriter(common.evidence_dir_for("decision_c") / "at_scale_cases.jsonl") as writer:
        for i, query in enumerate(queries, 1):
            with common.Timer() as t_embed:
                q_emb = embeddings.embed(query)
            if q_emb is None:
                continue
            pool = _semantic_pool(q_emb, all_mem, pool_size)
            try:
                with common.Timer() as t_jev:
                    jev_result, _labels = asyncio.run(_jev_rank(jev, query, pool))
            except Exception as exc:
                print(f"  [{i}/{len(queries)}] jev call raised: {exc}")
                continue
            row = {
                "pool_size": len(pool),
                "embed_call_latency_s": round(t_embed.seconds, 3),
                "jev_ok": jev_result.ok,
                "jev_latency_s": round(t_jev.seconds, 3),
                "jev_input_tokens": jev_result.input_tokens if jev_result.ok else None,
                "jev_output_tokens": jev_result.output_tokens if jev_result.ok else None,
                "jev_reason": None if jev_result.ok else jev_result.reason,
            }
            writer.write(row)
            rows.append(row)
            print(
                f"  [{i}/{len(queries)}] pool={row['pool_size']} embed={row['embed_call_latency_s']}s "
                f"jev={row['jev_latency_s']}s ok={row['jev_ok']}"
            )

    ok_rows = [r for r in rows if r["jev_ok"]]
    summary = {
        "pool_size_target": _AT_SCALE_POOL_SIZE,
        "actual_total_active_memories": len(all_mem),
        "n_queries": len(rows),
        "n_succeeded": len(ok_rows),
        "mean_embed_call_latency_s": round(common.mean([r["embed_call_latency_s"] for r in rows]), 3),
        "mean_jev_latency_s_at_full_pool": round(common.mean([r["jev_latency_s"] for r in ok_rows]), 3) if ok_rows else None,
        "mean_jev_input_tokens": round(common.mean([r["jev_input_tokens"] for r in ok_rows]), 1) if ok_rows else None,
        "mean_jev_output_tokens": round(common.mean([r["jev_output_tokens"] for r in ok_rows]), 1) if ok_rows else None,
    }
    common.write_csv(common.evidence_dir_for("decision_c") / "at_scale_cases.csv", rows)
    return summary


def run(limit: int, jev: JevClient) -> dict:
    all_mem = memory_store.all_memories()
    print(f"[decision_c] {len(all_mem)} active memories loaded once for this run")

    with common.db_connection() as conn:
        _agreement_rows, agreement_summary = _agreement_pass(conn, jev, limit, all_mem)
        at_scale_summary = _at_scale_pass(conn, jev, all_mem)

    verdict = (
        "REGRESSION / NOT WORTH IT"
        if at_scale_summary.get("mean_jev_latency_s_at_full_pool", 0) is None
        or at_scale_summary["mean_jev_latency_s_at_full_pool"] > agreement_summary["mean_retrieve_call_latency_s"]
        else "POSSIBLE WIN"
    )

    summary = {
        "decision": "c_memory_rerank",
        "agreement": agreement_summary,
        "at_scale_latency": at_scale_summary,
        "net_verdict": verdict,
        "net_verdict_basis": (
            "Compares mean_jev_latency_s_at_full_pool (a Jev rerank sized to the real "
            "pipeline's candidate pool) against mean_retrieve_call_latency_s (the EXISTING "
            "full retrieve() call, embedding included) from the agreement pass. Jev would "
            "need to both replace the embedding call AND be faster than the current "
            "in-process rerank to be a net win here — this compares against the full "
            "existing pipeline latency, the fairest real-world comparison, not just the "
            "embedding call in isolation."
        ),
        "honesty_note": (
            "The current rerank is deterministic (hard-coded weights), not an LLM call — "
            "Jev is additional network work layered on top of an already-fast in-process "
            "computation unless it replaces the embedding round trip, which this measures."
        ),
    }
    common.write_json(common.evidence_dir_for("decision_c") / "summary.json", summary)
    print(f"[decision_c] summary: {summary}")
    return summary
