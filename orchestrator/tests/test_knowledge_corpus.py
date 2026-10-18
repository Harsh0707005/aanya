"""The retrievable knowledge corpus: chunk long documents, store them, and pull
the right section back by hybrid search — so "learn X" means recall-on-demand,
not a filepath aanya must re-read."""

from __future__ import annotations

import os

import pytest

from orchestrator.memory import knowledge as k

_DB = os.environ.get("DATABASE_URL", "")
needs_db = pytest.mark.skipif(not _DB, reason="needs DATABASE_URL")

_DOC = """# Web Security Reference

## SQL Injection
### Blind
Time-based blind SQL injection uses a payload that delays the server's response
(for example SLEEP(5)) to infer one bit at a time when no output is reflected.

## SSRF
Server-side request forgery makes the server fetch a URL the attacker controls;
the classic target is the cloud metadata endpoint at 169.254.169.254.

## XSS
Stored cross-site scripting persists a script in the application's data so it
runs in every viewer's browser later.
"""


# ── chunking (no DB) ─────────────────────────────────────────────

def test_chunks_by_section_with_breadcrumb():
    chunks = k.chunk_document("Web Security Reference", _DOC)
    headings = [h for h, _ in chunks]
    # Each chunk's breadcrumb is rooted at the H1 and names its section, once.
    assert any("SQL Injection › Blind" in h for h in headings)
    assert any(h.endswith("SSRF") for h in headings)
    # The title is never doubled into the breadcrumb.
    assert not any("Reference › Web Security Reference" in h for h in headings)


def test_huge_section_is_split_with_overlap():
    big = "# Doc\n\n## Big\n\n" + ("A sentence that keeps going. " * 2000)
    chunks = k.chunk_document("Doc", big)
    assert len(chunks) > 1
    assert all(len(b) <= k._CHUNK_HARD_CHARS for _, b in chunks)


def test_no_headings_falls_back_to_title():
    chunks = k.chunk_document("Loose Notes", "Just a paragraph of prose with no headings at all.")
    assert chunks and chunks[0][0] == "Loose Notes"


# ── store + retrieve (DB) ────────────────────────────────────────

@pytest.fixture
def clean():
    if not _DB:
        pytest.skip("needs DATABASE_URL")
    for d in k.list_docs():
        k.forget_doc(d["id"])
    yield
    for d in k.list_docs():
        k.forget_doc(d["id"])


@needs_db
def test_ingest_is_idempotent_by_title(clean):
    r1 = k.ingest_document("Web Security Reference", _DOC, topic="security")
    assert r1["ok"] and r1["chunks"] >= 3 and not r1["unchanged"]
    r2 = k.ingest_document("Web Security Reference", _DOC, topic="security")
    assert r2["ok"] and r2["unchanged"] and r2["chunks"] == 0
    assert len(k.list_docs()) == 1  # not duplicated


@needs_db
def test_changed_content_replaces_chunks(clean):
    k.ingest_document("Doc", "# Doc\n\n## A\n\nalpha content here for the section, written out at enough length to pass the minimum.")
    k.ingest_document("Doc", "# Doc\n\n## B\n\nbravo content, now completely different text, also long enough to clear the ingest minimum easily.")
    hits = k.search("bravo", limit=5)
    assert hits and any("bravo" in h["body"] for h in hits)
    assert not k.search("alpha content", limit=5) or \
        all("alpha" not in h["body"] for h in k.search("alpha content", limit=5))


@needs_db
def test_hybrid_search_finds_the_right_section(clean):
    k.ingest_document("Web Security Reference", _DOC, source_path="~/Documents/aanya/x.md")
    ssrf = k.search("make the server fetch the cloud metadata endpoint", limit=3)
    assert ssrf and "SSRF" in (ssrf[0]["heading"] or "")
    # An exact keyword the embedding might miss still lands via full-text.
    assert any("169.254.169.254" in h["body"] for h in k.search("169.254.169.254", limit=5))


@needs_db
def test_relevant_block_is_budgeted_and_cites_source(clean):
    k.ingest_document("Web Security Reference", _DOC, source_path="~/Documents/aanya/x.md")
    block = k.relevant_knowledge("time based blind sql injection", max_chars=2000)
    assert "knowledge base" in block.lower()
    assert "SQL Injection" in block
    assert "~/Documents/aanya/x.md" in block
    assert len(block) <= 2600  # budget + framing, not the whole document


@needs_db
def test_empty_corpus_is_cheap_and_silent(clean):
    assert not k.has_corpus()
    assert k.relevant_knowledge("anything at all") == ""


@needs_db
def test_forget_removes_it(clean):
    k.ingest_document("Temp Doc", _DOC)
    doc_id = k.list_docs()[0]["id"]
    assert k.forget_doc(doc_id)
    assert not k.search("SSRF", limit=5)


def test_no_db_degrades_to_noop(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(k, "_schema_ready", False)
    assert k.ingest_document("x", "some content here that is long enough to pass")["ok"] is False
    assert k.search("x") == []
    assert k.relevant_knowledge("x") == ""
    assert k.has_corpus() is False
