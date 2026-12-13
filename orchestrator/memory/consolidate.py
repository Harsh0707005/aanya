"""Distills recent exchanges into durable long-term memory — now graph-aware.

Beyond extracting atomic facts, each pass: attaches facts to entities (creating
entities/aliases/relations), dedups against existing memories (skip near-
duplicates, supersede contradicted ones), records provenance + confidence, and
rewrites each touched entity's rolling summary. It also runs light maintenance
every pass: dedupes near-identical episodic narratives (skip a repeat rather
than pile up the same story retold), merges near-duplicate mined lessons and
procedures (free text and legacy-formatted step lists can drift apart without
being byte-identical), and moves old, rarely-used memories into the archive
tier (still searchable on demand, excluded from the default per-turn context).

Not run inline — see trigger_background_consolidation().
Runnable directly: `python -m orchestrator.memory.consolidate`.
"""

import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

from ..config import load_provider
from ..providers.base import Message
from . import learning_gate, store
from .embeddings import embed
from .redact import looks_volatile

_CONSOLIDATION_THRESHOLD = 5
_MEMORY_TYPES = {"user", "project", "feedback", "reference"}
_REPO_ROOT = Path(__file__).resolve().parents[2]

_DEDUP_SIMILARITY = 0.90  # >= this vs an existing memory -> treat as duplicate
_EPISODE_DEDUP_SIMILARITY = 0.92  # >= this vs an existing episode's narrative -> skip as a repeat

# Cold-storage tier: memories older than this with barely-any access get
# archived (still searchable on demand, excluded from default context).
_ARCHIVE_OLDER_THAN_DAYS = 90
_ARCHIVE_MAX_ACCESS_COUNT = 0

_EXTRACTION_SYSTEM_PROMPT = """\
You review recent question/answer exchanges between a user and their personal assistant and extract durable, worth-remembering knowledge — the way a sharp human assistant builds up a picture of someone and their world, connecting things over time rather than keeping a flat list.

Return ONLY a JSON object (no prose before/after) with two keys: "facts" and "relations".

"facts": array of durable facts. Each: {
  "type": "user" | "project" | "feedback" | "reference",
  "content": "the fact as a standalone sentence that makes sense without this conversation",
  "confidence": 0.0-1.0  (1.0 = the user stated it explicitly; lower = you inferred it),
  "entities": ["Canonical Name", ...]  (the real-world things this fact is about — a person, project, company, service, place, tool; use the fullest proper name you can, e.g. "Bistro & Co." not "the food thing"),
  "aliases": {"Canonical Name": ["informal way the user referred to it", ...]}  (optional: casual/short references so a vague mention resolves later; omit if none),
  "source": 1  (the number of the exchange below this fact mainly comes from)
}

Types:
- "user": who the user is, their role, preferences, how they like to work.
- "project": ongoing work, goals, decisions, context needed to interpret a FUTURE request.
- "feedback": a correction the user gave, or an approach confirmed correct — durable guidance.
- "reference": where other information lives ("bugs are tracked in X").

"relations": array of edges between entities you're confident about. Each: {"from": "Entity A", "to": "Entity B", "kind": "short verb phrase, e.g. uses / part_of / works_on / integrates_with"}. Omit (empty array) if none are clear.

"episodes": array of coherent work-arcs / stories worth remembering AS a narrative — a debugging session, building a feature, making a decision, solving a problem together. Each: {"title": "self-explanatory short title", "narrative": "2-4 sentences telling what happened, with a beginning and an end", "outcome": "how it ended / what was achieved or decided", "entities": ["Entity", ...]}. This is the "remember when we fixed that payment thing" layer. ONLY include an episode when the exchanges genuinely form a memorable arc — for casual or trivial Q&A, return an empty array. Most small batches have no episode.

"lessons": array of durable HOW-TO knowledge learned from the tool calls shown below — the pathway that finally worked, so it doesn't have to be rediscovered by trial and error next time. Each: {"tool": "the tool name it applies to", "lesson": "one imperative sentence: to do X with this tool, do Y"}. Extract one when the calls show a non-obvious multi-step pathway (call A to start something, then poll B for its result), a parameter shape that had to be gotten right, or an approach that failed and the one that replaced it. Write it GENERALLY — about the method, never about the one instance it happened to run against. Return an empty array if the calls were routine and taught nothing.

Do NOT extract:
- One-off factual answers ("user asked what 5*5 is") — not durable, not about the user.
- Anything easily re-derived by running a tool again.
- Ephemeral in-progress state with no lasting relevance.
- Live integration inventories: which accounts/boards/calendars are linked, auth/login status, "what's currently connected" — those change and must be re-fetched live via the tool's list action, never stored.
- Anything an existing similar memory already covers.

CRITICAL — durable knowledge only, never live values. Record HOW something is done and WHAT things are (a method, a pathway, an identifier that persists, where an app is installed). NEVER record a value that is only true right now: API tokens, keys, passwords, IP addresses, session/command ids, current status (running/stopped/up/down), counts of unread things, or anything you would have to re-check to trust. Those go stale immediately and would later be reported as fact when they are wrong. If a fact would need re-verifying to be trusted, leave it out.

If nothing is worth remembering, return {"facts": [], "relations": [], "episodes": [], "lessons": []} — that's the common case, don't force entries.
"""

