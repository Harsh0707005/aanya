"""Tests for the humanise subsystem (orchestrator/humanise/*) and the
registered humanise tool. Hermetic: no network, no DB, no real model — the
Stage-2 LLM is exercised through injected fake providers only.

Covers the hard constraints from the spec: byte-identical round-trip with
rules off, protected-span / proper-noun / numeral invariance per level,
determinism across runs and PYTHONHASHSEED, double-pass idempotency, markdown
structure preservation, level monotonicity, metric functions on hand-computed
examples, the CLI, the Stage-2 verifier and fall-open behaviour, and the tool.
"""

from __future__ import annotations

import collections
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from orchestrator.humanise import config as hconfig
from orchestrator.humanise import masking, metrics, report, textutil, verify
from orchestrator.humanise.llm import LLMConfig, config_from_env
from orchestrator.humanise.pipeline import (
    humanise,
    process,
    analyse,
    STAGE_OFF,
    STAGE_DETERMINISTIC,
    STAGE_LLM,
    resolve_stage,
)
from orchestrator.providers.base import Response

LEVELS = ("light", "standard", "heavy")
FIXTURES = Path(__file__).parent / "fixtures" / "humanise"


def _fixtures():
    return {p.name: p.read_text(encoding="utf-8") for p in sorted(FIXTURES.glob("*.md"))}


def _stop():
    return set(hconfig.load_rules()["entity_stoplist"]["words"])


# ---------------------------------------------------------------------------
# Masking
# ---------------------------------------------------------------------------

def test_mask_restore_is_byte_exact_on_every_fixture():
    for name, text in _fixtures().items():
        m = masking.mask(text)
        assert m.restore() == text, name


def test_mask_protects_each_kind():
    text = ('Cost $2 lakh, 3.1% on 2026-09-18 at 1:31 pm. "A quote." Smith (Smith 2020) [3] '
            'doi:10.1126/sciadv.adt3813 arXiv:2406.07016 ~/Desktop/x.py `code` '
            'https://x.io/a v1.2.3 907.70 shares.')
    m = masking.mask(text)
    kinds = set(m.kinds)
    for k in ("currency", "number_unit", "datetime_iso", "time", "quote",
              "citation_author", "citation_num", "doi", "arxiv", "inline_code",
              "url", "version"):
        assert k in kinds, f"{k} not masked in {kinds}"


def test_number_mask_does_not_swallow_trailing_comma():
    m = masking.mask("reach 931, that number")
    assert "931" in m.spans and "931," not in m.spans


# ---------------------------------------------------------------------------
# Hard constraint 1: rules-off identity
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("level", LEVELS)
def test_rules_off_is_identity(level):
    for name, text in _fixtures().items():
        r = humanise(text, level=level, enabled=set())
        assert r.text == text, name


def test_stage_off_is_identity():
    for name, text in _fixtures().items():
        assert process(text, stage="off").text == text, name


# ---------------------------------------------------------------------------
# Hard constraint 1: invariance of protected spans, proper nouns, numerals
# ---------------------------------------------------------------------------

def _invariant_sets(text):
    m = masking.mask(text)
    spans = collections.Counter(m.spans)
    ents = collections.Counter(textutil.entity_tokens(m.text, _stop()))
    nums = collections.Counter(textutil.numeral_tokens(m.text))
    return spans, ents, nums


@pytest.mark.parametrize("level", LEVELS)
def test_invariants_preserved_every_level(level):
    for name, text in _fixtures().items():
        r = humanise(text, level=level)
        b_spans, b_ents, b_nums = _invariant_sets(text)
        a_spans, a_ents, a_nums = _invariant_sets(r.text)
        assert b_spans == a_spans, f"{name}/{level} protected spans"
        assert b_ents == a_ents, f"{name}/{level} entities: +{a_ents-b_ents} -{b_ents-a_ents}"
        assert b_nums == a_nums, f"{name}/{level} numerals"


