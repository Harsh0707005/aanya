"""Structured, token-budgeted memory context assembly (orchestrator/memory/
context_budget.py). Pure Python, no database needed — these test the budget/
dedup/ordering logic in isolation from retrieval itself."""

from __future__ import annotations

from orchestrator.memory import context_budget as cb


def _hit(content, type_="user", confidence=0.9, entity_ids=None):
    return {"content": content, "type": type_, "confidence": confidence, "entity_ids": entity_ids or []}


def test_empty_inputs_produce_empty_block():
    assert cb.assemble([], [], []) == ""


def test_entity_summaries_lead_then_hits_then_episodes():
    summaries = [{"id": 1, "type": "project", "name": "Bistro", "summary": "A food delivery project."}]
    hits = [_hit("Bistro uses Stripe for payments.")]
    episodes = [{"title": "Fixed the payment bug", "narrative": "Debugged a Stripe webhook.", "outcome": "Fixed."}]
    block = cb.assemble(summaries, hits, episodes)
    i_summary = block.index("Bistro: A food delivery project.")
    i_hit = block.index("Bistro uses Stripe")
    i_episode = block.index("Relevant past episodes")
    assert i_summary < i_hit < i_episode


def test_low_confidence_hit_is_marked_unconfirmed():
    block = cb.assemble([], [_hit("Maybe true.", confidence=0.4)], [])
    assert "unconfirmed" in block


def test_high_confidence_hit_is_not_marked_unconfirmed():
    block = cb.assemble([], [_hit("Definitely true.", confidence=0.95)], [])
    assert "unconfirmed" not in block


def test_per_entity_cap_limits_how_many_memories_one_entity_contributes():
    # One heavily-linked entity (id=1) has 6 memories; a cap of 3 should mean
    # only the first 3 make it in, so a heavily-connected thing can't crowd
    # out everything else in the budget.
    hits = [_hit(f"fact {i} about entity one", entity_ids=[1]) for i in range(6)]
    block = cb.assemble([], hits, [])
    included = sum(1 for i in range(6) if f"fact {i} about entity one" in block)
    assert included == cb._MAX_PER_ENTITY


def test_per_entity_cap_does_not_limit_unrelated_entities():
    hits = (
        [_hit(f"fact {i} about entity one", entity_ids=[1]) for i in range(6)]
        + [_hit("fact about entity two", entity_ids=[2])]
    )
    block = cb.assemble([], hits, [])
    assert "fact about entity two" in block


def test_hits_with_no_entity_ids_are_never_capped():
    hits = [_hit(f"standalone fact {i}") for i in range(10)]
    block = cb.assemble([], hits, [])
    for i in range(10):
        assert f"standalone fact {i}" in block


def test_respects_token_budget_and_drops_the_tail():
    # A tiny budget should only fit the first line or two, not everything.
    hits = [_hit("x" * 200) for _ in range(20)]
    block = cb.assemble([], hits, [], max_tokens=100)
    assert cb._approx_tokens(block) <= 100 + cb._approx_tokens(hits[0]["content"]) + 20
    # Definitely didn't fit all 20 oversized hit lines.
    included_lines = [ln for ln in block.split("\n") if ln.startswith("- (user)")]
    assert len(included_lines) < 20


def test_first_line_is_let_through_even_if_it_alone_exceeds_the_budget():
    # A budget smaller than even one real line must not produce an empty
    # block — the caller asked for *something* useful, not nothing.
    hits = [_hit("a fact that is definitely longer than the tiny budget given")]
    block = cb.assemble([], hits, [], max_tokens=5)
    assert "a fact that is definitely longer" in block


def test_episode_block_is_all_or_nothing_not_trimmed_mid_narrative():
    hits = [_hit("short fact")]
    episodes = [{"title": "T", "narrative": "N" * 50, "outcome": "O"}]
    # Just enough budget for the hit, nowhere near enough for the episode.
    block = cb.assemble([], hits, episodes, max_tokens=cb._approx_tokens("- (user) short fact") + 2)
    assert "short fact" in block
    assert "Relevant past episodes" not in block


def test_episode_without_outcome_omits_the_outcome_clause():
    episodes = [{"title": "T", "narrative": "N", "outcome": ""}]
    block = cb.assemble([], [], episodes)
    assert "Outcome:" not in block
