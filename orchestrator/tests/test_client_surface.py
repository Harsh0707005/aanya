"""The phone app asks for replies that can be skimmed (client_surface.py)."""
from orchestrator import client_surface, core
from orchestrator.providers.base import Response


class _Provider:
    def __init__(self):
        self.seen = []

    def complete(self, messages, tools=None, system=None):
        self.seen.append(messages[-1].content)
        return Response(content="ok", model="fake")


def _run(monkeypatch, surface, source="api"):
    provider = _Provider()
    monkeypatch.setenv("AANYA_NO_LEARN", "1")
    monkeypatch.setattr(core, "load_provider", lambda *a, **k: provider)
    token = client_surface.set_current(surface)
    try:
        core.run("is flight AI 128 on time", source=source)
    finally:
        client_surface.reset(token)
    return provider.seen[0]


def test_phone_turn_carries_the_skim_note(monkeypatch):
    sent = _run(monkeypatch, "phone")
    assert "reading this on their phone" in sent
    assert "markdown links" in sent


def test_other_callers_are_unchanged(monkeypatch):
    for surface in (None, "desktop", "PHONEish"):
        assert "on their phone" not in _run(monkeypatch, surface)


def test_a_worker_started_from_the_phone_reports_briefly(monkeypatch):
    sent = _run(monkeypatch, "phone", source="task:t1:check the flight")
    assert "read your result on their phone" in sent
    assert "reading this on their phone" not in sent


def test_unknown_values_are_ignored():
    token = client_surface.set_current("  Phone ")
    assert client_surface.current() == "phone"
    client_surface.reset(token)
    token = client_surface.set_current("tablet")
    assert client_surface.current() is None
    client_surface.reset(token)