# ---------------------------------------------------------------------------
# Hard constraint 2: no fabrication — every swap/deletion traces to the data
# ---------------------------------------------------------------------------

def test_every_substitution_or_deletion_is_backed_by_data():
    rules = hconfig.load_rules()
    lex = {k.lower() for k in rules["lexicon"] if not k.startswith("_")}
    nom = {k.lower() for k in rules["nominalisation"]["map"]}
    con = {k.lower() for k in rules["contractions"]["map"]}
    swaps = {k.lower() for k in rules["transitions"]["swap"]}
    dels = {d.lower() for d in rules["transitions"]["delete"]}
    for name, text in _fixtures().items():
        r = humanise(text, level="heavy")
        for c in r.changes:
            before = (c["before"] or "").lower()
            rule = c["rule"]
            if rule == "lexicon":
                assert any(k in before for k in lex), (name, c)
            elif rule == "nominalisation":
                assert any(k in before for k in nom), (name, c)
            elif rule == "contractions":
                assert any(k in before for k in con), (name, c)
            elif rule == "transitions":
                assert any(k in before for k in swaps) or any(before.startswith(d) or d in before for d in dels), (name, c)
            # structural rules (sentences/paragraphs/shapes/punctuation/openers/
            # tricolon/boilerplate/typography) move or delete text but never
            # insert a new word; the invariant tests above already prove no
            # name/number/span was introduced.


def test_no_rule_inserts_a_new_content_word():
    # The multiset of lowercased alphabetic word-stems should never GAIN a
    # word that was not a declared replacement value. We check the simplest
    # strong property: every word in the output is either in the input or is a
    # declared replacement value / pronoun from the rule data.
    rules = hconfig.load_rules()
    allowed = set()
    for mapping in (rules["lexicon"], rules["nominalisation"]["map"], rules["contractions"]["map"],
                    rules["transitions"]["swap"]):
        for v in mapping.values():
            if isinstance(v, str):
                allowed |= {w.lower() for w in textutil.words(v)}
    allowed |= {rules["openers"]["singular_pronoun"].lower(), rules["openers"]["plural_pronoun"].lower()}
    for name, text in _fixtures().items():
        in_words = {w.lower() for w in textutil.words(masking.mask(text).text)}
        r = humanise(text, level="heavy")
        out_words = {w.lower() for w in textutil.words(masking.mask(r.text).text)}
        new = out_words - in_words - allowed
        assert not new, f"{name}: rule introduced words {new}"


# ---------------------------------------------------------------------------
# Hard constraint 3: determinism
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("level", LEVELS)
def test_deterministic_across_runs(level):
    for name, text in _fixtures().items():
        a = humanise(text, level=level, seed=5).text
        b = humanise(text, level=level, seed=5).text
        assert a == b, name


def test_deterministic_across_pythonhashseed():
    script = (
        "import sys,glob,hashlib;sys.path.insert(0,'.');"
        "from orchestrator.humanise.pipeline import humanise;"
        "h=hashlib.sha256()\n"
        "for f in sorted(glob.glob('orchestrator/tools/tests/fixtures/humanise/*.md')):\n"
        "    t=open(f).read()\n"
        "    for lvl in ('light','standard','heavy'): h.update(humanise(t,level=lvl,seed=3).text.encode())\n"
        "print(h.hexdigest())"
    )
    digests = set()
    for seed in ("0", "1", "12345"):
        env = dict(os.environ, PYTHONHASHSEED=seed)
        out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, cwd=".")
        assert out.returncode == 0, out.stderr
        digests.add(out.stdout.strip())
    assert len(digests) == 1, f"nondeterministic across hash seeds: {digests}"


# ---------------------------------------------------------------------------
# Hard constraint 4: double-pass idempotency
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("level", LEVELS)
def test_idempotent(level):
    for name, text in _fixtures().items():
        once = humanise(text, level=level).text
        twice = humanise(once, level=level).text
        assert once == twice, f"{name}/{level} not idempotent"


# ---------------------------------------------------------------------------
# Markdown structure preservation
# ---------------------------------------------------------------------------

