"""A model provider refusing the call (out of credits, key rejected) hands the
turn to the next configured provider, and when none is left the caller gets a
labelled ProviderUnavailable, never a raw "Error code: 403" that a client could
mistake for its own sign-in failing."""

from __future__ import annotations

import pytest

from orchestrator import config, core, provider_errors, user_errors
from orchestrator.providers.base import Response


class _ApiError(Exception):
    def __init__(self, status, text):
        super().__init__(text)
        self.status_code = status


_CREDITS = _ApiError(403, "Error code: 403 - {'code': 'permission-denied', 'error': 'Your team "
                          "has either used all available credits or reached its monthly spending limit.'}")


def test_classify():
    assert provider_errors.classify(_CREDITS) == provider_errors.OUT_OF_CREDITS
    assert provider_errors.classify(_ApiError(401, "bad key")) == provider_errors.AUTH
    assert provider_errors.classify(_ApiError(402, "pay")) == provider_errors.OUT_OF_CREDITS
    assert provider_errors.classify(_ApiError(503, "down")) == provider_errors.UNAVAILABLE
    # Our own bugs and malformed requests are not the provider's failure.
    assert provider_errors.classify(_ApiError(400, "bad request")) is None
    assert provider_errors.classify(ValueError("oops")) is None


class _Failing:
    def __init__(self, exc):
        self.exc = exc
        self.calls = 0

    def complete(self, messages, tools=None, system=None):
        self.calls += 1
        raise self.exc


class _Answering:
    def __init__(self):
        self.calls = 0

    def complete(self, messages, tools=None, system=None):
        self.calls += 1
        return Response(content="the answer", model="fallback-model")


@pytest.fixture
def providers(monkeypatch):
    """grok fails with out-of-credits; deepseek (the default) answers."""
    grok, deepseek = _Failing(_CREDITS), _Answering()
    made = {"grok": grok, "deepseek": deepseek}

    monkeypatch.setattr(config, "provider_key",
                        lambda p: next((k for k, v in made.items() if v is p), None))
    monkeypatch.setattr(config, "fallback_providers",
                        lambda exclude=frozenset(): ((k, v) for k, v in made.items() if k not in exclude))
    # The switch now tries the judgment role first, then fallback_providers —
    # these tests exercise the fallback seam, so empty the role candidates.
    monkeypatch.setattr(config, "role_candidates", lambda role, exclude=frozenset(): iter(()))
    return made


def test_failed_provider_hands_over(providers):
    tried: list[str] = []
    switched = core._switch_provider_after_failure(_CREDITS, providers["grok"], tried)
    assert switched is not None
    assert switched[0] is providers["deepseek"]
    assert tried == ["grok"]


def test_no_provider_left_raises_labelled_error(providers):
    tried = ["deepseek"]
    with pytest.raises(provider_errors.ProviderUnavailable) as info:
        core._switch_provider_after_failure(_CREDITS, providers["grok"], tried)
    err = info.value
    assert err.provider == "deepseek" and err.reason == provider_errors.OUT_OF_CREDITS
    assert "sign" not in err.user_message.lower()
    assert "out of credits" in err.user_message
    assert user_errors.for_caller(err) == err.user_message
    meta = user_errors.meta_for_caller(err)
    assert meta["kind"] == "provider" and meta["reason"] == provider_errors.OUT_OF_CREDITS


def test_own_bug_is_not_swallowed(providers):
    assert core._switch_provider_after_failure(ValueError("bug"), providers["grok"], []) is None


def test_run_continues_on_next_provider(monkeypatch, providers):
    """A whole run whose routed provider is out of credits still answers."""
    monkeypatch.setattr(core, "detect_provider_override", lambda q: "grok")
    monkeypatch.setattr(core, "load_provider", lambda name=None: providers[name or "deepseek"])
    monkeypatch.setattr(core, "_RETRY_DELAYS_FOREGROUND", ())
    out = core.run("hello")
    assert out == "the answer"
    assert providers["grok"].calls == 1 and providers["deepseek"].calls == 1


# ---------------- model roles (judgment vs utility) ----------------

class _Stub:
    def __init__(self, model=None):
        self.model = model


@pytest.fixture
def _roles(monkeypatch):
    """Four providers all configured; each instantiates a _Stub carrying its
    role model. Clears the unhealthy cache and the default order overrides."""
    for k in ("claude", "openai", "deepseek", "gemini"):
        monkeypatch.setitem(config._PROVIDERS, k, _Stub)
        monkeypatch.setenv(config._API_KEY_ENV[k], "x")
    monkeypatch.delenv("AANYA_JUDGMENT_ORDER", raising=False)
    monkeypatch.delenv("AANYA_UTILITY_ORDER", raising=False)
    monkeypatch.setattr(config, "_ORIGINAL_LOAD_PROVIDER", config.load_provider)
    config._unhealthy.clear()
    yield
    config._unhealthy.clear()


def test_judgment_prefers_claude_then_deepseek_then_openai(_roles):
    assert config.role_candidates.__name__  # present
    keys = [k for k, _ in config.role_candidates("judgment")]
    assert keys[:3] == ["claude", "deepseek", "openai"]


def test_utility_prefers_the_cheap_deepseek_model(_roles):
    key, prov = next(config.role_candidates("utility"))
    assert key == "deepseek"
    assert prov.model == "deepseek-v4-flash"


def test_judgment_claude_uses_a_capable_model(_roles):
    key, prov = next(config.role_candidates("judgment"))
    assert key == "claude" and prov.model == "claude-sonnet-4-5"


def test_an_unhealthy_provider_is_skipped_until_it_recovers(_roles, monkeypatch):
    config.mark_provider_unhealthy("claude", ttl=600)
    assert type(config.provider_for_role("judgment")) is _Stub
    assert next(config.role_candidates("judgment"))[0] == "deepseek"
    # Expire the TTL -> claude is tried again.
    config._unhealthy["claude"] = 0.0
    assert next(config.role_candidates("judgment"))[0] == "claude"


def test_order_is_overridable_by_env(_roles, monkeypatch):
    monkeypatch.setenv("AANYA_JUDGMENT_ORDER", "deepseek, openai")
    assert next(config.role_candidates("judgment"))[0] == "deepseek"


def test_a_provider_without_a_key_is_skipped(_roles, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert next(config.role_candidates("judgment"))[0] == "deepseek"


def test_role_resolver_honours_a_patched_load_provider(monkeypatch):
    sentinel = object()
    monkeypatch.setattr(config, "load_provider", lambda *a, **k: sentinel)
    # provider_for_role must defer to the stub (the model-stubbing seam).
    assert config.provider_for_role("judgment") is sentinel
    assert config.provider_for_role("utility") is sentinel


def test_switch_marks_the_failed_provider_unhealthy(providers, monkeypatch):
    monkeypatch.setattr(config, "provider_key", lambda p: "grok" if p is providers["grok"] else None)
    config._unhealthy.pop("grok", None)
    core._switch_provider_after_failure(_CREDITS, providers["grok"], [])
    assert not config._is_healthy("grok")   # won't be re-picked by role selection
    config._unhealthy.pop("grok", None)
