"""Shared global memory: seed building, the on/off switch, tool filtering,
the core and per-request blocks, the database sync, core.run wiring, and the
read-only tool."""
from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path

import pytest

from orchestrator import global_memory as gm
from orchestrator.global_memory import build_seed

# ---------------------------------------------------------------- seed builder

_BEHAVIOUR = """# Merged
## Totals
- not a rule | rule | new | seen 9 | ev: #1
## verification & honesty
- Prove it ran before saying it works. | rule | new | seen 23 | ev: #1, #2
- Already in the prompt. | rule | covered | seen 40 | ev: #3
- Only seen once. | rule | new | seen 1 | ev: #4
- Disputed advice. | rule | partly — see Conflicts | seen 30 | ev: #5
- Lead with the verdict. | preference | partly (+ detail) | seen 4 | ev: #6
## other
### public sites and APIs (hold for any account)
- GitHub: prefer the REST API. | rule | new | seen 9 | ev: #7
## Conflicts
- this must never be read | rule | new | seen 99
"""

_TOOLS = """# Merged tools
### run_shell
- run_shell: has a fixed 60 s limit | still true | seen 35
- run_shell: guessed fact | unverifiable | seen 3
## Outdated
- task_status: old behaviour | still true | seen 2
"""

_SITES = """# Sites
## Totals (facts per host/app, sorted)
| a | 1 |
## mail.google.com (Gmail web UI and Gmail API) — 2
- free-text — Changing the subject while replying starts a new conversation. (L0; 4)
- structural, fragile — Message body selector `div[aria-label=Body]`. (L1; 2)
## Dropped
- owner's product site
"""

_RECIPES = """# Recipes
## Verification
1. **Prove a credential works** — after obtaining a key.
   1) Make one real authenticated call. 2) Only then report it working. (W; 4)
## Dropped (owner's own jobs / personal)
1. **Owner job** — nope.
"""


def _review(tmp_path: Path) -> Path:
    (tmp_path / "MERGED_behaviour.md").write_text(_BEHAVIOUR)
    (tmp_path / "MERGED_tools.md").write_text(_TOOLS)
    (tmp_path / "MERGED_sites_apps.md").write_text(_SITES)
    (tmp_path / "MERGED_recipes.md").write_text(_RECIPES)
    return tmp_path


def test_seed_keeps_only_confident_items(tmp_path):
    items = build_seed.build(_review(tmp_path))["items"]
    texts = [i["text"] for i in items]
    assert "Prove it ran before saying it works." in texts
    assert "Lead with the verdict." in texts
    for gone in ("Already in the prompt.", "Only seen once.", "Disputed advice.",
                 "this must never be read", "not a rule", "guessed fact", "old behaviour"):
        assert not any(gone in t for t in texts), gone
    # The other category's site facts become 'fact', the run_shell lesson a 'tool'.
    kinds = {i["text"]: i["kind"] for i in items}
    assert kinds["GitHub: prefer the REST API."] == "fact"
    assert kinds["run_shell: has a fixed 60 s limit"] == "tool"
    assert kinds["Lead with the verdict."] == "preference"


def test_seed_drops_fragile_site_facts_and_dropped_recipes(tmp_path):
    items = build_seed.build(_review(tmp_path))["items"]
    sites = [i for i in items if i["kind"] == "site"]
    assert [s["text"] for s in sites] == ["Changing the subject while replying starts a new conversation."]
    assert sites[0]["key"].startswith("mail.google.com")
    recipes = [i for i in items if i["kind"] == "recipe"]
    assert len(recipes) == 1 and "Prove a credential works" in recipes[0]["text"]
    assert "Owner job" not in json.dumps(items)


def test_seed_ids_are_stable(tmp_path):
    a = build_seed.build(_review(tmp_path))["items"]
    b = build_seed.build(_review(tmp_path))["items"]
    assert [i["id"] for i in a] == [i["id"] for i in b]


def test_conflicted_facts_are_kept_out():
    assert build_seed._conflicted("use the native value setter and dispatch input")
    assert build_seed._conflicted("CAPTCHAs cannot be solved")
    assert not build_seed._conflicted("Prove it ran before saying it works.")


# The shipped seed must never carry the owner's identity. Extend this list
# whenever a new personal identifier shows up in the review.
_PERSONAL = re.compile(
    r"harsh|orderly|cadsynq|doitaanya|ishita|veloxa|veloxy|examplecorp|"
    r"ap-south-1|\bi-0[0-9a-f]{6,}|@gmail\.com",
    re.I,
)
_HOME_PATH = re.compile(r"/Users/[A-Za-z]")  # case-sensitive: GitHub's /users/<u> API is fine