def test_markdown_structure_preserved():
    md = (FIXTURES / "markdown_rich.md").read_text()
    r = humanise(md, level="heavy")
    for needle in (
        "title: Release notes",
        "version: 2.4.0",
        "# Release 2.4.0",
        "## Changes",
        "`auth/keys.py`",
        "def total_count(rows: list) -> int:",
        "| p95    | 840ms  | 310ms |",
        "https://app.example.com/dash",
        "support@example.com",
    ):
        assert needle in r.text, needle
    # fenced code body untouched verbatim
    assert "return len(rows)  # delve into this later" in r.text


def test_markdown_flag_false_still_protects_meaning():
    text = "We delve into 3.5% growth on 2026-01-01 via `run()`."
    r = humanise(text, level="heavy", markdown=False)
    assert "3.5%" in r.text and "2026-01-01" in r.text and "`run()`" in r.text


# ---------------------------------------------------------------------------
# Level monotonicity
# ---------------------------------------------------------------------------

def test_level_monotonicity_and_light_scope():
    ai = (FIXTURES / "ai_flavoured.md").read_text()
    counts = {lvl: sum(humanise(ai, level=lvl).rule_counts.values()) for lvl in LEVELS}
    assert counts["light"] <= counts["standard"] <= counts["heavy"]
    light_rules = set(humanise(ai, level="light").rule_counts)
    assert light_rules <= {"typography", "lexicon"}


def test_heavy_changes_at_least_as_much_as_standard_textually():
    ai = (FIXTURES / "ai_flavoured.md").read_text()
    std = humanise(ai, level="standard")
    hvy = humanise(ai, level="heavy")
    assert len(hvy.changes) >= len(std.changes)


# ---------------------------------------------------------------------------
# Metrics on hand-computed examples
# ---------------------------------------------------------------------------

def test_metrics_small_examples():
    m = analyse("The cat sat. A very long sentence with exactly nine words here.")
    assert m.sentence_count == 2
    # sentence 1 = 3 words, sentence 2 = 9 words
    assert m.sentence_mean == pytest.approx(6.0)
    assert m.sentence_stdev == pytest.approx(4.243, abs=0.01)   # sample stdev of (3, 9)
    assert m.burstiness == pytest.approx(6.0)                   # |9 - 3|
    assert m.length_histogram == {"0-4": 1, "5-9": 1}
    assert m.word_count == 12


def test_metrics_counts_lexicon_and_dashes():
    m = analyse("We delve into it; it is robust — truly robust.")
    assert m.ai_lexicon_per_1000 > 0           # delve, robust present
    assert m.dash_semicolon_per_1000 > 0       # one ';' and one '—'


def test_metrics_number_counts_as_one_token():
    # '1,000,000' is one protected token (It/cost/1,000,000/dollars/today = 5), not three
    assert analyse("It cost 1,000,000 dollars today.").word_count == 5


def test_mtld_and_ttr_present_on_long_text():
    text = (FIXTURES / "real_entity_research.md").read_text()
    m = analyse(text)
    assert m.ttr > 0 and m.mtld > 0


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def test_report_json_serialisable_and_has_paths():
    r = humanise((FIXTURES / "ai_flavoured.md").read_text(), level="heavy")
    rep = report.build_report(r)
    s = json.dumps(rep)
    assert "deterministic" in rep["metrics"]
    assert "raw" in rep["metrics"]
    assert isinstance(s, str)


def test_report_renders_table_and_diff():
    text = (FIXTURES / "ai_flavoured.md").read_text()
    r = humanise(text, level="heavy")
    out = report.render_report(r, source_text=text)
    assert "metrics (before" in out and "rules applied:" in out and "diff" in out


# ---------------------------------------------------------------------------
# Stage 2: verifier + fall-open
# ---------------------------------------------------------------------------

def _resp(content):
    return Response(content=content, model="fake", usage={"input": 10, "output": 8})


