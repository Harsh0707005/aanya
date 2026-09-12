"""Hermetic tests for person_names / context / identity / provenance fields."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from orchestrator.image_harvest import names, store as harvest_store, summary
from orchestrator.image_harvest.extract import extract_images
from orchestrator.providers.base import Response
from orchestrator.tools.image_harvester import _image_harvester


# ── heuristic name + role extraction ─────────────────────────────────


def test_heuristic_splits_prime_minister_role():
    out = names.extract_names_heuristic(
        {
            "alt": "Prime Minister Narendra Modi at a press conference",
            "figcaption": "Prime Minister of India addressing the media",
        }
    )
    assert "Narendra Modi" in out.person_names
    assert any("Prime Minister" in r for r in out.person_roles)
    assert out.names_source == "heuristic"
    assert out.context


def test_heuristic_keeps_dr_kalam_and_records_honorific():
    out = names.extract_names_heuristic(
        {
            "alt": "Dr. A. P. J. Abdul Kalam",
            "title": "Former President of India",
        }
    )
    assert any("Abdul Kalam" in n or "A. P. J. Abdul Kalam" in n for n in out.person_names)
    assert any(r.lower().startswith("dr") for r in out.person_roles)


def test_heuristic_filename_mary_kom():
    out = names.extract_names_heuristic({"filename": "Mary_Kom_2012.jpg"})
    assert any("Mary Kom" in n for n in out.person_names)


def test_heuristic_ignores_sentence_initial_stopwords():
    out = names.extract_names_heuristic(
        {"nearby_text": "The Image shows a Portrait from the Gallery today."}
    )
    # Should not invent "The Image" / "Portrait from" style false positives.
    for n in out.person_names:
        assert "Image" not in n
        assert n.casefold() not in {"the image", "portrait from"}


def test_merge_prefers_union_and_marks_merged():
    heur = names.NameExtraction(
        person_names=["Narendra Modi"],
        person_roles=["Prime Minister"],
        context="keynote",
        names_source="heuristic",
    )
    llm = names.NameExtraction(
        person_names=["Narendra Modi", "Amit Shah"],
        person_roles=["Home Minister"],
        context="cabinet meeting",
        description="Two ministers at a meeting",
        names_source="llm",
    )
    merged = names.merge_extractions(heur, llm)
    assert merged.names_source == "merged"
    assert "Narendra Modi" in merged.person_names
    assert "Amit Shah" in merged.person_names
    assert "Prime Minister" in merged.person_roles
    assert "Home Minister" in merged.person_roles
    assert merged.context == "cabinet meeting"
    assert merged.description.startswith("Two ministers")


def test_parse_llm_structured_json():
    text = json.dumps(
        {
            "description": "Actor at Cannes 2024",
            "person_names": ["Priyanka Chopra"],
            "person_roles": ["Actor"],
            "context": "actor at Cannes 2024",
        }
    )
    out = names.parse_llm_structured(text)
    assert out is not None
    assert out.person_names == ["Priyanka Chopra"]
    assert out.person_roles == ["Actor"]
    assert "Cannes" in out.context


# ── structured LLM pass (stubbed provider) ───────────────────────────


def test_enrich_occurrence_merges_llm_when_enabled(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_SUMMARY_ENABLED", "true")
    signals = {
        "alt": "Prime Minister Narendra Modi",
        "figcaption": "addressing parliament",
        "page_title": "India News",
    }

    class _Prov:
        model = "stub-model"

        def complete(self, messages, tools=None, system=None):
            blob = " ".join(m.content for m in messages)
            assert "base64," not in blob.lower()
            assert "data:image" not in blob.lower()
            assert "person_names" in blob  # structured prompt
            return Response(
                content=json.dumps(
                    {
                        "description": "PM Modi speaking in parliament",
                        "person_names": ["Narendra Modi"],
                        "person_roles": ["Prime Minister"],
                        "context": "addressing parliament",
                    }
                ),
                model="stub-model",
            )

    out = summary.enrich_occurrence(signals, provider=_Prov())
    assert out.names_source in ("merged", "llm")
    assert "Narendra Modi" in out.person_names
    assert out.description


def test_enrich_occurrence_heuristic_only_when_disabled(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_SUMMARY_ENABLED", "false")
    calls = {"n": 0}

    class _Prov:
        def complete(self, *a, **k):
            calls["n"] += 1
            return Response(content="{}", model="x")

    out = summary.enrich_occurrence(
        {"alt": "Sachin Tendulkar batting"},
        provider=_Prov(),
    )
    assert calls["n"] == 0
    assert out.names_source == "heuristic"
    assert any("Sachin" in n for n in out.person_names)


def test_compose_structured_prompt_text_only():
    prompt = summary.compose_structured_prompt(
        {
            "alt": "a cat",
            "page_title": "Gallery",
            "image_url": "https://ex.test/cat.jpg",
        }
    )
    assert "person_names" in prompt and "Gallery" in prompt
    assert "base64" not in prompt.lower()


# ── extract page identity ────────────────────────────────────────────


def test_extract_captures_site_name_and_section():
    html = """
    <html><head>
      <title>Mary Kom - Wikipedia</title>
      <meta property="og:site_name" content="Wikimedia"/>
      <meta property="og:title" content="Mary Kom"/>
    </head><body>
      <h2>Early life</h2>
      <figure>
        <img src="/wiki/Special:FilePath/Mary.jpg" alt="Mary Kom boxing"/>
        <figcaption>Mary Kom in 2012</figcaption>
      </figure>
    </body></html>
    """
    result = extract_images(html, "https://en.wikipedia.org/wiki/Mary_Kom")
    assert result.site_name == "Wikimedia"
    assert "Mary Kom" in result.page_topic
    assert result.candidates
    # Section from nearest heading when present on the img's figure.
    sections = [c.section for c in result.candidates if c.section]
    assert any("Early life" in s for s in sections) or result.path_section


# ── migration idempotency ────────────────────────────────────────────


def test_identity_migration_sql_idempotent():
    sql = harvest_store._IDENTITY_COLUMNS_SQL
    assert "ADD COLUMN IF NOT EXISTS person_names" in sql
    assert "ADD COLUMN IF NOT EXISTS context" in sql
    assert "ADD COLUMN IF NOT EXISTS seed_category" in sql
    assert "ADD COLUMN IF NOT EXISTS license" in sql
    assert "has_named_person" in sql
    cur = MagicMock()
    harvest_store._migrate_identity_columns(cur)
    harvest_store._migrate_identity_columns(cur)
    # Called many statements twice (columns + indexes + FTS drop/create).
    assert cur.execute.call_count >= 40
    joined = " ".join(str(c.args[0]) for c in cur.execute.call_args_list if c.args)
    assert "person_names" in joined
    assert "occ_fts_idx" in joined
    assert "array_to_string(person_names" in joined or "person_names" in joined


def test_ensure_schema_calls_identity_migration():
    src = open(harvest_store.__file__, encoding="utf-8").read()
    assert "_migrate_identity_columns(cur)" in src


# ── search filter wiring (no live DB — structural + tool param surface) ─


def test_search_metadata_accepts_person_and_seed_filters(monkeypatch):
    captured = {}

    def fake_search(query="", **kwargs):
        captured["query"] = query
        captured.update(kwargs)
        return [
            {
                "image_sha256": "abc123def456",
                "source_kind": "img",
                "alt": "x",
                "person_names": ["Narendra Modi"],
                "context": "keynote",
                "seed": "Narendra Modi",
                "page_url": "https://ex.test/",
            }
        ]

    monkeypatch.setattr(harvest_store, "search_metadata", fake_search)
    # Patch the name the tool resolves after its lazy import.
    import orchestrator.image_harvest.store as store_mod

    monkeypatch.setattr(store_mod, "search_metadata", fake_search)

    out = _image_harvester(
        action="search_metadata",
        person_name="Modi",
        seed="Narendra Modi",
        discovery_source="wikipedia",
    )
    assert "match" in out.lower() or "Narendra" in out
    assert captured.get("person_name") == "Modi"
    assert captured.get("seed") == "Narendra Modi"
    assert captured.get("discovery_source") == "wikipedia"


def test_search_metadata_requires_query_or_filter():
    out = _image_harvester(action="search_metadata")
    assert out.startswith("error:")


def test_store_search_metadata_signature_has_new_filters():
    import inspect

    sig = inspect.signature(harvest_store.search_metadata)
    for name in (
        "person_name",
        "has_named_person",
        "seed",
        "seed_category",
        "discovery_source",
        "page_topic",
    ):
        assert name in sig.parameters


def test_list_images_signature_has_new_filters():
    import inspect

    sig = inspect.signature(harvest_store.list_images)
    for name in (
        "person_name",
        "has_named_person",
        "seed",
        "seed_category",
        "discovery_source",
        "page_topic",
    ):
        assert name in sig.parameters


def test_tool_schema_exposes_person_seed_filters():
    from orchestrator.tools import registry

    schema = next(s for s in registry.all_schemas() if s["name"] == "image_harvester")
    props = schema["parameters"]["properties"]
    for key in (
        "person_name",
        "has_named_person",
        "seed",
        "seed_category",
        "discovery_source",
        "page_topic",
    ):
        assert key in props
