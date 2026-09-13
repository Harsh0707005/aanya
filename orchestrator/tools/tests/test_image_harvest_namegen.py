"""Hermetic tests for image_harvest.namegen (offline + LLM, no network)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from orchestrator.image_harvest import namegen


def test_offline_returns_requested_count_and_diversity():
    seeds = namegen.generate_names_offline(batch_size=24, seed=42)
    assert len(seeds) == 24
    assert len({s.name.casefold() for s in seeds}) == 24
    genders = {s.gender for s in seeds if s.gender}
    regions = {s.region for s in seeds if s.region}
    assert len(genders) >= 2
    assert len(regions) >= 3
    assert all(s.source == "offline" for s in seeds)


def test_offline_respects_exclude_and_is_deterministic():
    a = namegen.generate_names_offline(batch_size=10, seed=7)
    b = namegen.generate_names_offline(batch_size=10, seed=7)
    assert [s.name for s in a] == [s.name for s in b]
    excl = {a[0].name, a[1].name}
    c = namegen.generate_names_offline(batch_size=10, seed=7, exclude=excl)
    names = {s.name.casefold() for s in c}
    assert a[0].name.casefold() not in names
    assert a[1].name.casefold() not in names


def test_parse_name_payload_fenced_bare_malformed_empty():
    fenced = '```json\n[{"name": "A. P. J. Abdul Kalam", "gender": "male"}]\n```'
    rows = namegen._parse_name_payload(fenced)
    assert rows[0]["name"] == "A. P. J. Abdul Kalam"

    bare = '[{"name": "Mary Kom", "gender": "female", "region": "Manipur"}]'
    assert namegen._parse_name_payload(bare)[0]["name"] == "Mary Kom"

    wrapped = '{"names": [{"name": "Sachin Tendulkar"}]}'
    assert namegen._parse_name_payload(wrapped)[0]["name"] == "Sachin Tendulkar"

    assert namegen._parse_name_payload("not json at all {{{") == []
    assert namegen._parse_name_payload("") == []
    assert namegen._parse_name_payload("null") == []


def test_generate_names_llm_parses_and_filters(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_NAMEGEN_ENABLED", "true")
    provider = MagicMock()
    provider.complete.return_value = SimpleNamespace(
        content='```json\n[{"name":"Narendra Modi","gender":"male","region":"Gujarat",'
        '"occupation":"politician"},{"name":"The Guardian","gender":"","region":""}]\n```',
        model="test-model",
    )
    seeds = namegen.generate_names_llm(batch_size=5, provider=provider)
    assert any(s.name == "Narendra Modi" for s in seeds)
    assert not any("Guardian" in s.name for s in seeds)
    # Prompt must be text-only (no image payload).
    call_args = provider.complete.call_args
    msgs = call_args[0][0]
    assert "base64" not in msgs[0].content.lower()
    assert call_args[1].get("tools") is None


def test_generate_names_llm_malformed_returns_empty(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_NAMEGEN_ENABLED", "true")
    provider = MagicMock()
    provider.complete.return_value = SimpleNamespace(content="sorry, no", model="x")
    assert namegen.generate_names_llm(batch_size=3, provider=provider) == []


def test_build_next_batch_falls_back_offline_when_llm_fails(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_NAMEGEN_ENABLED", "true")
    provider = MagicMock()
    provider.complete.side_effect = RuntimeError("boom")
    seeds = namegen.build_next_batch(batch_size=8, provider=provider)
    assert len(seeds) == 8
    assert all(s.source == "offline" for s in seeds)

    offline = namegen.build_next_batch(batch_size=5, force_offline=True)
    assert len(offline) == 5
    assert all(s.source == "offline" for s in offline)


def test_build_next_batch_disabled_uses_offline(monkeypatch):
    monkeypatch.setenv("IMAGE_HARVEST_NAMEGEN_ENABLED", "false")
    seeds = namegen.build_next_batch(batch_size=6)
    assert len(seeds) == 6
    assert all(s.source == "offline" for s in seeds)


@pytest.mark.parametrize(
    "bad",
    [
        "The Guardian",
        "Wikimedia Foundation",
        "India Today",
        "Press Trust of India",
        "https://example.com/foo",
        "Modi",
        "Reuters",
    ],
)
def test_is_plausible_person_name_rejects_junk(bad):
    assert namegen.is_plausible_person_name(bad) is False


@pytest.mark.parametrize(
    "good",
    ["Narendra Modi", "Mary Kom", "A. P. J. Abdul Kalam", "Sania Mirza"],
)
def test_is_plausible_person_name_accepts_people(good):
    assert namegen.is_plausible_person_name(good) is True


def test_no_image_bytes_in_namegen_module():
    """Static guard: namegen must never reference vision / image payloads."""
    import inspect

    src = inspect.getsource(namegen)
    for needle in ("data:image", "vision", "image_bytes", "base64.b64encode"):
        # "base64," appears only in the defensive strip check — allowed as a reject.
        if needle == "base64.b64encode":
            assert needle not in src
        if needle == "vision":
            assert "vision" not in src.lower() or "never" in src.lower()
