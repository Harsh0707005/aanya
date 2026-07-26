"""Distills recent exchanges into durable long-term memory — now graph-aware.

Beyond extracting atomic facts, each pass: attaches facts to entities (creating
entities/aliases/relations), dedups against existing memories (skip near-
duplicates, supersede contradicted ones), records provenance + confidence, and
rewrites each touched entity's rolling summary.

Not run inline — see trigger_background_consolidation().
Runnable directly: `python -m orchestrator.memory.consolidate`.
"""

import json
import subprocess
import sys
from pathlib import Path

import numpy as np

from ..config import load_provider
from ..providers.base import Message
from . import store
from .embeddings import embed

_CONSOLIDATION_THRESHOLD = 5
_MEMORY_TYPES = {"user", "project", "feedback", "reference"}
_REPO_ROOT = Path(__file__).resolve().parents[2]

_DEDUP_SIMILARITY = 0.90  # >= this vs an existing memory -> treat as duplicate

_EXTRACTION_SYSTEM_PROMPT = """\
You review recent question/answer exchanges between a user and their personal assistant and extract durable, worth-remembering knowledge — the way a sharp human assistant builds up a picture of someone and their world, connecting things over time rather than keeping a flat list.

Return ONLY a JSON object (no prose before/after) with two keys: "facts" and "relations".

"facts": array of durable facts. Each: {
  "type": "user" | "project" | "feedback" | "reference",
  "content": "the fact as a standalone sentence that makes sense without this conversation",
  "confidence": 0.0-1.0  (1.0 = the user stated it explicitly; lower = you inferred it),
  "entities": ["Canonical Name", ...]  (the real-world things this fact is about — a person, project, company, service, place, tool; use the fullest proper name you can, e.g. "Bistro & Co." not "the food thing"),
  "aliases": {"Canonical Name": ["informal way the user referred to it", ...]}  (optional: casual/short references so a vague mention resolves later; omit if none)
}

Types:
- "user": who the user is, their role, preferences, how they like to work.
- "project": ongoing work, goals, decisions, context needed to interpret a FUTURE request.
- "feedback": a correction the user gave, or an approach confirmed correct — durable guidance.
- "reference": where other information lives ("bugs are tracked in X").

"relations": array of edges between entities you're confident about. Each: {"from": "Entity A", "to": "Entity B", "kind": "short verb phrase, e.g. uses / part_of / works_on / integrates_with"}. Omit (empty array) if none are clear.

"episodes": array of coherent work-arcs / stories worth remembering AS a narrative — a debugging session, building a feature, making a decision, solving a problem together. Each: {"title": "self-explanatory short title", "narrative": "2-4 sentences telling what happened, with a beginning and an end", "outcome": "how it ended / what was achieved or decided", "entities": ["Entity", ...]}. This is the "remember when we fixed that payment thing" layer. ONLY include an episode when the exchanges genuinely form a memorable arc — for casual or trivial Q&A, return an empty array. Most small batches have no episode.

Do NOT extract:
- One-off factual answers ("user asked what 5*5 is") — not durable, not about the user.
- Anything easily re-derived by running a tool again.
- Ephemeral in-progress state with no lasting relevance.
- Live integration inventories: which accounts/boards/calendars are linked, auth/login status, "what's currently connected" — those change and must be re-fetched live via the tool's list action, never stored.
- Anything an existing similar memory already covers.

If nothing is worth remembering, return {"facts": [], "relations": []} — that's the common case, don't force entries.
"""

_SUMMARY_SYSTEM_PROMPT = """\
You maintain a one-paragraph running summary of a single entity (a person, project, company, service, etc.) for a personal assistant's memory. Given the entity's name and the current known facts about it, write a concise, up-to-date paragraph (2-4 sentences) capturing what it is and its current state — the kind of thing that answers "what's the deal with X" at a glance. Plain text only, no lists or preamble. If facts conflict, prefer the most recent/most confident.
"""


def _build_extraction_prompt(exchanges: list[dict]) -> str:
    parts = []
    for i, ex in enumerate(exchanges, 1):
        parts.append(f"{i}. User asked: {ex['query']}\n   Assistant answered: {ex['response']}")
    return "Recent exchanges:\n\n" + "\n\n".join(parts)