class _Provider:
    def __init__(self, fn):
        self._fn = fn

    def complete(self, messages, tools=None, system=None):
        src = messages[0].content.replace("Rewrite this text:\n\n", "")
        return _resp(self._fn(src))


def test_stage2_accepts_faithful_rewrite():
    text = "We will look into the reliable system. It is a good plan."
    cfg = LLMConfig(enabled=True, provider=_Provider(lambda s: s.replace("good", "sound")), timeout_s=5)
    r = humanise(text, level="standard", llm=cfg)
    assert r.llm_used and not r.llm_fell_back
    assert r.text != r.deterministic_text
    assert r.stage == "deterministic+llm"


def test_stage2_falls_back_on_dropped_number():
    text = "Revenue was 907.70 today and it held."
    cfg = LLMConfig(enabled=True, provider=_Provider(lambda s: s.replace("907.70", "")), timeout_s=5)
    r = humanise(text, level="standard", llm=cfg)
    assert r.llm_fell_back and r.text == r.deterministic_text
    assert "907.70" in r.llm_fallback_reason


def test_stage2_falls_back_on_invented_name():
    text = "The system works well today."
    cfg = LLMConfig(enabled=True, provider=_Provider(lambda s: s + " Acme Corporation agrees."), timeout_s=5)
    r = humanise(text, level="standard", llm=cfg)
    assert r.llm_fell_back and r.text == r.deterministic_text


def test_stage2_falls_back_on_flipped_negation():
    text = "The build does not fail on startup now."
    cfg = LLMConfig(enabled=True, provider=_Provider(lambda s: s.replace("does not", "does")), timeout_s=5)
    r = humanise(text, level="standard", llm=cfg)
    assert r.llm_fell_back and r.text == r.deterministic_text


def test_stage2_falls_back_on_provider_exception():
    def boom(s):
        raise RuntimeError("provider down")
    text = "A short sentence that is fine."
    cfg = LLMConfig(enabled=True, provider=_Provider(boom), timeout_s=5)
    r = humanise(text, level="standard", llm=cfg)
    assert r.llm_fell_back and r.text == r.deterministic_text
    assert "provider down" in r.llm_fallback_reason


def test_stage2_not_run_by_default():
    r = humanise("Some text here.", level="standard")
    assert not r.llm_used and r.stage == "deterministic"


def test_verify_direct():
    ok, reasons = verify.verify("Cost 10 at 2pm.", "The cost was 10 at 2pm.")
    assert ok, reasons
    ok, reasons = verify.verify("Cost 10 dollars.", "Cost 20 dollars.")
    assert not ok


# ---------------------------------------------------------------------------
# Env flag wiring
# ---------------------------------------------------------------------------

def test_resolve_stage_from_env(monkeypatch):
    monkeypatch.delenv("AANYA_HUMANISE", raising=False)
    assert resolve_stage() == STAGE_DETERMINISTIC
    monkeypatch.setenv("AANYA_HUMANISE", "off")
    assert resolve_stage() == STAGE_OFF
    monkeypatch.setenv("AANYA_HUMANISE", "llm")
    assert resolve_stage() == STAGE_LLM


def test_config_from_env_off_by_default(monkeypatch):
    monkeypatch.delenv("AANYA_HUMANISE_LLM", raising=False)
    assert config_from_env().enabled is False
    monkeypatch.setenv("AANYA_HUMANISE_LLM", "on")
    assert config_from_env().enabled is True


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _run_cli(args, stdin=None):
    return subprocess.run(
        [sys.executable, "-m", "orchestrator.humanise.cli", *args],
        input=stdin, capture_output=True, text=True, cwd=".",
    )


def test_cli_stdin_to_stdout():
    out = _run_cli(["--level", "standard"], stdin="We delve into it. Moreover, it is robust.")
    assert out.returncode == 0
    assert "delve" not in out.stdout.lower()


