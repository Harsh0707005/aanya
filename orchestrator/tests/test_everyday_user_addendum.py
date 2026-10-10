"""Anyone who isn't the owner gets the plain-language rules; the owner doesn't."""
import uuid

from orchestrator import core, user_scope
from orchestrator.providers.base import Response


class _Capture:
    def __init__(self):
        self.systems = []

    def complete(self, messages, tools=None, system=None):
        self.systems.append(system or "")
        return Response(content="ok", model="fake")


def _system_for(monkeypatch, uid):
    fake = _Capture()
    monkeypatch.setattr(core, "load_provider", lambda *a, **k: fake)
    monkeypatch.setattr(core, "log_exchange", lambda *a, **k: None)
    token = user_scope.set_current_user_id(uid)
    try:
        core.run("hello there")
    finally:
        user_scope.reset_current_user_id(token)
    return fake.systems[0]


def test_other_users_get_plain_language_rules(monkeypatch):
    system = _system_for(monkeypatch, uuid.uuid4())
    assert "The person you are talking to is not a developer" in system
    assert "never ask them to install anything" in system


def test_owner_keeps_the_technical_voice(monkeypatch):
    system = _system_for(monkeypatch, user_scope.OWNER_USER_ID)
    assert "The person you are talking to is not a developer" not in system


def test_no_user_bound_keeps_the_technical_voice(monkeypatch):
    system = _system_for(monkeypatch, None)
    assert "The person you are talking to is not a developer" not in system
