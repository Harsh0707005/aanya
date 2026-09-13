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


def test_heuristic_rejects_wikimedia_foundation_org_name():
    out = names.extract_names_heuristic(
        {
            "page_title": "File:Example.jpg - Wikimedia Commons",
            "nearby_text": (
                "This file is from the Wikimedia Foundation and is available "
                "under Creative Commons licensing on Wikipedia."
            ),
            "alt": "Wikimedia Foundation logo placeholder",
        }
    )
    joined = " ".join(out.person_names).casefold()
    assert "wikimedia foundation" not in joined
    assert "creative commons" not in joined
    # Real human names in the same pass must still survive.
    out2 = names.extract_names_heuristic(
        {"alt": "A. R. Rahman performing live", "page_title": "A. R. Rahman"}
    )
    assert any("Rahman" in n for n in out2.person_names)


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


def test_seed_from_person_precise_source_becomes_person_names():
    """Commons/Wikidata person seeds must land in person_names offline (no LLM)."""
    out = names.extract_names_heuristic(
        {
            "seed": "Narendra Modi",
            "seed_is_person": True,
            "discovery_source": "commons_depicts",
            "page_topic": "Narendra Modi",
        }
    )
    assert out.person_names[0] == "Narendra Modi"
    assert out.names_source in ("seed", "seed+heuristic")
    assert out.summary_json.get("seed") == "Narendra Modi"
    assert out.summary_json.get("seed_trusted") is True
    assert out.summary_json.get("discovery_source") == "commons_depicts"


def test_seed_from_wikidata_p18_without_flag():
    out = names.extract_names_heuristic(
        {
            "seed": "Mary Kom",
            "discovery_source": "wikidata_p18",
        }
    )
    assert "Mary Kom" in out.person_names
    assert out.person_names[0] == "Mary Kom"


def test_category_seed_is_not_a_person_name():
    out = names.extract_names_heuristic(
        {
            "seed": "Category:Portrait photographs",
            "page_topic": "x",
            "discovery_source": "commons_category",
        }
    )
    assert out.person_names == []
    assert out.summary_json.get("seed_trusted") is not True


def test_seed_leads_when_merged_with_heuristic_hits():
    out = names.extract_names_heuristic(
        {
            "seed": "Narendra Modi",
            "seed_is_person": True,
            "discovery_source": "commons_depicts",
            "alt": "Amit Shah at the podium",
        }
    )
    assert out.person_names[0] == "Narendra Modi"
    assert any("Amit Shah" in n for n in out.person_names)
    assert out.names_source == "seed+heuristic"


def test_runner_passes_seed_provenance_into_heuristic_signals():
    """Structural: _ingest_candidate must feed seed/discovery into the heuristic."""
    import inspect

    from orchestrator.image_harvest import runner

    src = inspect.getsource(runner.HarvestRunner._ingest_candidate)
    assert "seed_is_person" in src
    assert "discovery_source" in src
    assert "seed_person" in src
    assert "commons_depicts" in src


@pytest.mark.parametrize(
    "chrome",
    [
        "The Guardian",
        "Guardian Holidays",
        "Travel Deals",
        "City Breaks",
        "App Store",
        "World News App",
        "Google Play",
        "Solar System Exploration",
        "Rijksmuseum Amsterdam",
        "Smithsonian American Art Museum National Portrait Gallery",
        "Official BBC",
        "Doctor Who Merch",
    ],
)
def test_heuristic_rejects_site_chrome_as_person_names(chrome):
    from orchestrator.image_harvest.namegen import is_plausible_person_name

    assert is_plausible_person_name(chrome) is False
    assert names._looks_like_name(chrome) is False
    out = names.extract_names_heuristic(
        {"nearby_text": chrome, "page_title": chrome, "alt": chrome}
    )
    assert chrome not in out.person_names
    assert not any(_case_key_eq(chrome, n) for n in out.person_names)


def _case_key_eq(a: str, b: str) -> bool:
    return a.casefold().strip() == b.casefold().strip()


@pytest.mark.parametrize(
    "person",
    [
        "Mary Kom",
        "Narendra Modi",
        "A. P. J. Abdul Kalam",
        "Sachin Tendulkar",
        "Mamata Banerjee",
        "Ratan Tata",
        "Sundar Pichai",
    ],
)
def test_heuristic_still_accepts_real_person_names(person):
    from orchestrator.image_harvest.namegen import is_plausible_person_name

    assert is_plausible_person_name(person) is True
    assert names._looks_like_name(person) is True
    out = names.extract_names_heuristic({"alt": person, "page_title": person})
    assert any(_case_key_eq(person, n) or person in n for n in out.person_names)


def test_the_article_plus_surname_exception_keeps_curated_token():
    """'The Singh' keeps Singh (curated surname); 'The Guardian' does not."""
    assert names._looks_like_name("The Singh") is True
    assert names._looks_like_name("The Guardian") is False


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
    # Called many statements twice (columns + indexes + FTS drop/create),
    # each under SAVEPOINT + RELEASE.
    assert cur.execute.call_count >= 40
    joined = " ".join(str(c.args[0]) for c in cur.execute.call_args_list if c.args)
    assert "person_names" in joined
    assert "occ_fts_idx" in joined
    assert "arr_to_text" in joined