def test_cli_file_and_json(tmp_path):
    f = tmp_path / "in.md"
    f.write_text("In today's fast-paced world, we must delve into robust synergy.", encoding="utf-8")
    out = _run_cli(["--json", str(f)])
    assert out.returncode == 0
    rep = json.loads(out.stdout)
    assert rep["stage"] == "deterministic" and "metrics" in rep


def test_cli_off_is_identity(tmp_path):
    src = "In today's world, we delve into robust things."
    f = tmp_path / "in.md"
    f.write_text(src, encoding="utf-8")
    out = _run_cli(["--stage", "off", str(f)])
    assert out.stdout == src


# ---------------------------------------------------------------------------
# Registered tool
# ---------------------------------------------------------------------------

def test_tool_registered_with_schema():
    from orchestrator.tools import load_tools
    from orchestrator.tools.registry import registered_names, get_schemas

    load_tools()
    assert "humanise" in registered_names()
    sch = get_schemas(["humanise"])[0]
    assert sch["parameters"]["required"] == ["text"]
    assert set(sch["parameters"]["properties"]) >= {"text", "level", "stage", "markdown", "report"}


def test_tool_runs_and_reports():
    from orchestrator.tools.humanise import _humanise

    out = _humanise("In today's fast-paced world, we delve into robust synergy. Moreover, it is crucial.", level="standard")
    assert out.startswith("[humanise")
    assert "delve" not in out.lower()


def test_tool_report_mode_includes_metrics():
    from orchestrator.tools.humanise import _humanise

    out = _humanise("We delve into robust tools.", level="heavy", report=True)
    assert "metrics (before" in out


def test_tool_rejects_empty():
    from orchestrator.tools.humanise import _humanise

    assert _humanise("").startswith("error:")


def test_tool_execute_openers_no_keyerror():
    """Regression: registered-tool path must not KeyError on ``openers``.

    The library suite can pass while a wrapper that builds a floor-only
    level profile (missing top-level family data like ``openers``) still
    fails once openers runs. Drive the real registry.execute path with text
    that triggers the openers rule.
    """
    from orchestrator.tools import load_tools
    from orchestrator.tools.registry import execute, _REGISTRY

    load_tools()
    assert "humanise" in _REGISTRY
    # Repeated determiner+noun openers — the openers family rewrites later ones.
    text = (
        "The system is ready. The system is configured. The system is online. "
        "Furthermore, we delve into seamless integration across the stack."
    )
    out = execute("humanise", {"text": text, "level": "standard"})
    assert not out.startswith("error:"), out
    assert "KeyError" not in out, out
    assert out.startswith("[humanise"), out
    # openers should have fired (and lexicon may too); either way no KeyError.
    assert "It is configured" in out or "rules=openers:" in out.split("\n", 1)[0]


def test_tool_not_in_turn_pipeline():
    # The tool module must not be imported by core.run's module graph as part
    # of normal turns — it only self-registers like any tool. Guard: core does
    # not import the humanise tool by name.
    core = (Path(__file__).parents[2] / "core.py").read_text(encoding="utf-8")
    assert "tools.humanise" not in core and "tools import humanise" not in core


def _tool_body(out: str) -> str:
    """Strip the tool header / report trailer, leaving the rewritten text."""
    if "\n\n---\n" in out:
        return out.split("\n\n---\n", 1)[0]
    if out.startswith("[humanise"):
        parts = out.split("\n\n", 1)
        return parts[1] if len(parts) > 1 else ""
    return out


def test_tool_fail_open_returns_original_text(monkeypatch):
    """Internal library crash must return the caller's text byte-for-byte.

    Invalid input still returns ``error:`` (nothing to preserve). An exception
    inside process/report must never replace the text with ``error: ExcType``.
    """
    from orchestrator.tools import load_tools, humanise as humanise_tool
    from orchestrator.tools.registry import execute

    load_tools()
    original = "Keep this prose EXACTLY. Cost $2.50 at https://ex.io/a `code` [3]."

    def boom(*_a, **_k):
        raise RuntimeError("synthetic internal failure")

    monkeypatch.setattr(humanise_tool, "process", boom)
    out = execute("humanise", {"text": original, "level": "standard", "stage": "deterministic"})
    assert out.startswith("[humanise degraded=RuntimeError]"), out
    assert not out.startswith("error:"), out
    assert _tool_body(out) == original

    # Caller-input errors remain short corrective strings (no text to keep).
    assert execute("humanise", {"text": "", "level": "standard"}).startswith("error:")
    assert execute("humanise", {"text": "hi", "level": "nope"}).startswith("error:")


