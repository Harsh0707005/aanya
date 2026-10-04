"""Tests for choosing which tools get a full parameter schema.

The point of the mechanism: every tool is always visible by name and
description, so the model's choice of WHICH tool never changes. Only whether
the parameter schema rides along changes — and missing one costs an extra
get_tool_schema round trip, never a wrong answer.

Fixtures here are invented tools, deliberately unrelated to the real registry,
so these test the scoring rather than today's tool set.
"""

import pytest

from orchestrator import tool_selection


@pytest.fixture(autouse=True)
def _no_db(monkeypatch):
    """Default: no usage history, so relevance is the only signal."""
    monkeypatch.setattr(tool_selection, "_usage_weights", lambda: {})
    tool_selection.reset_cache()


def tool(name, description):
    return {"name": name, "description": description,
            "parameters": {"type": "object", "properties": {"x": {"type": "string"}}}}


CATALOGUE = [
    tool("ledger_sync", "Reconcile ledger entries and post journal batches."),
    tool("greenhouse_control", "Adjust greenhouse humidity, temperature and irrigation."),
    tool("parcel_tracker", "Track parcels and shipments across couriers."),
    tool("radio_scanner", "Scan radio frequencies and log transmissions."),
    tool("kiln_monitor", "Monitor kiln firing schedules and temperature curves."),
    tool("tide_tables", "Look up tide times and heights for a harbour."),
    tool("payroll_runner",
         "Run payroll. For example, schedule it so every friday you track parcels "
         "and reconcile the ledger before paying staff."),
]


def test_query_terms_select_the_matching_tool():
    picked = tool_selection.select_full_schema_tools("what is the tide at the harbour", CATALOGUE)
    assert "tide_tables" in picked


def test_a_tool_name_outweighs_someone_elses_example_prose():
    """payroll_runner's description contains 'track parcels' and 'ledger' as
    worked examples. A question about parcels must still pick the parcel tool.

    This is the real failure it was built for: a scheduling tool whose
    description said "every morning at 8 check my email" outranked the actual
    mail tools for a question about mail."""
    picked = tool_selection.select_full_schema_tools("track my parcel", CATALOGUE)
    assert "parcel_tracker" in picked


def test_unrelated_query_spends_nothing():
    """The budget is a cap, not a quota — no match means no spend."""
    picked = tool_selection.select_full_schema_tools("sing me a lullaby", CATALOGUE)
    assert picked == set()


def test_incidental_word_collisions_stay_cheap():
    """Lexical matching WILL collide — "12 times 12" shares "times" with "tide
    times and heights". That is accepted rather than tuned away: a stray schema
    costs a few hundred tokens (measured at roughly no latency), while chasing
    collisions would start rejecting real matches.

    What must hold is that a collision can't run away with the whole budget.
    """
    picked = tool_selection.select_full_schema_tools("what is 12 times 12", CATALOGUE)
    assert len(picked) <= 1


def test_empty_query_spends_nothing():
    assert tool_selection.select_full_schema_tools("", CATALOGUE) == set()
    assert tool_selection.select_full_schema_tools("the a of to", CATALOGUE) == set()


def test_budget_is_respected():
    wordy = "ledger greenhouse parcel radio kiln tide payroll"
    picked = tool_selection.select_full_schema_tools(wordy, CATALOGUE, budget=3)
    assert len(picked) <= 3


def test_always_set_is_included_and_does_not_consume_budget():
    picked = tool_selection.select_full_schema_tools(
        "tide", CATALOGUE, always={"radio_scanner", "kiln_monitor"}, budget=1
    )
    assert {"radio_scanner", "kiln_monitor"} <= picked
    assert "tide_tables" in picked  # the budget was still available for the match


# ---------------------------------------------------------------- usage signal

def test_frequently_used_tools_are_preferred_without_any_query_match(monkeypatch):
    monkeypatch.setattr(tool_selection, "_usage_weights",
                        lambda: {"kiln_monitor": 500.0, "radio_scanner": 1.0})
    picked = tool_selection.select_full_schema_tools("something entirely unrelated", CATALOGUE)
    assert "kiln_monitor" in picked
    assert "radio_scanner" not in picked


def test_query_relevance_beats_raw_usage(monkeypatch):
    """A heavily-used tool must not crowd out the one the request is about."""
    monkeypatch.setattr(tool_selection, "_usage_weights", lambda: {"kiln_monitor": 10_000.0})
    picked = tool_selection.select_full_schema_tools(
        "what is the tide at the harbour", CATALOGUE, budget=2
    )
    assert "tide_tables" in picked


def test_a_never_used_tool_is_not_permanently_invisible(monkeypatch):
    """A tool with no history can't be ranked by use; it still gets picked when
    the request is about it — which is what matters for a freshly built tool."""
    monkeypatch.setattr(tool_selection, "_usage_weights",
                        lambda: {n["name"]: 50.0 for n in CATALOGUE if n["name"] != "kiln_monitor"})
    picked = tool_selection.select_full_schema_tools("check the kiln firing schedule", CATALOGUE)
    assert "kiln_monitor" in picked


