"""Per-turn model-provider routing: explicit "ask Claude" / "use OpenAI" etc.

Default MODEL_PROVIDER stays the process default for normal turns. An override
applies to exactly one core.run() and never writes env/config.
"""

from __future__ import annotations

import pytest

from orchestrator import config, core
from orchestrator.config import detect_provider_override, resolve_provider_name
from orchestrator.providers.base import Response


# --- detection ----------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("ask Claude for this: what is 2+2", "claude"),
        ("Ask anthropic to explain recursion", "claude"),
        ("use OpenAI for this please", "openai"),
        ("USE gpt for this", "openai"),
        ("get Claude to answer this", "claude"),
        ("deepseek for this — summarize the file", "deepseek"),
        ("Claude answer this: capital of France?", "claude"),
        ("run this with claude", "claude"),
        ("run with openai", "openai"),
        ("have openai handle this", "openai"),
        ("have Claude answer whether this is right", "claude"),
        ("ASK DEEPSEEK: what's the weather", "deepseek"),
        ("ask gemini for this: what is 2+2", "gemini"),
        ("answer this with gemini", "gemini"),
        ("ask gemini what the capital of france is", "gemini"),
        ("have grok handle it", "grok"),
    ],
)
def test_detect_explicit_routing_phrases(text, expected):
    assert detect_provider_override(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "what is 2+2",
        "how many files in Downloads",
        "I like Claude and OpenAI",
        "claude_code should implement this",
        "use claude code to fix the bug",  # coding agent, not model routing
        "ask claude code to refactor this",
        "tell me about deepseek the company",
        # The name followed by a product word is about that product, not a
        # request to answer with the model (the real case that misrouted).
        "then if it does not work, use Grok web search. If that does not work, use SERP API",
        "use the openai api to transcribe",
        "use gemini api for embeddings",
        "use openai's key",
        "use grok-imagine for the video",
        # Common words that are also aliases never reroute.
        "use google for this please",
        "use google to search flights",
        "post it on x",
        "",
    ],
)
def test_no_override_without_explicit_request(text):
    assert detect_provider_override(text) is None


@pytest.mark.parametrize(
    "token, expected",
    [
        ("claude", "claude"),
        ("Anthropic", "claude"),
        ("GPT", "openai"),
        ("openai", "openai"),
        ("deepseek", "deepseek"),
        ("gemini", "gemini"),
        ("Google", "gemini"),
        ("nope", None),
        ("", None),
    ],
)
def test_resolve_provider_name(token, expected):
    assert resolve_provider_name(token) == expected


def test_new_registry_provider_is_matchable_without_alias(monkeypatch):
    """Adding a key to _PROVIDERS makes 'ask <name>' work with no alias map edit."""

    class FakeProvider:
        def __init__(self, model=None):
            pass

        def complete(self, *a, **k):
            return Response(content="ok", model="fake", tool_calls=[], raw={})

    monkeypatch.setitem(config._PROVIDERS, "gemini", FakeProvider)
    assert detect_provider_override("ask gemini for this") == "gemini"
    assert resolve_provider_name("gemini") == "gemini"


# --- load_provider ------------------------------------------------------------


def test_load_provider_default_reads_env(monkeypatch):
    calls = []

    class FakeDeepSeek:
        def __init__(self, model=None):
            calls.append("deepseek")

    class FakeClaude:
        def __init__(self, model=None):
            calls.append("claude")

    monkeypatch.setitem(config._PROVIDERS, "deepseek", FakeDeepSeek)
    monkeypatch.setitem(config._PROVIDERS, "claude", FakeClaude)
    monkeypatch.setenv("MODEL_PROVIDER", "deepseek")
    p = config.load_provider()
    assert isinstance(p, FakeDeepSeek)
    assert calls == ["deepseek"]


def test_load_provider_by_name_ignores_env_default(monkeypatch):
    class FakeDeepSeek:
        def __init__(self, model=None):
            pass

    class FakeClaude:
        def __init__(self, model=None):
            pass

    monkeypatch.setitem(config._PROVIDERS, "deepseek", FakeDeepSeek)
    monkeypatch.setitem(config._PROVIDERS, "claude", FakeClaude)
    monkeypatch.setenv("MODEL_PROVIDER", "deepseek")
    p = config.load_provider("anthropic")  # alias → claude
    assert isinstance(p, FakeClaude)


def test_load_provider_unknown_name_errors(monkeypatch):
    monkeypatch.setenv("MODEL_PROVIDER", "deepseek")
    with pytest.raises(RuntimeError, match="Unknown provider"):
        config.load_provider("not-a-provider")


