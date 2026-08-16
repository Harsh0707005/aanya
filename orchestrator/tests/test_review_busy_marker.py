"""Real incident: a reload restart landed exactly during the reviewer's own
provider call (`tasks/review.review()`), because that call goes straight to
`load_provider().complete()` and never through `core.run()` — the only place
`busy_marker` (the reload-defer signal) is hooked. core.run() had already
returned and released busy_marker by the time review() started, so the
reloader saw "not busy" and killed the task mid-review.

These tests pin that review() now shows busy=1 for the duration of its
provider call, and 0 before/after — using the SAME busy_marker.read(pid)
mechanism the reloader itself polls.
"""

import os

import pytest

from orchestrator import busy_marker
from orchestrator.tasks import review as review_mod


@pytest.fixture(autouse=True)
def _isolated_marker_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(busy_marker, "MARKER_DIR", tmp_path)
    monkeypatch.setattr(busy_marker, "_count", 0)
    monkeypatch.setattr(busy_marker, "_swept", False)
    yield


def _mine() -> int:
    return busy_marker.read(os.getpid())


class _FakeResponse:
    def __init__(self, content: str) -> None:
        self.content = content


def test_review_marks_busy_during_the_provider_call(monkeypatch):
    seen = {}

    class _FakeProvider:
        def complete(self, messages, system=None):
            seen["during"] = _mine()
            return _FakeResponse("OK. Looks fine.")

    # review() imports load_provider from ..config lazily inside the try —
    # patch it at the source module so that import resolves to the fake.
    import orchestrator.config as config_mod
    monkeypatch.setattr(config_mod, "load_provider", lambda: _FakeProvider())

    assert _mine() == 0
    verdict, severity, note = review_mod.review("do the thing", "did the thing")
    assert seen["during"] == 1, "the provider call itself must be busy"
    assert _mine() == 0, "must clear once the call returns"
    assert verdict == "ok"


def test_review_clears_busy_marker_even_when_the_provider_raises(monkeypatch):
    class _BoomProvider:
        def complete(self, messages, system=None):
            raise RuntimeError("network blip")

    import orchestrator.config as config_mod
    monkeypatch.setattr(config_mod, "load_provider", lambda: _BoomProvider())

    assert _mine() == 0
    verdict, severity, note = review_mod.review("do the thing", "did the thing")
    # review() swallows the exception and degrades to "ok" (best-effort) —
    # the important thing here is the marker isn't left stuck above zero.
    assert verdict == "ok"
    assert _mine() == 0


def test_review_still_parses_concerns_correctly_with_the_wrap_in_place(monkeypatch):
    class _ConcernedProvider:
        def complete(self, messages, system=None):
            return _FakeResponse("CONCERNS [critical]: fabricated a precise figure")

    import orchestrator.config as config_mod
    monkeypatch.setattr(config_mod, "load_provider", lambda: _ConcernedProvider())

    verdict, severity, note = review_mod.review("do the thing", "did the thing")
    assert verdict == "concerns"
    assert severity == "critical"
    assert "fabricated" in note
    assert _mine() == 0
