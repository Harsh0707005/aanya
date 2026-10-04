"""Tests for per-app control memory + the post-task reflection engine.

Storage-layer tests use a real DB when DATABASE_URL is set (cleaned up after),
and are skipped otherwise. Logic tests (tool dispatch, reflect parsing/storing)
monkeypatch the store so they run anywhere with no DB and no network."""

from __future__ import annotations

import os

import pytest

from orchestrator import app_memory, reflect
from orchestrator.tools import app_note as app_note_tool

_HAS_DB = bool(os.environ.get("DATABASE_URL"))
_probe = f"zztestapp_{os.getpid()}"


# --------------------------------------------------------------------------
# Logic tests — no DB, no network (monkeypatched store)
# --------------------------------------------------------------------------


def test_maps_for_query_whole_word_match(monkeypatch):
    monkeypatch.setattr(app_memory, "known_apps", lambda: ["finder", "slack"])
    monkeypatch.setattr(
        app_memory, "render_map",
        lambda app, cap=20: f"MAP[{app}]" if app in ("finder", "slack") else "",
    )
    # names present as whole words -> matched
    out = app_memory.maps_for_query("open Finder and search")
    assert "MAP[finder]" in out and "MAP[slack]" not in out
    # substring only (safariland) must NOT match a known 'safari'
    monkeypatch.setattr(app_memory, "known_apps", lambda: ["safari"])
    assert app_memory.maps_for_query("visit safariland today") == ""


def test_app_note_tool_dispatch(monkeypatch):
    saved = []
    monkeypatch.setattr(app_memory, "add",
                        lambda app, note, kind="note", source="agent": saved.append((app, note, kind)) or True)
    monkeypatch.setattr(app_memory, "render_map", lambda app, cap=20: "notes here" if saved else "")
    monkeypatch.setattr(app_memory, "known_apps", lambda: ["finder"] if saved else [])
    monkeypatch.setattr(app_memory, "forget", lambda app, note=None: 1)

    assert app_note_tool._app_note("nonsense").startswith("error:")
    assert "required" in app_note_tool._app_note("save", note="x").lower()  # no app
    r = app_note_tool._app_note("save", app="Finder", note="search field not in AX tree", kind="quirk")
    assert "Saved" in r and saved and saved[0][2] == "quirk"
    assert "notes here" in app_note_tool._app_note("recall", app="Finder")
    assert "finder" in app_note_tool._app_note("list_apps").lower()
    assert "Removed" in app_note_tool._app_note("forget", app="Finder", note="x")


def test_reflect_store_routes_findings(monkeypatch):
    app_saved, fact_saved = [], []
    monkeypatch.setattr(app_memory, "add",
                        lambda app, note, kind="note", source="agent": app_saved.append((app, kind, source)) or True)
    monkeypatch.setattr(reflect.memory_store, "all_memories", lambda: [])
    monkeypatch.setattr(reflect.memory_store, "entities_for_memories", lambda ids: {})

    def fake_store_fact(existing, fact, source_exchange_id=None, entity_index=None):
        fact_saved.append(fact)
        return (len(fact_saved), set())

    monkeypatch.setattr(reflect, "_store_fact", fake_store_fact)

    reflect._store({
        "app_notes": [
            {"app": "Finder", "kind": "quirk", "note": "search field not in AX tree; use vision"},
            {"app": "", "note": "dropped — no app"},
        ],
        "findings": [
            {"type": "feedback", "content": "Go to vision immediately when a control is missing from the AX tree.", "confidence": 0.9},
            {"type": "feedback", "content": ""},  # dropped — empty
        ],
    })
    assert app_saved == [("Finder", "quirk", "reflection")]
    assert len(fact_saved) == 1 and "vision" in fact_saved[0]["content"]


def test_reflect_store_tolerates_junk():
    reflect._store(None)          # not a dict
    reflect._store({})            # empty
    reflect._store({"app_notes": "nope", "findings": 5})  # wrong types — no crash


def test_reflect_main_needs_two_actions(monkeypatch):
    monkeypatch.setattr(reflect.memory_store, "get_exchange", lambda i: {"query": "q", "response": "r"})
    monkeypatch.setattr(reflect.memory_store, "actions_for_exchanges", lambda ids: [{"tool_name": "x", "status": "ok"}])
    called = {"llm": False}
    monkeypatch.setattr(reflect, "load_provider", lambda: (_ for _ in ()).throw(AssertionError("should not call LLM")))
    reflect.main(1)  # only 1 action -> returns before any LLM call
    assert not called["llm"]


def test_reflect_main_end_to_end_with_fake_provider(monkeypatch):
    monkeypatch.setattr(reflect.memory_store, "get_exchange",
                        lambda i: {"query": "open Finder and search hc verma", "response": "done"})
    monkeypatch.setattr(reflect.memory_store, "actions_for_exchanges", lambda ids: [
        {"tool_name": "desktop_control", "status": "ok", "full_args": "action=activate_app app_name=Finder"},
        {"tool_name": "desktop_control", "status": "error", "full_args": "action=find_element role=AXTextField",
         "result_preview": "element not found"},
        {"tool_name": "desktop_control", "status": "ok", "full_args": "action=click_where_vision_says"},
    ])

    class FakeResp:
        content = '{"app_notes":[{"app":"Finder","kind":"quirk","note":"search field not in AX tree; use vision"}],"findings":[]}'

    class FakeProvider:
        def complete(self, messages, system=None):
            assert "FAILED" in messages[0].content or "[ERROR]" in messages[0].content  # failures included
            return FakeResp()

    monkeypatch.setattr(reflect, "load_provider", lambda: FakeProvider())
    stored = []
    monkeypatch.setattr(app_memory, "add",
                        lambda app, note, kind="note", source="agent": stored.append((app, kind)) or True)
    reflect.main(1)
    assert ("Finder", "quirk") in stored


# --------------------------------------------------------------------------
# Real-DB round trip (skipped without DATABASE_URL)
# --------------------------------------------------------------------------


@pytest.mark.skipif(not _HAS_DB, reason="needs DATABASE_URL")
def test_app_memory_roundtrip_real_db():
    try:
        assert app_memory.add(_probe, "search not in AX tree; use vision", kind="quirk")
        assert app_memory.add(_probe, "Cmd+F opens search", kind="path")
        assert app_memory.add(_probe, "search not in AX tree; use vision", kind="quirk")  # reinforce
        rows = app_memory.recall(_probe)
        assert len(rows) == 2
        assert rows[0]["support_count"] == 2  # the reinforced one ranks first
        assert _probe in app_memory.known_apps()
        m = app_memory.maps_for_query(f"do something in {_probe} now")
        assert "vision" in m
    finally:
        removed = app_memory.forget(_probe)
        assert removed >= 2


def test_degrades_without_db(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "")
    # empty DSN -> _connect returns None -> every op is a safe no-op
    assert app_memory.add("x", "y") is False
    assert app_memory.recall("x") == []
    assert app_memory.known_apps() == []
    assert app_memory.maps_for_query("x") == ""
    assert app_memory.forget("x") == 0