def test_shipped_seed_has_no_personal_identifiers():
    items = gm.load_seed()
    assert len(items) > 400
    leaks = [i["text"][:80] for i in items
             if _PERSONAL.search(i["text"] + " " + i.get("key", "")) or _HOME_PATH.search(i["text"])]
    assert leaks == []


# ---------------------------------------------------------------- switch

def test_enabled_follows_deployment_unless_overridden(monkeypatch):
    from orchestrator import deployment

    monkeypatch.delenv("AANYA_GLOBAL_MEMORY", raising=False)
    monkeypatch.setattr(deployment, "is_production", lambda: False)
    assert gm.enabled() is False
    monkeypatch.setattr(deployment, "is_production", lambda: True)
    assert gm.enabled() is True
    monkeypatch.setenv("AANYA_GLOBAL_MEMORY", "0")
    assert gm.enabled() is False
    monkeypatch.setattr(deployment, "is_production", lambda: False)
    monkeypatch.setenv("AANYA_GLOBAL_MEMORY", "1")
    assert gm.enabled() is True


# ---------------------------------------------------------------- blocks (no DB)

def _row(i, kind, cat, text, weight=5, key="", emb=None):
    return {"id": f"r{i}", "kind": kind, "category": cat, "key": key, "text": text,
            "weight": weight, "embedding": emb}


@pytest.fixture
def fake_rows(monkeypatch):
    rows = [
        _row(1, "rule", "verification & honesty", "Check the real artifact before saying done.", 30, emb=[1, 0, 0]),
        _row(2, "rule", "verification & honesty", "Delegate the change to `cursor_agent` and check its diff.", 25, emb=[0.9, 0.1, 0]),
        _row(3, "rule", "autonomy & asking", "Ask before sending anything outward.", 20, emb=[0, 1, 0]),
        _row(4, "rule", "browser", "Re-snapshot after navigation.", 50, emb=[0, 0, 1]),
        _row(5, "site", "sites", "Changing the subject starts a new thread.", 4,
             key="mail.google.com (Gmail web UI and Gmail API)", emb=[0, 0, 1]),
        _row(6, "tool", "browser_*", "browser_*: refs go stale.", 5, key="browser_*", emb=[0, 0, 1]),
    ]
    monkeypatch.setattr(gm, "_registered_tool_names", lambda: {"cursor_agent", "browser_click", "remember"})
    for r in rows:
        r["tools"] = gm._mentioned_tools(r)
    monkeypatch.setattr(gm._cache, "rows", lambda: rows)

    import numpy as np

    def similar(q_emb):
        out = []
        q = np.asarray(q_emb, dtype=float)
        for r in rows:
            v = np.asarray(r["embedding"], dtype=float)
            out.append((float(v @ q / (np.linalg.norm(v) * np.linalg.norm(q))), r))
        return sorted(out, key=lambda t: -t[0])

    monkeypatch.setattr(gm._cache, "similar", similar)
    monkeypatch.setenv("AANYA_GLOBAL_MEMORY", "1")
    return rows


def test_items_naming_an_unavailable_tool_are_skipped(fake_rows):
    owner = gm.core_block({"cursor_agent", "browser_click"})
    everyday = gm.core_block({"remember"})
    assert "cursor_agent" in owner
    assert "cursor_agent" not in everyday
    assert "Check the real artifact" in everyday


def test_core_block_is_behaviour_only_and_deterministic(fake_rows):
    block = gm.core_block({"cursor_agent"})
    assert block == gm.core_block({"cursor_agent"})
    assert "Re-snapshot after navigation." not in block  # browser mechanics: per request only
    # Priority order: verification before autonomy.
    assert block.index("Check the real artifact") < block.index("Ask before sending")
    assert block.startswith(gm._CORE_HEADER)


def test_core_block_empty_when_disabled(fake_rows, monkeypatch):
    monkeypatch.setenv("AANYA_GLOBAL_MEMORY", "0")
    assert gm.core_block({"cursor_agent"}) == ""
    assert gm.relevant_block("anything", {"cursor_agent"}) == ""


def test_relevant_block_finds_close_items_and_named_sites(fake_rows, monkeypatch):
    monkeypatch.setattr("orchestrator.memory.embeddings.embed", lambda q: [0, 0, 1])
    block = gm.relevant_block("reply to that thread in gmail", {"browser_click"})
    assert block.startswith(gm._RELEVANT_HEADER)
    assert "[mail.google.com" in block
    assert "refs go stale" in block
    # Items already in the core block are not repeated.
    assert "Check the real artifact" not in block


def test_browser_family_needs_a_browser_tool(fake_rows, monkeypatch):
    monkeypatch.setattr("orchestrator.memory.embeddings.embed", lambda q: [0, 0, 1])
    block = gm.relevant_block("navigate somewhere", {"remember"})
    assert "refs go stale" not in block


