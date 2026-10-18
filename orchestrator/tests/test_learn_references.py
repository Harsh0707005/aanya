"""While teaching, a user can tell aanya to consult external material ('refer to
the file at X', 'check the codebase in Y'). That material is read ONCE during
post-processing to inform the lesson — never turned into a repeated step."""
from __future__ import annotations

from pathlib import Path

from orchestrator.learn import references as r


def test_detect_only_fires_with_a_referral_cue():
    # a referral: cue ('refer to') + subject ('file') + a path
    refs = r.detect("To understand this better, refer to the file at ~/proj/notes.md okay.")
    assert any(x["raw"].endswith("notes.md") and x["kind"] == "path" for x in refs)

    # a plain demo mention of a URL is NOT a reference (no cue)
    assert r.detect("Then I go to https://portal.example.edu/attendance and read it.") == []

    # a cued URL IS a reference
    refs2 = r.detect("For the full spec, check out https://example.com/spec.")
    assert refs2 and refs2[0]["kind"] == "url"


def test_bare_word_with_a_slash_is_not_a_path():
    # 'and/or' etc. shouldn't be mistaken for a path even with a cue+subject
    refs = r.detect("Refer to the document and/or ask me.")
    assert all("/or" not in x["raw"] or x["raw"].startswith(("~", "/")) for x in refs)


def test_gather_reads_a_referenced_file(tmp_path: Path):
    f = tmp_path / "spec.md"
    f.write_text("# Spec\nThe attendance API lives at /api/v2/attendance.")
    got = r.gather([{"raw": str(f), "kind": "path"}])
    assert got[0]["ok"] and got[0]["kind"] == "file"
    assert "attendance API" in got[0]["content"]
    block = r.render(got)
    assert "Referenced file" in block and "/api/v2/attendance" in block


def test_gather_reads_a_referenced_codebase(tmp_path: Path):
    (tmp_path / "README.md").write_text("This project syncs grades.")
    (tmp_path / "main.py").write_text("print('grades')")
    got = r.gather([{"raw": str(tmp_path), "kind": "path"}])
    assert got[0]["ok"] and got[0]["kind"] == "dir"
    names = [f["name"] for f in got[0]["files"]]
    assert "README.md" in names
    block = r.render(got)
    assert "Referenced codebase" in block and "syncs grades" in block


def test_missing_path_is_reported_not_crashing(tmp_path: Path):
    got = r.gather([{"raw": str(tmp_path / "nope.txt"), "kind": "path"}])
    assert got[0]["ok"] is False and "not found" in got[0]["error"]
    assert r.render(got) == ""  # nothing usable, empty block


def test_ref_block_only_present_when_there_is_material():
    from orchestrator.learn import extract
    assert extract._ref_block("") == ""
    assert "REFERENCE MATERIAL" in extract._ref_block("### Referenced file: x\nhello")


def test_extract_keeps_mixed_surface_steps_in_order():
    # A taught task can cross from a browser to a native app; the procedure must
    # keep BOTH kinds of step, in order — not drop the desktop part or split it.
    from orchestrator.learn import extract
    raw = {
        "title": "File a report then save it", "summary": "web then app",
        "procedures": [{
            "title": "File and save", "where": "portal.example.edu",
            "steps": [
                {"tool": "browser_navigate", "arguments": {"url": "https://portal.example.edu/new"}},
                {"tool": "browser_click", "arguments": {"element": "Submit"}},
                {"tool": "desktop_control", "arguments": {"action": "click_element", "app_name": "Numbers"}},
            ],
            "steps_text": ["open the form", "click Submit", "save it in Numbers"],
        }],
    }
    out = extract.normalize(raw)
    tools = [st["tool"] for st in out["procedures"][0]["steps"]]
    assert tools == ["browser_navigate", "browser_click", "desktop_control"]


def test_browser_note_prefers_the_fast_path():
    from orchestrator.learn import persist
    note = persist.browser_note("Opera GX", "taskboard.examplelab.ai")
    assert "own Chrome" in note and "browser tools" in note      # the fast path first
    assert "desktop_control" in note and "Opera GX" in note      # fallback still available


def test_site_map_matches_a_distinctive_subdomain():
    # Users name a site by its subdomain ('taskboard'), which _brand ('examplelab')
    # misses — _host_tokens must include the leading label so the map surfaces.
    from orchestrator import site_memory
    toks = site_memory._host_tokens("taskboard.examplelab.ai")
    assert "taskboard" in toks and "examplelab" in toks
    # generic subdomains aren't a name
    assert "www" not in site_memory._host_tokens("www.example.com")
    assert "api" not in site_memory._host_tokens("api.example.com")
    assert site_memory._host_tokens("example.com") == {"example"}