_SUMMARY_SYSTEM_PROMPT = """\
You maintain a one-paragraph running summary of a single entity (a person, project, company, service, etc.) for a personal assistant's memory. Given the entity's name and the current known facts about it, write a concise, up-to-date paragraph (2-4 sentences) capturing what it is and its current state — the kind of thing that answers "what's the deal with X" at a glance. Plain text only, no lists or preamble. If facts conflict, prefer the most recent/most confident.
"""


_MAX_ACTIONS_IN_PROMPT = 60


def _build_extraction_prompt(exchanges: list[dict]) -> str:
    """Show the extractor the tool calls, not just the question and answer.

    The reusable knowledge — which pathway worked, which parameters were
    required, what had to be polled — exists only in the calls. Feeding just
    query/response (the original behaviour) meant every hard-won pathway was
    invisible to memory and got rediscovered from scratch on the next request.
    """
    parts = []
    actions_by_exchange: dict[int, list[dict]] = {}
    ids = [ex["id"] for ex in exchanges if ex.get("id") is not None]
    if ids:
        for a in store.actions_for_exchanges(ids):
            actions_by_exchange.setdefault(a["exchange_id"], []).append(a)

    shown = 0
    for i, ex in enumerate(exchanges, 1):
        block = [f"{i}. User asked: {ex['query']}\n   Assistant answered: {ex['response']}"]
        for a in actions_by_exchange.get(ex.get("id"), []):
            if shown >= _MAX_ACTIONS_IN_PROMPT:
                break
            shown += 1
            flag = "" if a["status"] == "ok" else f" [{a['status']}]"
            line = f"   - called {a['tool_name']}({a['args_preview'] or ''}){flag}"
            if a.get("result_preview"):
                line += f"\n     -> {a['result_preview'][:300]}"
            block.append(line)
        parts.append("\n".join(block))
    return "Recent exchanges (with the tool calls made):\n\n" + "\n\n".join(parts)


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


def _exchange_had_errors(exchange_id: int, user_id=None) -> bool:
    """Whether any tool call of this exchange failed. Runs outside the
    per-user grouping, so bind the exchange's OWN user: the action reads are
    scoped, and an unbound call would look only at the owner's rows."""
    from .. import user_scope

    try:
        with user_scope.acting_as(user_id):
            return any(a.get("status") != "ok" for a in store.actions_for_exchanges([exchange_id]))
    except Exception:
        return False


def should_consolidate() -> bool:
    exchanges, _max_id = store.exchanges_since_marker()
    return len(exchanges) >= _CONSOLIDATION_THRESHOLD


_spawn_lock = threading.Lock()
_last_child = None
_last_spawn_at = 0.0
_MIN_SPAWN_GAP_S = 60.0


