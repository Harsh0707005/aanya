"""Teaching aanya the same thing twice should CONSOLIDATE, not fragment.

A real incident: one taught Taskboard demonstration plus two live-capture runs
left SIX overlapping workflows for one site, so retrieval surfaced a different
partial one each turn and aanya applied the taught order inconsistently. The
fix mirrors the memory layer's own precedent — a shared target (site/app)
lowers the dedup bar, and the newest teaching supersedes the older one.
"""
from __future__ import annotations

from orchestrator.workflows import rules
from orchestrator.learn import persist


def _emb(*weights):
    # tiny hand-built vectors so cosine is exact and deterministic (no network)
    return list(weights)


def test_target_tokens_pull_host_and_app():
    t = rules.target_tokens("Run a task on taskboard.examplelab.ai in Opera GX")
    assert "taskboard.examplelab.ai" in t
    # www is stripped so both forms match
    assert rules.target_tokens("see www.taskboard.examplelab.ai") == {"taskboard.examplelab.ai"}
    # plain prose with no host/app yields nothing
    assert rules.target_tokens("just click the button and wait") == set()


def test_shared_target_lowers_the_bar_to_merge():
    existing = [{
        "id": 1, "title": "Claim a task on Taskboard",
        "description": "Open and claim a task on taskboard.examplelab.ai",
        "description_embedding": _emb(1.0, 0.0, 0.0),
    }]
    # a new workflow only ~0.6 similar, but SAME site -> treated as the same procedure
    new_emb = _emb(0.6, 0.8, 0.0)  # cosine with (1,0,0) = 0.6
    assert abs(rules.cosine(new_emb, existing[0]["description_embedding"]) - 0.6) < 1e-6
    dup = rules.redundant_workflow(new_emb, "Run a task on taskboard.examplelab.ai in the taught order", existing)
    assert dup is not None and dup["id"] == 1


def test_same_similarity_but_different_site_is_not_merged():
    existing = [{
        "id": 2, "title": "Claim a task on Taskboard",
        "description": "Open and claim a task on taskboard.examplelab.ai",
        "description_embedding": _emb(1.0, 0.0, 0.0),
    }]
    new_emb = _emb(0.6, 0.8, 0.0)  # same 0.6 cosine as above
    # no shared target -> needs the high plain bar (0.88), so 0.6 is NOT a dup
    dup = rules.redundant_workflow(new_emb, "Reset a pod on render.com", existing)
    assert dup is None


def test_never_supersedes_a_sibling_from_the_same_exchange():
    existing = [{
        "id": 3, "title": "Claim a task on Taskboard",
        "description": "claim a task on taskboard.examplelab.ai",
        "description_embedding": _emb(1.0, 0.0, 0.0),
        "source_exchange_id": 999,
    }]
    new_emb = _emb(1.0, 0.0, 0.0)  # identical
    dup = rules.redundant_workflow(new_emb, "another procedure on taskboard.examplelab.ai", existing,
                                   exclude_source_exchange_id=999)
    assert dup is None  # same exchange: a task with two real procedures keeps both


def test_learn_merges_same_site_procedures_into_one():
    procs = [
        {"title": "Claim a task", "where": "taskboard.examplelab.ai",
         "steps": [{"tool": "desktop_control", "arguments": {"action": "click_element"}}],
         "steps_text": ["open the task", "click Claim"], "params": []},
        {"title": "Run a task in the taught order", "where": "https://taskboard.examplelab.ai/x",
         "steps": [{"tool": "desktop_control", "arguments": {"action": "click_element"}}],
         "steps_text": ["unpin", "scroll", "Questions", "Run"], "params": []},
        {"title": "Unrelated thing", "where": "render.com",
         "steps": [{"tool": "run_shell", "arguments": {"command": "echo hi"}}],
         "steps_text": ["run it"], "params": []},
    ]
    merged = persist._merge_procedures(procs)
    # the two taskboard procedures collapse to one; render stays separate
    assert len(merged) == 2
    star = [m for m in merged if "taskboard" in (m.get("where") or "")][0]
    assert len(star["steps"]) == 2                      # both procedures' steps combined, in order
    assert star["steps_text"][:2] == ["open the task", "click Claim"]
    assert "unpin" in star["steps_text"]


def test_learn_leaves_a_lone_procedure_untouched():
    procs = [{"title": "One thing", "where": "taskboard.examplelab.ai",
              "steps": [{"tool": "run_shell", "arguments": {"command": "x"}}],
              "steps_text": ["do x"], "params": []}]
    assert len(persist._merge_procedures(procs)) == 1