def test_tool_schema_enum_parity_with_library():
    """Advertised level/stage enums must match the library's accepted sets."""
    from orchestrator.tools import load_tools
    from orchestrator.tools.registry import get_schemas
    from orchestrator.humanise import config as _cfg
    from orchestrator.humanise.pipeline import STAGE_OFF, STAGE_DETERMINISTIC, STAGE_LLM

    load_tools()
    props = get_schemas(["humanise"])[0]["parameters"]["properties"]
    assert tuple(props["level"]["enum"]) == _cfg.LEVELS
    assert set(props["stage"]["enum"]) == {STAGE_OFF, STAGE_DETERMINISTIC, STAGE_LLM}


@pytest.mark.parametrize("level", ["light", "standard", "heavy"])
@pytest.mark.parametrize("stage", ["off", "deterministic", "deterministic+llm"])
@pytest.mark.parametrize("report", [False, True])
def test_tool_execute_level_stage_matrix(level, stage, report, monkeypatch):
    """Drive every advertised level × stage × report via registry.execute.

    ``deterministic+llm`` has no model in tests — force provider load to fail
    so Stage 2 falls back to the deterministic text (never a real API call).
    """
    from orchestrator.tools import load_tools
    from orchestrator.tools.registry import execute
    import orchestrator.humanise.llm as llm_mod

    load_tools()
    monkeypatch.setattr(
        llm_mod, "_load_provider",
        lambda _cfg: (_ for _ in ()).throw(RuntimeError("no model configured in tests")),
    )

    text = (
        "In today's fast-paced world, we delve into robust tools. "
        "Moreover, the system is ready. The system is configured. "
        "See https://example.com/x and `code_span` and path /tmp/a.py and 42% [3]."
    )
    out = execute("humanise", {
        "text": text, "level": level, "stage": stage, "report": report,
    })
    assert out, "empty tool output"
    assert not out.startswith("error:"), out
    assert "KeyError" not in out, out

    body = _tool_body(out)
    assert body, "missing rewritten body"

    if stage == "off":
        assert body == text
        if not report:
            assert "stage=off" in out.split("\n", 1)[0]
    else:
        if not report:
            # Stage echo: off is exact; llm stage keeps its name even on fallback.
            header = out.split("\n", 1)[0]
            assert f"stage={stage}" in header or (
                stage == "deterministic+llm" and "stage=deterministic+llm" in header
            ), header
            if stage == "deterministic+llm":
                assert "llm=fell_back" in header or "llm=used" in header, header
                # No model → must fall back (never a real call).
                assert "llm=fell_back" in header, header
        # Deterministic pass should have scrubbed at least one AI tell at standard+.
        if level != "light" or stage != "off":
            assert body != ""  # already checked; keep matrix readable

    if report:
        assert "---" in out
        assert "metrics" in out.lower()


@pytest.mark.parametrize("level", ["light", "standard", "heavy"])
@pytest.mark.parametrize("stage", ["deterministic", "deterministic+llm"])
def test_tool_execute_invariants_survive(level, stage, monkeypatch):
    """Protected spans stay byte-identical through the registered-tool path."""
    from orchestrator.tools import load_tools
    from orchestrator.tools.registry import execute
    import orchestrator.humanise.llm as llm_mod

    load_tools()
    monkeypatch.setattr(
        llm_mod, "_load_provider",
        lambda _cfg: (_ for _ in ()).throw(RuntimeError("no model configured in tests")),
    )

    text = (
        'Cost $2.50 on 2026-09-18. See https://ex.io/path and `/tmp/run.py` '
        'and "a quoted claim" and citation [3] plus 3.1% growth.'
    )
    out = execute("humanise", {"text": text, "level": level, "stage": stage})
    assert not out.startswith("error:"), out
    body = _tool_body(out)
    for needle in (
        "$2.50", "2026-09-18", "https://ex.io/path", "`/tmp/run.py`",
        '"a quoted claim"', "[3]", "3.1%",
    ):
        assert needle in body, f"{needle!r} missing from tool output at {level}/{stage}: {body!r}"