def trigger_background_consolidation() -> None:
    """Spawn a fully detached process so the current call is never delayed.

    At most ONE child at a time, and never two within a minute: after a burst
    of turns every turn's end satisfies should_consolidate() until the marker
    advances, and spawning a full Python process per turn (30 in a minute in
    the 2026-11-09 load test) cost more CPU than the turns themselves. One
    child drains the whole backlog anyway."""
    global _last_child, _last_spawn_at
    with _spawn_lock:
        if _last_child is not None and _last_child.poll() is None:
            return
        if time.monotonic() - _last_spawn_at < _MIN_SPAWN_GAP_S:
            return
        try:
            _last_child = subprocess.Popen(
                [sys.executable, "-m", "orchestrator.memory.consolidate"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                cwd=str(_REPO_ROOT),
            )
            _last_spawn_at = time.monotonic()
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


# Two memories of the SAME type about the SAME entity that read as paraphrases
# of each other are one fact, not two. The global 0.90 bar catches
# near-identical wording; paraphrased summaries of one person (eight variants
# of "X is a PhD candidate in ..." were live at once) sit around 0.80-0.90 and
# slipped past it. Within one entity the bar is lower, and the newer wording
# supersedes the older — the old row is kept for history, never deleted.
_SAME_ENTITY_DEDUP_SIMILARITY = 0.84


def _fact_entity_ids(fact: dict) -> set[int]:
    """Entity ids this fact names — resolved canonically, never created here."""
    ids: set[int] = set()
    for name in fact.get("entities") or []:
        eid = store.find_entity_canonical(str(name).strip())
        if eid is not None:
            ids.add(eid)
    return ids


def _store_fact(
    existing: list[dict] | None,
    fact: dict,
    source_exchange_id: int | None = None,
    entity_index: dict[int, set[int]] | None = None,
) -> tuple[int | None, set[int]]:
    """Insert one fact with dedup + supersession. Returns (memory_id or None if
    skipped as a pure duplicate, set of entity_ids it was attached to).

    `source_exchange_id` is the provenance stamp (which exchange this came
    from). `entity_index` maps existing memory id -> entity ids, enabling the
    stricter same-entity paraphrase check; without it only the global bar
    applies.

    ``existing=None`` means "dedup against the nearest memories only": the
    candidates come from the vector index (store.nearest_memories) instead of
    a full all_memories() snapshot — one ANN query instead of loading every
    embedding (46 MB at ~8k memories). Right for a single fact saved mid-turn
    (the `remember` tool, an outcome lesson); a batch pass keeps passing its
    shared snapshot so facts also dedup against each other."""
    content = (fact.get("content") or "").strip()
    type_ = fact.get("type")
    if not content or type_ not in _MEMORY_TYPES:
        return None, set()
    # Enforce the durable-only rule in code, not just in the prompt: a fact
    # carrying a live value (token, IP, current status) must never be written,
    # because it would later be recalled and stated as current fact when it has
    # already changed. Erring toward forgetting costs one tool call; erring
    # toward remembering costs a confidently wrong answer.
    if looks_volatile(content):
        return None, set()
    try:
        confidence = float(fact.get("confidence", 0.7))
    except (TypeError, ValueError):
        confidence = 0.7
    confidence = max(0.0, min(1.0, confidence))

    embedding = embed(content)
    if embedding is None:
        return None, set()
    if existing is None:
        existing = store.nearest_memories(embedding, limit=60) or store.all_memories()

    # Dedup / supersession against existing memories: the BEST match, not the
    # first one over the bar. Same type + shared entity lowers the bar so a
    # paraphrase of an existing fact about that entity replaces it.
    fact_ents = _fact_entity_ids(fact) if entity_index else set()
    best: tuple[float, dict] | None = None
    for m in existing:
        if not m.get("embedding"):
            continue
        sim = _cosine(embedding, m["embedding"])
        bar = _DEDUP_SIMILARITY
        if (
            fact_ents
            and m.get("type") == type_
            and entity_index is not None
            and fact_ents & entity_index.get(m["id"], set())
        ):
            bar = _SAME_ENTITY_DEDUP_SIMILARITY
        if sim >= bar and (best is None or sim > best[0]):
            best = (sim, m)
    if best is not None:
        sim, m = best
        # Same content -> pure duplicate, skip. Different-but-very-close ->
        # the new one supersedes the old (keep old for history).
        if content.strip().lower() == (m["content"] or "").strip().lower():
            return None, set()
        new_id = store.insert_memory(type_, content, embedding, confidence, source_exchange_id)
        if new_id is not None:
            store.supersede_memory(m["id"], new_id)
            m["embedding"] = None  # superseded: never a dedup target again this pass
        _attach = _attach_entities(new_id, fact)
        if new_id is not None:
            existing.append({"id": new_id, "content": content, "type": type_, "embedding": embedding})
            if entity_index is not None:
                entity_index[new_id] = set(_attach)
        return new_id, _attach

    new_id = store.insert_memory(type_, content, embedding, confidence, source_exchange_id)
    if new_id is None:
        return None, set()
    existing.append({"id": new_id, "content": content, "type": type_, "embedding": embedding})
    attached = _attach_entities(new_id, fact)
    if entity_index is not None:
        entity_index[new_id] = set(attached)
    return new_id, attached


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


_ACTION_RE = re.compile(r"\baction=([A-Za-z0-9_.\-]+)")
_OPERATION_RE = re.compile(r"\boperation=([A-Za-z0-9_.\-]+)")


def _step_label(record: dict) -> str:
    """Name one step of a workflow.

    The tool name alone is far too coarse: most real pathways run entirely
    through a single multi-action tool, so a sequence of them looks like one
    repeated step and carries no information. Including the specific operation
    (`action=` / `operation=` in the recorded arguments) is what turns
    "aws_integration, aws_integration" into a reusable recipe. Falls back to
    the bare tool name for single-purpose tools.
    """
    tool = record.get("tool_name") or "tool"
    args = record.get("args_preview") or ""
    action = _ACTION_RE.search(args)
    operation = _OPERATION_RE.search(args)
    parts = [p.group(1) for p in (action, operation) if p]
    return f"{tool}({'.'.join(parts)})" if parts else tool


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
    owner_of: dict[int, object] = {}  # exchange id -> the user whose calls these are
    for r in records:
        if r["status"] != "ok" or r["exchange_id"] is None:
            continue
        by_exchange.setdefault(r["exchange_id"], []).append(_step_label(r))
        owner_of.setdefault(r["exchange_id"], r.get("user_id"))

    recorded = 0
    for _eid, seq in by_exchange.items():
        # Collapse immediate repeats of the SAME STEP — polling one operation
        # four times is still one step. Because a step now carries its action,
        # a genuine pathway through a single tool (send a command, then poll a
        # different operation for the result) survives instead of collapsing to
        # one useless entry, which is what made earlier mining produce nothing
        # but bare tool names.
        collapsed = [t for i, t in enumerate(seq) if i == 0 or t != seq[i - 1]]
        if len(collapsed) < 2:
            continue
        # Mining runs once, system-wide, outside any request — so bind each
        # exchange's OWN user while recording. Without this every user's tool
        # sequences were counted into the owner's procedures (and surfaced in
        # the owner's prompt), and the other users learned nothing.
        from .. import user_scope

        with user_scope.acting_as(owner_of.get(_eid)):
            for n in (2, 3):
                for i in range(len(collapsed) - n + 1):
                    window = collapsed[i : i + n]
                    store.record_procedure(json.dumps(window))
                    recorded += 1

    store.advance_mined_marker(max_id)
    return recorded


def main() -> None:
    # Only one consolidation at a time, process-wide. Overlapping runs both
    # read the same backlog and both extract the same facts, and cannot dedup
    # against each other (each snapshots all_memories() once, up front). See
    # store.consolidation_lock for the incident this prevents.
    with store.consolidation_lock() as may_run:
        if not may_run:
            print(
                "[memory] another consolidation is already running — skipping "
                "(the marker has not advanced, so this backlog is not lost)",
                file=sys.stderr,
            )
            return
        _consolidate()


def _consolidate() -> None:
    """Consolidate unconsolidated exchanges, grouped by ``user_id``.

    Each group's derived memories/entities/episodes/lessons are written under
    ``user_scope.acting_as`` for that user (NULL / legacy rows → owner), so a
    non-owner's chats can never be stamped into the owner's memory space.
    The global ``memory_state.consolidated_through_id`` marker only advances
    past an id once every group's rows up to that id have been processed —
    a failed group never skips another user's earlier backlog.
    """
    from collections import defaultdict

    from .. import user_scope

    exchanges, _batch_max = store.exchanges_since_marker()
    if not exchanges:
        return

    # Novelty gate: a scheduled/watcher run repeats the same request text every
    # time; only its first run, or a run that hit a tool error, carries anything
    # new to extract. Quiet repeats are counted as processed (so the marker
    # advances past them) but never reach the extractor — see learning_gate.
    skipped_ids: set[int] = set()
    kept: list[dict] = []
    for ex in exchanges:
        if learning_gate.never_learn(ex.get("source")):
            skipped_ids.add(ex["id"])
            continue
        if learning_gate.is_repeating_source(ex.get("source")):
            errs = _exchange_had_errors(ex["id"], ex.get("user_id"))
            from .. import user_scope as _us

            with _us.acting_as(ex.get("user_id")):  # the gate keys on the user
                learn = learning_gate.should_learn(
                    ex.get("source"), ex.get("query") or "", had_errors=errs,
                    kind="consolidate", exchange_id=ex["id"],
                )
            if not learn:
                skipped_ids.add(ex["id"])
                continue
        kept.append(ex)
    if skipped_ids:
        print(f"[memory] consolidation: skipped {len(skipped_ids)} quiet repeat run(s) of a scheduled/watcher request",
              file=sys.stderr)

    groups: dict[object, list[dict]] = defaultdict(list)
    for ex in kept:
        # None (pre-accounts / unstamped) shares the owner bucket.
        groups[ex.get("user_id")].append(ex)

    provider = None
    if groups:
        try:
            provider = load_provider()
        except Exception as exc:
            print(f"[memory] consolidation LLM call failed: {exc}", file=sys.stderr)
            return

    processed_ids: set[int] = set(skipped_ids)
    totals = {
        "exchanges": 0,
        "saved": 0,
        "entities": 0,
        "episodes": 0,
        "episodes_dup": 0,
        "lessons": 0,
        "lessons_merged": 0,
        "procedures_merged": 0,
        "archived": 0,
        "procedures_mined": 0,
    }

    for raw_uid, group in groups.items():
        acting = raw_uid if raw_uid is not None else user_scope.OWNER_USER_ID
        try:
            with user_scope.acting_as(acting):
                ok, stats = _consolidate_group(provider, group)
        except Exception as exc:
            print(
                f"[memory] consolidation failed for user {acting}: {exc}",
                file=sys.stderr,
            )
            ok, stats = False, {}
        if ok:
            processed_ids.update(ex["id"] for ex in group)
            for k, v in stats.items():
                totals[k] = totals.get(k, 0) + v

    # Procedural mining uses a single global marker — run once after groups,
    # not per-user (or the first group would consume the whole action backlog).
    if processed_ids:
        try:
            totals["procedures_mined"] = mine_procedures()
        except Exception as exc:
            print(f"[memory] procedure mining failed: {exc}", file=sys.stderr)

    # Safe marker: largest M such that every backlog id ≤ M was processed.
    new_marker = None
    for eid in sorted(ex["id"] for ex in exchanges):
        if eid not in processed_ids:
            break
        new_marker = eid
    if new_marker is not None:
        store.advance_consolidation_marker(new_marker)

    if processed_ids:
        print(
            f"[memory] consolidated {totals['exchanges']} exchange(s) across "
            f"{len(groups)} user group(s): {totals['saved']} memor"
            f"{'y' if totals['saved'] == 1 else 'ies'}, {totals['entities']} entit"
            f"{'y' if totals['entities'] == 1 else 'ies'} touched, "
            f"{totals['episodes']} episode(s) ({totals['episodes_dup']} dup skipped), "
            f"{totals['lessons']} lesson(s); maintenance: "
            f"{totals['lessons_merged']} lesson(s)/{totals['procedures_merged']} "
            f"procedure(s) deduped, {totals['archived']} memor"
            f"{'y' if totals['archived'] == 1 else 'ies'} archived"
            + (
                f"; marker→{new_marker}"
                if new_marker is not None
                else "; marker unchanged (incomplete groups)"
            ),
            file=sys.stderr,
        )


def _consolidate_group(provider, exchanges: list[dict]) -> tuple[bool, dict]:
    """Run extraction + store for one user's exchange group.

    Returns (success, stats). success=False means the LLM call failed — the
    caller's marker must NOT treat these exchange ids as processed.
    """
    stats = {
        "exchanges": len(exchanges),
        "saved": 0,
        "entities": 0,
        "episodes": 0,
        "episodes_dup": 0,
        "lessons": 0,
        "lessons_merged": 0,
        "procedures_merged": 0,
        "archived": 0,
        "procedures_mined": 0,
    }
    try:
        response = provider.complete(
            messages=[Message(role="user", content=_build_extraction_prompt(exchanges))],
            system=_EXTRACTION_SYSTEM_PROMPT,
        )
    except Exception as exc:
        print(f"[memory] consolidation LLM call failed: {exc}", file=sys.stderr)
        return False, stats

    parsed = _parse_json(response.content)
    if isinstance(parsed, list):  # tolerate old bare-array shape
        parsed = {"facts": parsed, "relations": []}
    if not isinstance(parsed, dict):
        # Nothing extractable — still count as processed so we don't retry forever.
        return True, stats

    existing = store.all_memories()  # for dedup (includes embeddings); scoped
    entity_index = store.entities_for_memories([m["id"] for m in existing])
    entity_index = {k: set(v) for k, v in entity_index.items()}
    touched_entities: dict[int, str] = {}
    saved = 0
    exchange_ids = [ex["id"] for ex in exchanges if ex.get("id") is not None]
    fallback_source = max(exchange_ids) if exchange_ids else None

    for fact in parsed.get("facts", []):
        if not isinstance(fact, dict):
            continue
        src = fallback_source
        try:
            n = int(fact.get("source"))
            if 1 <= n <= len(exchanges) and exchanges[n - 1].get("id") is not None:
                src = exchanges[n - 1]["id"]
        except (TypeError, ValueError):
            pass
        mem_id, ent_ids = _store_fact(existing, fact, source_exchange_id=src, entity_index=entity_index)
        if mem_id is not None:
            saved += 1
        for name in fact.get("entities") or []:
            eid = store.get_or_create_entity(str(name).strip())
            if eid is not None:
                touched_entities[eid] = str(name).strip()

    for rel in parsed.get("relations", []):
        if not isinstance(rel, dict):
            continue
        a, b = rel.get("from"), rel.get("to")
        if not a or not b:
            continue
        ea, eb = store.get_or_create_entity(str(a).strip()), store.get_or_create_entity(str(b).strip())
        if ea and eb:
            store.add_relation(ea, eb, str(rel.get("kind") or "related_to").strip())

    existing_episodes = store.all_episodes()  # scoped
    episodes_saved = 0
    episodes_skipped_dup = 0
    for ep in parsed.get("episodes", []):
        if not isinstance(ep, dict):
            continue
        title = (ep.get("title") or "").strip()
        narrative = (ep.get("narrative") or "").strip()
        if not title or not narrative:
            continue
        outcome = (ep.get("outcome") or "").strip()
        emb = embed(f"{title}. {narrative} {outcome}")
        if emb is not None and any(
            e.get("embedding") and _cosine(emb, e["embedding"]) >= _EPISODE_DEDUP_SIMILARITY
            for e in existing_episodes
        ):
            episodes_skipped_dup += 1
            continue
        ent_ids = []
        for name in ep.get("entities") or []:
            eid = store.get_or_create_entity(str(name).strip())
            if eid is not None:
                ent_ids.append(eid)
        new_id = store.insert_episode(title, narrative, outcome, emb, ent_ids, None, None)
        if new_id is not None:
            episodes_saved += 1
            if emb is not None:
                existing_episodes.append({"id": new_id, "embedding": emb})

    lessons_saved = 0
    for lesson in parsed.get("lessons", []):
        if not isinstance(lesson, dict):
            continue
        tool = (lesson.get("tool") or "").strip()
        text = (lesson.get("lesson") or "").strip()
        if not tool or not text:
            continue
        if looks_volatile(text):
            continue
        store.record_lesson(tool, text)
        lessons_saved += 1

    for eid, name in touched_entities.items():
        _refresh_entity_summary(provider, eid, name)

    lessons_merged = store.dedupe_lessons()
    procedures_merged = store.dedupe_procedures()
    archived = store.archive_stale_memories(
        older_than_days=_ARCHIVE_OLDER_THAN_DAYS, max_access_count=_ARCHIVE_MAX_ACCESS_COUNT
    )
    from . import hygiene

    cleaned = hygiene.run()

    stats.update({
        "saved": saved,
        "entities": len(touched_entities),
        "episodes": episodes_saved,
        "episodes_dup": episodes_skipped_dup,
        "lessons": lessons_saved,
        "lessons_merged": lessons_merged,
        "procedures_merged": procedures_merged,
        "archived": archived,
        **cleaned,
        "procedures_mined": 0,
    })
    return True, stats


if __name__ == "__main__":
    main()