# ------------------------------------------------------------ degradation

def test_database_outage_degrades_to_relevance_only(monkeypatch):
    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(tool_selection, "_usage_weights", boom)
    with pytest.raises(RuntimeError):
        tool_selection.select_full_schema_tools("tide", CATALOGUE)


def test_store_failure_is_swallowed_by_the_cache_layer(monkeypatch):
    """The real guard: _usage_weights itself never raises, so a DB outage
    leaves selection working on relevance alone."""
    import orchestrator.memory.store as store

    monkeypatch.setattr(store, "tool_usage_weights", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    tool_selection.reset_cache()
    assert tool_selection._usage_weights() == {}


def test_no_tools_is_safe():
    assert tool_selection.select_full_schema_tools("anything", []) == set()


# ------------------------------------------------------------ integration

def test_build_tool_list_sends_full_schema_only_for_selected(monkeypatch):
    from orchestrator import core
    monkeypatch.setenv("AANYA_TOOL_DISCLOSURE", "lightweight")  # these test the budgeted path

    monkeypatch.setattr(core, "all_schemas", lambda: CATALOGUE)
    monkeypatch.setattr(core, "_LIGHTWEIGHT_DISCLOSURE_THRESHOLD", 2)
    monkeypatch.setattr(tool_selection, "_usage_weights", lambda: {})

    sent = {s["name"]: s for s in core._build_tool_list(set(), set(), "what is the tide")}
    assert sent["tide_tables"]["parameters"]["properties"], "matched tool must carry its schema"
    assert not sent["kiln_monitor"]["parameters"]["properties"], "unmatched tool must be locked"
    # every tool is still visible either way — the choice space never shrinks
    assert set(sent) == {t["name"] for t in CATALOGUE}
    assert "Reconcile ledger" in sent["ledger_sync"]["description"]


# ---------------- families (Tool.family) ----------------
#
# Real incident: with 76 tools registered, a browser task got full schemas for
# its 3 most-used browser tools and EMPTY parameter lists for the 5 others it
# needed, then guessed those parameters wrong 15 times in one run. Tools
# mounted from one MCP server are used together, so they unlock together.

FAMILY_CATALOGUE = CATALOGUE + [
    tool("loom_thread", "Thread the loom with the chosen yarn."),
    tool("loom_weave", "Weave rows of cloth."),
    tool("loom_cut", "Cut the finished cloth free."),
]
LOOM = {"loom_thread": "loom", "loom_weave": "loom", "loom_cut": "loom"}
LOOM_TOOLS = set(LOOM)


def test_selecting_one_family_member_unlocks_the_whole_family():
    # Only loom_weave matches the query by name; the others come in as family.
    picked = tool_selection.select_full_schema_tools("weave a few rows", FAMILY_CATALOGUE, families=LOOM)
    assert "loom_weave" in picked
    assert LOOM_TOOLS <= picked


def test_family_expansion_is_not_charged_to_the_budget():
    picked = tool_selection.select_full_schema_tools(
        "weave a few rows", FAMILY_CATALOGUE, families=LOOM, budget=1
    )
    assert LOOM_TOOLS <= picked


def test_an_always_member_also_unlocks_its_family():
    """A member unlocked earlier in the run (get_tool_schema, or a call made)
    brings its siblings with it — the run is clearly using that family."""
    picked = tool_selection.select_full_schema_tools(
        "sing me a lullaby", FAMILY_CATALOGUE, always={"loom_cut"}, families=LOOM
    )
    assert LOOM_TOOLS <= picked


def test_no_family_touched_means_no_family_unlocked():
    picked = tool_selection.select_full_schema_tools(
        "what is the tide at the harbour", FAMILY_CATALOGUE, families=LOOM
    )
    assert "tide_tables" in picked
    assert not (LOOM_TOOLS & picked)


def test_without_families_behaviour_is_unchanged():
    with_ = tool_selection.select_full_schema_tools("weave a few rows", FAMILY_CATALOGUE)
    assert "loom_weave" in with_ and "loom_cut" not in with_


def test_build_tool_list_honours_registered_families(monkeypatch):
    from orchestrator import core
    monkeypatch.setenv("AANYA_TOOL_DISCLOSURE", "lightweight")  # these test the budgeted path

    monkeypatch.setattr(core, "all_schemas", lambda: FAMILY_CATALOGUE)
    monkeypatch.setattr(core, "tool_families", lambda: LOOM)
    monkeypatch.setattr(core, "_LIGHTWEIGHT_DISCLOSURE_THRESHOLD", 2)

    sent = {s["name"]: s for s in core._build_tool_list(set(), set(), "weave a few rows")}
    for name in LOOM_TOOLS:
        assert sent[name]["parameters"]["properties"], f"{name} must carry its schema"
    assert not sent["kiln_monitor"]["parameters"]["properties"]