# ---------------------------------------------------------------------------
# Stage 2 verifier: position-independence and post-polish (from live findings)
# ---------------------------------------------------------------------------

def test_verify_names_are_position_independent_and_possessive_folded():
    a = "This has a long history in psycholinguistics; Snowdon et al. found it."
    b = "In psycholinguistics\u2014Snowdon's work found it\u2014this has a long history."
    ok, reasons = verify.verify(a, b)
    assert ok, reasons


def test_verify_ordinary_word_moved_to_sentence_start_is_not_a_name():
    a = "We think technology keeps changing. It offers chances."
    b = "Technology keeps changing, we think. It offers chances."
    ok, reasons = verify.verify(a, b)
    assert ok, reasons


def test_verify_catches_real_dropped_and_invented_names():
    ok, reasons = verify.verify("It was found by Snowdon in Ohio.", "It was found by someone in Ohio.")
    assert not ok and any("dropped" in r for r in reasons)
    ok, reasons = verify.verify("Someone found it in Ohio.", "It was found by Snowdon in Ohio.")
    assert not ok and any("invented" in r for r in reasons)
    # Known, documented limit: a name that appears ONLY sentence-initially is
    # indistinguishable from an ordinary word and is not flagged.


def test_stage2_accepted_rewrite_is_post_polished():
    # The fake model re-introduces an interface artefact (NBSP) and
    # an AI-lexicon word; the deterministic polish pass removes them again, so
    # the final text keeps Stage 1's gains. (Em-dashes are capped per 1000
    # words with a floor of one, so a tiny text may legitimately keep one.)
    text = "The build is finished and the tests pass. We can ship it today and rest."
    cfg = LLMConfig(enabled=True, provider=_Provider(
        lambda s: s.replace("ship it", "ship\u00a0the robust build")), timeout_s=5)
    r = humanise(text, level="standard", llm=cfg)
    assert r.llm_used and not r.llm_fell_back, r.llm_fallback_reason
    assert "\u00a0" not in r.text and "robust" not in r.text
    assert r.rule_counts.get("typography", 0) >= 1 and r.rule_counts.get("lexicon", 0) >= 1


def test_punctuation_reduction_terminates_on_unchangeable_marks():
    # Many list-style semicolons/dashes that are NOT clause joins, in a text
    # long enough that the count exceeds the keep cap. An earlier version
    # re-inserted the matched character as its own skip marker and looped
    # forever here (hit live on LLM output). Must finish promptly.
    import threading

    body = ("alpha; beta; gamma; delta; epsilon; zeta; eta; theta. " * 6) + ("a — b — c — d. " * 6)
    text = (body + " ") * 3
    box = {}

    def run():
        box["r"] = humanise(text, level="standard")

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout=10)
    assert not t.is_alive(), "punctuation reduction did not terminate"
    assert box["r"].text.count(";") + box["r"].text.count("—") >= 2
    # the parked marks come back as their exact original characters
    assert "\x00" not in box["r"].text and "\x01" not in box["r"].text


def test_verify_sentence_initial_verb_is_not_an_invented_name():
    # Live false-positive: the model opened sentences with "Implementing" and
    # "Being", which never occur lower-case; they are not names.
    a = "The implementation of a strategy is important. We are being careful."
    b = "Implementing a strategy is important. Being careful matters to us."
    ok, reasons = verify.verify(a, b)
    assert ok, reasons