# --- core.run integration -----------------------------------------------------


class _TrackingProvider:
    """Records that it was used; returns a plain-text answer (no tools)."""

    def __init__(self, label: str):
        self.label = label
        self.calls = 0
        self.last_system = None

    def complete(self, messages, tools=None, system=None):
        self.calls += 1
        self.last_system = system
        return Response(
            content=f"answer-from-{self.label}",
            model=self.label,
            tool_calls=[],
            raw={},
        )


@pytest.fixture
def routing_env(monkeypatch):
    """Default MODEL_PROVIDER=deepseek; each registry key → a tracking fake."""
    providers = {
        "deepseek": _TrackingProvider("deepseek"),
        "claude": _TrackingProvider("claude"),
        "openai": _TrackingProvider("openai"),
        "gemini": _TrackingProvider("gemini"),
    }

    class _Factory:
        def __init__(self, label):
            self._label = label

        def __call__(self, model=None):
            return providers[self._label]

    monkeypatch.setenv("MODEL_PROVIDER", "deepseek")
    monkeypatch.setenv("AANYA_THINKING", "off")   # the think-or-not call is a utility call of its own
    # Judgment routing needs API keys present and a clean health cache so a
    # normal turn deterministically picks the first judgment provider (claude).
    for _k in ("claude", "openai", "deepseek", "gemini"):
        monkeypatch.setenv(config._API_KEY_ENV[_k], "x")
    monkeypatch.delenv("AANYA_JUDGMENT_ORDER", raising=False)
    monkeypatch.setattr(config, "_ORIGINAL_LOAD_PROVIDER", config.load_provider)
    config._unhealthy.clear()
    monkeypatch.setitem(config._PROVIDERS, "deepseek", _Factory("deepseek"))
    monkeypatch.setitem(config._PROVIDERS, "claude", _Factory("claude"))
    monkeypatch.setitem(config._PROVIDERS, "openai", _Factory("openai"))
    monkeypatch.setitem(config._PROVIDERS, "gemini", _Factory("gemini"))

    monkeypatch.setattr(core, "log_exchange", lambda **k: None)
    monkeypatch.setattr(core.retrieval, "relevant_memories", lambda *a, **k: "")
    monkeypatch.setattr(core.history, "recent_turns", lambda *a, **k: [])
    monkeypatch.setattr(core.history, "recent_work", lambda *a, **k: "")
    monkeypatch.setattr(core.retrieval, "learned_workflows", lambda *a, **k: "")
    monkeypatch.setattr(core.retrieval, "tool_lessons", lambda *a, **k: "")
    monkeypatch.setattr(core.saved_workflows, "relevant_workflows", lambda *a, **k: "")

    return providers


def test_normal_turn_uses_the_best_judgment_provider(routing_env):
    # No override -> the judgment provider (claude first), not MODEL_PROVIDER.
    answer = core.run("what is 12 times 12")
    assert answer == "answer-from-claude"
    assert routing_env["claude"].calls == 1
    assert routing_env["deepseek"].calls == 0
    assert routing_env["openai"].calls == 0


def test_ask_claude_routes_to_anthropic(routing_env):
    answer = core.run("ask claude for this: what is the capital of France")
    assert answer == "answer-from-claude"
    assert routing_env["claude"].calls == 1
    assert routing_env["deepseek"].calls == 0


def test_use_openai_routes_to_openai(routing_env):
    answer = core.run("use openai for this — summarize briefly")
    assert answer == "answer-from-openai"
    assert routing_env["openai"].calls == 1
    assert routing_env["deepseek"].calls == 0


def test_ask_gemini_routes_to_gemini(routing_env):
    answer = core.run("ask gemini for this: what is 2+2")
    assert answer == "answer-from-gemini"
    assert routing_env["gemini"].calls == 1
    assert routing_env["deepseek"].calls == 0


def test_override_is_per_run_only_then_judgment_resumes(routing_env):
    # Override to openai for one run; the next plain run returns to judgment.
    assert core.run("use openai for this: hi") == "answer-from-openai"
    assert core.run("plain follow-up with no routing") == "answer-from-claude"
    assert routing_env["openai"].calls == 1
    assert routing_env["claude"].calls == 1


def test_routed_turn_still_gets_system_prompt(routing_env):
    core.run("ask claude for this: hello")
    sys_text = routing_env["claude"].last_system or ""
    assert len(sys_text) > 50  # real system prompt loaded, not empty
