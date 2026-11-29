"""Personal new-chat suggestions (orchestrator/suggestions.py)."""

import pytest

import pytest

from orchestrator import suggestions


@pytest.fixture(autouse=True)
def _clean_failures():
    suggestions._FAILED_AT.clear()
    yield
    suggestions._FAILED_AT.clear()


def test_parse_keeps_good_cards_and_known_icons():
    raw = '''Here: {"name": "Harsh", "suggestions": [
      {"text": "Draft the reply to Franz about the V2 scope.", "icon": "mail"},
      {"text": "Check on the Orderly build", "icon": "rocket"},
      {"text": "Check on the Orderly build", "icon": "task"},
      {"text": "x", "icon": "chat"},
      {"text": "What's pending on the Veloxa board", "icon": "task"}]}'''
    d = suggestions._parse(raw)
    assert d["name"] == "Harsh"
    assert [s["text"] for s in d["suggestions"]] == [
        "Draft the reply to Franz about the V2 scope", "Check on the Orderly build",
        "What's pending on the Veloxa board"]
    assert d["suggestions"][1]["icon"] == "chat"  # unknown icon -> chat


@pytest.mark.parametrize("name", ["owner", "null", None, ""])
def test_placeholder_names_are_dropped(name):
    d = suggestions._parse('{"name": %s, "suggestions": [{"text": "Plan my week"}, {"text": "Check my inbox"}]}'
                           % ('null' if name is None else f'"{name}"'))
    assert d["name"] is None


def test_unparseable_or_thin_output_falls_back():
    assert suggestions._parse("no json here") is None
    assert suggestions._parse('{"suggestions": [{"text": "only one"}]}') is None


def test_no_context_gives_defaults_without_a_model_call(monkeypatch, tmp_path):
    monkeypatch.setenv("AANYA_HOME", str(tmp_path))
    suggestions._CACHE.clear()
    monkeypatch.setattr(suggestions, "_context", lambda: "")
    out = suggestions.for_current_user(wait=True)
    assert out["personal"] is False and out["suggestions"] == suggestions.DEFAULTS


def test_cached_cards_are_served_instantly(monkeypatch, tmp_path):
    import time

    monkeypatch.setenv("AANYA_HOME", str(tmp_path))
    suggestions._CACHE.clear()
    calls = []
    monkeypatch.setattr(suggestions, "generate", lambda: calls.append(1) or {
        "name": "Harsh", "suggestions": [{"text": "Plan my week", "icon": "calendar"},
                                         {"text": "Check my inbox", "icon": "mail"}]})
    first = suggestions.for_current_user(wait=True)
    assert first["personal"] and first["name"] == "Harsh"
    suggestions._CACHE.clear()  # a restart: read back from the file
    again = suggestions.for_current_user(wait=False)
    assert again["suggestions"] == first["suggestions"] and len(calls) == 1
    assert time.time() - again["at"] < 60


def test_failed_generation_is_not_retried_on_every_poll(monkeypatch):
    calls = []
    monkeypatch.setattr(suggestions, "_load_cached", lambda key: None)
    monkeypatch.setattr(suggestions, "generate", lambda: calls.append(1) or None)
    suggestions._FAILED_AT.clear()
    for _ in range(5):
        out = suggestions.for_current_user(wait=True)
        assert out["personal"] is False
    assert len(calls) == 1
    suggestions._FAILED_AT.clear()