# ---------------------------------------------------------------- database sync

needs_db = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs DATABASE_URL")


@needs_db
def test_sync_upserts_and_deactivates(tmp_path):
    tag = uuid.uuid4().hex[:8]
    a = {"id": f"t{tag}a", "kind": "rule", "category": "verification & honesty", "key": "",
         "text": f"test rule A {tag}", "weight": 3}
    b = {**a, "id": f"t{tag}b", "text": f"test rule B {tag}"}
    seed = tmp_path / "seed.json"
    conn = None
    try:
        seed.write_text(json.dumps({"items": [a, b]}))
        s1 = gm.sync_from_seed(seed, embed=False)
        assert s1["upserted"] == 2
        seed.write_text(json.dumps({"items": [a]}))
        s2 = gm.sync_from_seed(seed, embed=False)
        assert s2["deactivated"] >= 1
        conn = gm._connect()
        with conn.cursor() as cur:
            cur.execute("SELECT id, active FROM global_memory WHERE id = ANY(%s) ORDER BY id", ([a["id"], b["id"]],))
            assert cur.fetchall() == [(a["id"], True), (b["id"], False)]
    finally:
        if conn is None:
            conn = gm._connect()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM global_memory WHERE id = ANY(%s)", ([a["id"], b["id"]],))
            # The test seed deactivated every other row; restore them.
            cur.execute("UPDATE global_memory SET active = TRUE WHERE id = ANY(%s)",
                        ([i["id"] for i in gm.load_seed()],))
        conn.commit()
        conn.close()
        gm._cache.invalidate()


# ---------------------------------------------------------------- core.run wiring

def test_core_run_puts_core_block_in_system_and_relevant_in_request(monkeypatch):
    from orchestrator import core
    from orchestrator.providers.base import Response

    captured = {}

    class P:
        def complete(self, messages, tools=None, system=None):
            captured["system"] = system
            captured["messages"] = messages
            return Response(content="ok", model="fake", tool_calls=[])

    monkeypatch.setattr(core, "load_provider", lambda *a, **k: P())
    monkeypatch.setattr(core, "detect_provider_override", lambda q: None)
    monkeypatch.setattr(core, "_gather_preflight", lambda *a, **k: (
        [], "", "", "", "", "", "", "", "", "GLOBAL-RELEVANT-LINE", ""))
    monkeypatch.setattr(gm, "core_block", lambda tools: "GLOBAL-CORE-BLOCK")
    for name in ("log_exchange", "merge_exchange_trace", "_flush_lessons", "_status"):
        monkeypatch.setattr(core, name, lambda *a, **k: None)
    monkeypatch.setattr(core, "should_consolidate", lambda: False)
    monkeypatch.setattr(core, "_looks_like_a_big_task", lambda *a, **k: False)
    assert core.run("what is 2+2") == "ok"
    assert "GLOBAL-CORE-BLOCK" in captured["system"]
    user_msg = captured["messages"][-1].content
    assert "GLOBAL-RELEVANT-LINE" in user_msg
    assert "GLOBAL-RELEVANT-LINE" not in captured["system"]


# ---------------------------------------------------------------- tool + policy

def test_tool_is_platform_class_and_reports_when_off(monkeypatch):
    from orchestrator.tools import global_knowledge as gk
    from orchestrator.tools import policy

    from orchestrator.tools.registry import _REGISTRY

    assert policy.classify(_REGISTRY["global_knowledge"]) == policy.PLATFORM
    monkeypatch.setenv("AANYA_GLOBAL_MEMORY", "0")
    assert "not active" in gk._global_knowledge("anything")
    assert gk._global_knowledge("").startswith("error")


def test_tool_returns_matches(fake_rows, monkeypatch):
    from orchestrator.tools import global_knowledge as gk

    monkeypatch.setattr("orchestrator.memory.embeddings.embed", lambda q: [1, 0, 0])
    monkeypatch.setattr(gk, "global_memory", gm)
    out = gk._global_knowledge("how do I prove it is done")
    assert "Check the real artifact" in out
    assert gk._global_knowledge("x", kind="bogus").startswith("error")


def test_knowledge_list_is_read_as_facts_and_skips_stats(tmp_path):
    from orchestrator.global_memory import build_seed

    f = tmp_path / "MERGED_knowledge.md"
    f.write_text("# k\n## deploy & infra\n- A reverse proxy reload keeps open connections. | seen 3 | ev: 1, 2\n"
                 "## stats\n- items read: 10\n")
    items = build_seed.knowledge(f)
    assert [(i["kind"], i["category"], i["weight"]) for i in items] == [("fact", "deploy & infra", 3)]
    assert build_seed.knowledge(tmp_path / "absent.md") == []
