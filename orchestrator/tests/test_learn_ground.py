"""Learned addresses are checked against what the browser actually visited."""
from orchestrator.learn import extract, ground


def _events(*urls):
    return [{"type": "url", "url": u, "t_ms": i * 1000} for i, u in enumerate(urls)]


def test_misspoken_host_is_mapped_to_the_visited_one():
    k = {
        "sites": [
            {"host": "platform.deepseek.com", "landmarks": [{"kind": "page", "note": "Usage: https://platform.deepseek.com/usage"}]},
            {"host": "platform.deepseek.ai", "landmarks": [{"kind": "page", "note": "Usage page (https://platform.deepseek.ai/usage)"}]},
        ],
        "procedures": [],
        "facts": ["Usage is at platform.deepseek.com/usage or platform.deepseek.ai/usage."],
        "summary": "Go to https://platform.deepseek.ai/usage.",
    }
    out = ground.ground(k, _events("favorites://", "https://platform.deepseek.com/usage"))
    assert [s["host"] for s in out["sites"]] == ["platform.deepseek.com"]
    blob = str(out)
    assert "deepseek.ai" not in blob
    assert out["facts"] == ["Usage is at platform.deepseek.com/usage."]


def test_brand_inside_visited_brand_maps_and_alternatives_collapse():
    k = {"sites": [], "procedures": [],
         "facts": ["The Admin panel URL is https://doitaanya.com/admin (or https://aanya.local/admin) for requests."],
         "summary": ""}
    out = ground.ground(k, _events("https://doitaanya.com/", "https://doitaanya.com/admin/"))
    assert out["facts"] == ["The Admin panel URL is https://doitaanya.com/admin for requests."]


def test_unmappable_procedure_is_dropped_and_same_page_procedures_merge():
    nav = lambda u: {"tool": "browser_navigate", "arguments": {"url": u}}  # noqa: E731
    k = {"sites": [], "facts": [], "summary": "", "procedures": [
        {"title": "A", "description": "a", "where": "", "params": [], "steps": [nav("https://x.com/usage")],
         "steps_text": ["Open usage"]},
        {"title": "B", "description": "longer b", "where": "", "params": [],
         "steps": [nav("https://www.x.com/usage/")], "steps_text": ["Open usage", "Check balance"]},
        {"title": "C", "description": "c", "where": "", "params": [], "steps": [nav("https://elsewhere.org/")],
         "steps_text": ["Open elsewhere"]},
    ]}
    out = ground.ground(k, _events("https://x.com/usage"))
    assert len(out["procedures"]) == 1
    assert out["procedures"][0]["steps_text"] == ["Open usage", "Check balance"]
    assert out["procedures"][0]["description"] == "longer b"


def test_no_web_pages_visited_leaves_knowledge_alone():
    k = {"sites": [{"host": "a.com", "landmarks": [{"kind": "note", "note": "n"}]}], "procedures": [], "facts": [], "summary": ""}
    assert ground.ground(k, _events("favorites://")) is k


def test_extraction_prompt_treats_corrections_as_replacing():
    assert "LATER statement replaces the earlier one" in extract._SYSTEM
    assert "ONE procedure per distinct task" in extract._SYSTEM
    assert "self-correction" in extract._MERGE_SYSTEM


def test_voice_prompt_follows_the_corrected_request():
    from orchestrator.system_prompt import load_stable_system_prompt

    assert "the later version REPLACES the earlier one" in load_stable_system_prompt(voice=True)