def test_fts_index_ddl_has_no_non_immutable_array_to_string():
    """CREATE INDEX expressions must not use bare array_to_string (STABLE)."""
    fts = harvest_store._OCC_FTS_INDEX_SQL
    assert "CREATE INDEX" in fts
    assert "to_tsvector('english'" in fts
    # Bare array_to_string in the index expression is the production failure.
    assert "array_to_string(" not in fts
    assert "image_harvest.arr_to_text(person_names)" in fts
    # Helper itself may wrap array_to_string, but must be marked IMMUTABLE.
    fn = harvest_store._ARR_TO_TEXT_FN_SQL
    assert "IMMUTABLE" in fn
    assert "array_to_string" in fn
    # Every CREATE INDEX emitted by identity/focus migrations: no bare
    # array_to_string / one-arg to_tsvector in the index expression.
    for stmt in (
        harvest_store._FOCUS_INDEX_STATEMENTS
        + harvest_store._IDENTITY_INDEX_STATEMENTS
        + [harvest_store._OCC_FTS_INDEX_SQL]
    ):
        assert "array_to_string(" not in stmt
        assert "to_tsvector(" not in stmt or "to_tsvector('english'" in stmt


def test_ddl_loop_continues_past_failing_statement():
    """A failing CREATE INDEX must not block later/prior ALTERs (savepoints)."""

    class FakeCursor:
        def __init__(self) -> None:
            self.executed: list[str] = []
            self._fail_on = "CREATE INDEX IF NOT EXISTS boom_idx"

        def execute(self, sql, params=None):
            text = sql if isinstance(sql, str) else str(sql)
            self.executed.append(text)
            if text.startswith("SAVEPOINT") or text.startswith("RELEASE") or text.startswith(
                "ROLLBACK TO"
            ):
                return
            if self._fail_on in text:
                raise RuntimeError(
                    "functions in index expression must be marked IMMUTABLE"
                )

    statements = [
        "ALTER TABLE image_harvest.images ADD COLUMN IF NOT EXISTS person_names TEXT[]",
        "CREATE INDEX IF NOT EXISTS boom_idx ON image_harvest.images (person_names)",
        "ALTER TABLE image_harvest.images ADD COLUMN IF NOT EXISTS has_named_person BOOLEAN NOT NULL DEFAULT false",
    ]
    cur = FakeCursor()
    failures = harvest_store._run_ddl_statements(cur, statements, label="test")
    assert len(failures) == 1
    assert "boom_idx" in failures[0]
    assert "IMMUTABLE" in failures[0]
    # Both ALTERs ran despite the middle index failing.
    alters = [s for s in cur.executed if s.startswith("ALTER TABLE")]
    assert len(alters) == 2
    assert any("person_names" in s for s in alters)
    assert any("has_named_person" in s for s in alters)
    assert any(s.startswith("ROLLBACK TO SAVEPOINT") for s in cur.executed)


def test_ensure_schema_retries_after_partial_failure(monkeypatch):
    """Partial DDL failure must leave _schema_ready False so the next connect retries."""
    harvest_store._schema_ready = False
    harvest_store._schema_failures = []

    class FakeConn:
        def __init__(self) -> None:
            self.commits = 0

        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            text = sql if isinstance(sql, str) else str(sql)
            if "pg_advisory_xact_lock" in text:
                return
            if "occ_fts_idx" in text and "CREATE INDEX" in text.upper():
                raise RuntimeError(
                    "functions in index expression must be marked IMMUTABLE"
                )

        def fetchone(self):
            return None

        def commit(self):
            self.commits += 1

    # Drive ensure via the real migrators but a cursor that fails only on FTS create.
    # Patch _run_ddl_statements' inner path by using a conn whose cursor fails on FTS.
    real_run = harvest_store._run_ddl_statements

    def run_with_fail(cur, statements, *, label):
        # Use a wrapper cursor that fails on the FTS create only.
        class Wrap:
            def execute(self, sql, params=None):
                text = sql if isinstance(sql, str) else str(sql)
                if text.startswith("SAVEPOINT") or text.startswith("RELEASE") or text.startswith(
                    "ROLLBACK TO"
                ):
                    return
                if "CREATE INDEX IF NOT EXISTS occ_fts_idx" in " ".join(text.split()):
                    raise RuntimeError(
                        "functions in index expression must be marked IMMUTABLE"
                    )
                return None

            def fetchone(self):
                return None

        return real_run(Wrap(), statements, label=label)

    monkeypatch.setattr(harvest_store, "_run_ddl_statements", run_with_fail)
    # Also stub occ_upsert so it doesn't need a real fetchone path beyond Wrap.
    monkeypatch.setattr(
        harvest_store, "_migrate_occ_upsert_idx", lambda cur: []
    )

    conn = FakeConn()
    # Bypass bootstrap body by making _SCHEMA_STATEMENTS empty for this test.
    monkeypatch.setattr(harvest_store, "_SCHEMA_STATEMENTS", [])
    harvest_store._ensure_schema(conn)
    assert harvest_store._schema_ready is False
    assert conn.commits == 1
    assert any("occ_fts_idx" in f or "IMMUTABLE" in f for f in harvest_store._schema_failures)

    # A second ensure still attempts (not permanently poisoned).
    harvest_store._ensure_schema(conn)
    assert harvest_store._schema_ready is False
    assert conn.commits == 2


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