def _parse_json(text: str):
    text = (text or "").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # tolerate wrapping/prose: grab the outermost object or array
    for open_c, close_c in (("{", "}"), ("[", "]")):
        start, end = text.find(open_c), text.rfind(close_c)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                continue
    return None


def _cosine(a, b) -> float:
    va, vb = np.asarray(a, dtype=np.float32), np.asarray(b, dtype=np.float32)
    na, nb = np.linalg.norm(va), np.linalg.norm(vb)
    if na == 0 or nb == 0:
        return 0.0
    return float(np.dot(va, vb) / (na * nb))


def should_consolidate() -> bool:
    exchanges, _max_id = store.exchanges_since_marker()
    return len(exchanges) >= _CONSOLIDATION_THRESHOLD


def trigger_background_consolidation() -> None:
    """Spawn a fully detached process so the current call is never delayed."""
    try:
        subprocess.Popen(
            [sys.executable, "-m", "orchestrator.memory.consolidate"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            cwd=str(_REPO_ROOT),
        )
    except Exception as exc:
        print(f"[memory] warning: failed to start background consolidation: {exc}", file=sys.stderr)


def _refresh_entity_summary(provider, entity_id: int, entity_name: str) -> None:
    """Rewrite an entity's rolling summary from its current attached facts."""
    _ids, mems = store.entity_neighborhood([entity_id])
    facts = [m["content"] for m in mems]
    if not facts:
        return
    try:
        resp = provider.complete(
            messages=[Message(
                role="user",
                content=f"Entity: {entity_name}\nKnown facts:\n" + "\n".join(f"- {f}" for f in facts),
            )],
            system=_SUMMARY_SYSTEM_PROMPT,
        )
        summary = (resp.content or "").strip()
        if summary:
            store.update_entity_summary(entity_id, summary[:1000])
    except Exception as exc:
        print(f"[memory] summary refresh failed for {entity_name}: {exc}", file=sys.stderr)


def _store_fact(existing: list[dict], fact: dict) -> tuple[int | None, set[int]]:
    """Insert one fact with dedup + supersession. Returns (memory_id or None if
    skipped as a pure duplicate, set of entity_ids it was attached to)."""
    content = (fact.get("content") or "").strip()
    type_ = fact.get("type")
    if not content or type_ not in _MEMORY_TYPES:
        return None, set()
    try:
        confidence = float(fact.get("confidence", 0.7))
    except (TypeError, ValueError):
        confidence = 0.7
    confidence = max(0.0, min(1.0, confidence))

    embedding = embed(content)
    if embedding is None:
        return None, set()

    # Dedup / supersession against existing memories.
    near = None
    for m in existing:
        if not m.get("embedding"):
            continue
        sim = _cosine(embedding, m["embedding"])
        if sim >= _DEDUP_SIMILARITY:
            near = (sim, m)
            break
    if near is not None:
        sim, m = near
        # Same content -> pure duplicate, skip. Different-but-very-close ->
        # the new one supersedes the old (keep old for history).
        if content.strip().lower() == (m["content"] or "").strip().lower():
            return None, set()
        new_id = store.insert_memory(type_, content, embedding, confidence)
        if new_id is not None:
            store.supersede_memory(m["id"], new_id)
        _attach = _attach_entities(new_id, fact)
        return new_id, _attach

    new_id = store.insert_memory(type_, content, embedding, confidence)
    if new_id is None:
        return None, set()
    existing.append({"id": new_id, "content": content, "embedding": embedding})
    return new_id, _attach_entities(new_id, fact)


def _attach_entities(memory_id: int | None, fact: dict) -> set[int]:
    if memory_id is None:
        return set()
    entity_ids: set[int] = set()
    aliases = fact.get("aliases") or {}
    for name in fact.get("entities") or []:
        name = str(name).strip()
        if not name:
            continue
        eid = store.get_or_create_entity(name)
        if eid is None:
            continue
        entity_ids.add(eid)
        store.link_memory_entity(memory_id, eid)
        for alias in aliases.get(name, []) or []:
            store.add_alias(eid, str(alias))
    return entity_ids


def mine_procedures() -> int:
    """Learn recurring workflows from the structured action log: within each
    exchange, the ordered run of SUCCESSFUL tool calls is a mini-workflow; its
    consecutive 2- and 3-step sub-sequences get their support bumped in the
    procedures table. Over time, a genuinely repeated pattern (e.g. edit-code
    then run-tests) accrues support and rises to the top; one-offs stay at 1.

    Marker-gated so each action is counted once ever. Returns how many
    sub-sequences it recorded this pass. No LLM call — pure counting."""
    records, max_id = store.actions_since_mined()
    if not records:
        return 0

    # Group successful tool calls by exchange, preserving order.
    by_exchange: dict[int, list[str]] = {}
    for r in records:
        if r["status"] != "ok" or r["exchange_id"] is None:
            continue
        by_exchange.setdefault(r["exchange_id"], []).append(r["tool_name"])

    recorded = 0
    for _eid, seq in by_exchange.items():
        # Collapse immediate repeats — "cursor_agent, cursor_agent" is the same
        # step, not a two-step workflow.
        collapsed = [t for i, t in enumerate(seq) if i == 0 or t != seq[i - 1]]
        if len(collapsed) < 2:
            continue
        for n in (2, 3):
            for i in range(len(collapsed) - n + 1):
                window = collapsed[i : i + n]
                store.record_procedure(json.dumps(window))
                recorded += 1

    store.advance_mined_marker(max_id)
    return recorded


def main() -> None:
    exchanges, max_id = store.exchanges_since_marker()
    if not exchanges:
        return

    try:
        provider = load_provider()
        response = provider.complete(
            messages=[Message(role="user", content=_build_extraction_prompt(exchanges))],
            system=_EXTRACTION_SYSTEM_PROMPT,
        )
    except Exception as exc:
        print(f"[memory] consolidation LLM call failed: {exc}", file=sys.stderr)
        return

    parsed = _parse_json(response.content)
    if isinstance(parsed, list):  # tolerate old bare-array shape
        parsed = {"facts": parsed, "relations": []}
    if not isinstance(parsed, dict):
        store.advance_consolidation_marker(max_id)
        return

    existing = store.all_memories()  # for dedup (includes embeddings)
    touched_entities: dict[int, str] = {}
    saved = 0

    for fact in parsed.get("facts", []):
        if not isinstance(fact, dict):
            continue
        mem_id, ent_ids = _store_fact(existing, fact)
        if mem_id is not None:
            saved += 1
        # remember entity names for summary refresh
        for name in fact.get("entities") or []:
            eid = store.get_or_create_entity(str(name).strip())
            if eid is not None:
                touched_entities[eid] = str(name).strip()

    # relations between entities
    for rel in parsed.get("relations", []):
        if not isinstance(rel, dict):
            continue
        a, b = rel.get("from"), rel.get("to")
        if not a or not b:
            continue
        ea, eb = store.get_or_create_entity(str(a).strip()), store.get_or_create_entity(str(b).strip())
        if ea and eb:
            store.add_relation(ea, eb, str(rel.get("kind") or "related_to").strip())

    # episodes — narrative arcs worth remembering as stories
    episodes_saved = 0
    for ep in parsed.get("episodes", []):
        if not isinstance(ep, dict):
            continue
        title = (ep.get("title") or "").strip()
        narrative = (ep.get("narrative") or "").strip()
        if not title or not narrative:
            continue
        outcome = (ep.get("outcome") or "").strip()
        ent_ids = []
        for name in ep.get("entities") or []:
            eid = store.get_or_create_entity(str(name).strip())
            if eid is not None:
                ent_ids.append(eid)
        emb = embed(f"{title}. {narrative} {outcome}")
        if store.insert_episode(title, narrative, outcome, emb, ent_ids, None, None) is not None:
            episodes_saved += 1

    # rolling per-entity summaries
    for eid, name in touched_entities.items():
        _refresh_entity_summary(provider, eid, name)

    # procedural learning — mine recurring tool-workflows from the action log
    mine_procedures()

    store.advance_consolidation_marker(max_id)
    print(
        f"[memory] consolidated {len(exchanges)} exchange(s): {saved} memor"
        f"{'y' if saved == 1 else 'ies'}, {len(touched_entities)} entit"
        f"{'y' if len(touched_entities) == 1 else 'ies'} touched, {episodes_saved} episode(s)",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
