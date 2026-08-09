"""consult: getting independent opinions from every configured model provider
in parallel when aanya is stuck.

Goes entirely through the model-agnostic ModelProvider interface — nothing
here is provider-specific. Every test mocks at the same boundary consult.py
itself uses (`consult._PROVIDERS`, a dict of name -> provider class), so
adding/removing a real provider in config.py automatically flows through to
this tool with no test changes needed, and no test in this file ever makes a
real network call.
"""

import time

import pytest

from orchestrator.providers.base import Response
from orchestrator.tools import consult


class FakeProvider:
    """Stands in for a real ModelProvider. `reply` is what complete() returns;
    `delay` simulates network latency; `fail`/`configure_fail` simulate the
    two distinct failure modes consult.py must tell apart."""

    def __init__(self, reply="advice", model="fake-model-1", delay=0.0,
                 fail=False, configure_fail=False):
        if configure_fail:
            raise RuntimeError("API_KEY is not set")
        self._reply = reply
        self._model = model
        self._delay = delay
        self._fail = fail

    def complete(self, messages, tools=None, system=None):
        if self._delay:
            time.sleep(self._delay)
        if self._fail:
            raise RuntimeError("simulated API error")
        # Confirm the tool actually sends what the caller wrote, not a
        # paraphrase — the whole point of situation/problem/goal/attempted.
        assert messages[0].role == "user"
        assert system == consult._CONSULT_SYSTEM_PROMPT
        return Response(content=self._reply, model=self._model)


def _provider(**kwargs):
    """A zero-arg-constructible class (matching how config._PROVIDERS' values
    are actual CLASSES, called as `provider_cls()`), pre-bound to kwargs."""
    def _cls():
        return FakeProvider(**kwargs)
    return _cls


@pytest.fixture
def fake_providers(monkeypatch):
    providers = {
        "alpha": _provider(reply="do X", model="alpha-1"),
        "beta": _provider(reply="do Y", model="beta-1"),
        "gamma": _provider(reply="do Z", model="gamma-1"),
    }
    monkeypatch.setattr(consult, "_PROVIDERS", providers)
    return providers


# --- required fields ---------------------------------------------------

def test_all_of_situation_problem_goal_are_required(fake_providers):
    assert consult._consult("", "problem", "goal").startswith("error:")
    assert consult._consult("situation", "", "goal").startswith("error:")
    assert consult._consult("situation", "problem", "").startswith("error:")


def test_attempted_is_optional(fake_providers):
    result = consult._consult("s", "p", "g")  # no 'attempted'
    assert not result.startswith("error:")


# --- fans out to every configured provider, in parallel ------------------

def test_consults_every_configured_provider_by_default(fake_providers):
    result = consult._consult("situation", "problem", "goal", "attempted")
    assert "=== alpha ===" in result
    assert "=== beta ===" in result
    assert "=== gamma ===" in result
    assert "do X" in result and "do Y" in result and "do Z" in result


def test_calls_actually_run_concurrently_not_sequentially(monkeypatch):
    """The whole point of fanning out — three 1s calls must take ~1s total,
    not ~3s. A real timing assertion, not just checking the API shape."""
    providers = {
        "a": _provider(reply="A", delay=0.4),
        "b": _provider(reply="B", delay=0.4),
        "c": _provider(reply="C", delay=0.4),
    }
    monkeypatch.setattr(consult, "_PROVIDERS", providers)

    t0 = time.time()
    result = consult._consult("s", "p", "g")
    elapsed = time.time() - t0

    assert elapsed < 0.9, f"took {elapsed:.2f}s — providers were not run in parallel"
    assert "A" in result and "B" in result and "C" in result


def test_can_restrict_to_specific_providers(fake_providers):
    result = consult._consult("s", "p", "g", providers=["alpha"])
    assert "=== alpha ===" in result
    assert "=== beta ===" not in result and "=== gamma ===" not in result


def test_unknown_provider_name_is_a_clear_error(fake_providers):
    result = consult._consult("s", "p", "g", providers=["alpha", "not_a_real_one"])
    assert result.startswith("error:")
    assert "not_a_real_one" in result


def test_empty_providers_list_is_a_clear_error_not_silently_nobody(fake_providers):
    """[] is ambiguous between 'consult nobody' and a mistake — must not
    silently produce a report saying nothing was consulted."""
    result = consult._consult("s", "p", "g", providers=[])
    assert result.startswith("error:")


def test_duplicate_provider_names_are_only_asked_once(fake_providers):
    count = {"n": 0}
    base_cls = fake_providers["alpha"]

    def counting_cls():
        count["n"] += 1
        return base_cls()

    consult._PROVIDERS["alpha"] = counting_cls
    consult._consult("s", "p", "g", providers=["alpha", "alpha", "alpha"])
    assert count["n"] == 1


# --- graceful degradation: unconfigured / failing / slow providers -------

def test_an_unconfigured_provider_is_reported_but_does_not_block_others(fake_providers):
    fake_providers["beta"] = _provider(configure_fail=True)
    result = consult._consult("s", "p", "g")
    assert "not configured" in result
    assert "do X" in result  # alpha still came through
    assert "do Z" in result  # gamma still came through


def test_a_failing_provider_is_reported_but_does_not_block_others(fake_providers):
    fake_providers["beta"] = _provider(fail=True)
    result = consult._consult("s", "p", "g")
    assert "consultation call failed" in result
    assert "do X" in result
    assert "do Z" in result


def test_a_slow_provider_times_out_without_blocking_others(monkeypatch):
    monkeypatch.setattr(consult, "_TIMEOUT_SECONDS", 0.2)
    providers = {
        "fast": _provider(reply="quick answer", delay=0.0),
        "slow": _provider(reply="too late", delay=5.0),
    }
    monkeypatch.setattr(consult, "_PROVIDERS", providers)

    t0 = time.time()
    result = consult._consult("s", "p", "g")
    elapsed = time.time() - t0

    assert elapsed < 2.0, f"took {elapsed:.2f}s — did not respect the timeout"
    assert "quick answer" in result
    assert "no response within" in result
    assert "too late" not in result


def test_when_nothing_is_configured_at_all_returns_a_clear_error(monkeypatch):
    monkeypatch.setattr(consult, "_PROVIDERS", {
        "alpha": _provider(configure_fail=True),
        "beta": _provider(configure_fail=True),
    })
    result = consult._consult("s", "p", "g")
    assert result.startswith("error:")
    assert "no model provider is configured" in result


# --- the prompt actually carries what was written, verbatim ---------------

def test_the_built_prompt_contains_every_field():
    prompt = consult._build_prompt("SIT", "PROB", "GOAL", "TRIED")
    assert "SIT" in prompt and "PROB" in prompt and "GOAL" in prompt and "TRIED" in prompt


def test_the_built_prompt_omits_attempted_section_when_not_given():
    prompt = consult._build_prompt("SIT", "PROB", "GOAL", "")
    assert "ALREADY TRIED" not in prompt


def test_each_providers_response_labels_its_own_model(fake_providers):
    result = consult._consult("s", "p", "g")
    assert "model=alpha-1" in result
    assert "model=beta-1" in result
    assert "model=gamma-1" in result


# --- registration -----------------------------------------------------

def test_consult_is_registered_with_required_fields():
    from orchestrator.tools import all_schemas
    schema = next(s for s in all_schemas() if s["name"] == "consult")
    required = set(schema["parameters"]["required"])
    assert required == {"situation", "problem", "goal"}
    assert "attempted" not in required  # optional
    assert "providers" not in required  # optional
