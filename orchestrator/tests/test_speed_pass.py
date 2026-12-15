"""The speed pass: a stable 'core' tool disclosure, the memory rerank skipped
on quick turns, ANN dedup instead of a full load for a single saved fact,
warm-up, and the OpenAI reasoning-effort passthrough."""

from __future__ import annotations

import json

import pytest

from orchestrator import core, tool_selection
from orchestrator.tools.registry import all_schemas


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.delenv("AANYA_TOOL_DISCLOSURE", raising=False)
    tool_selection.reset_cache()
    yield
    tool_selection.reset_cache()


def _tokens(obj) -> int:
    return len(json.dumps(obj)) // 4


def test_core_mode_is_the_default_and_halves_the_tool_prompt(monkeypatch):
    assert core._disclosure_mode() == "core"
    monkeypatch.setattr(tool_selection, "stable_usage_top", lambda n: set())
    full = all_schemas()
    lst = core._build_tool_list(set(), set(), "hi")
    assert len(lst) == len(full)                                  # every tool still listed
    has_params = {t["name"] for t in full if t["parameters"].get("properties")}   # a no-arg tool is not a stub
    stubs = [t for t in lst if t["name"] in has_params and not t["parameters"].get("properties")]
    assert stubs and all("get_tool_schema" in t["description"] for t in stubs)
    assert all(len(t["description"]) < core._STUB_DESCRIPTION_CHARS + 150 for t in stubs)  # one line + the fetch hint
    assert _tokens(lst) < 0.6 * _tokens(full)
    by_name = {t["name"]: t for t in lst}
    for name in ("web_search", "remember", "read_file", "terminal", "get_tool_schema"):
        if name in by_name:
            assert by_name[name]["parameters"].get("properties"), name   # full schema


def test_core_list_is_stable_across_turns_and_rebuilds_on_unlock(monkeypatch):
    monkeypatch.setattr(tool_selection, "stable_usage_top", lambda n: set())
    t1, k1 = core._tools_for_turn(None, None, set(), set(), "a")
    t2, k2 = core._tools_for_turn(t1, k1, set(), set(), "totally different request")
    assert t2 is t1 and k2 == k1                                   # byte-identical prefix
    stub = next(t["name"] for t in t1 if not t["parameters"].get("properties"))
    t3, k3 = core._tools_for_turn(t1, k1, {stub}, set(), "a")
    assert k3 != k1 and next(t for t in t3 if t["name"] == stub)["parameters"].get("properties")


def test_full_and_lightweight_modes_still_work(monkeypatch):
    monkeypatch.setenv("AANYA_TOOL_DISCLOSURE", "full")
    assert core._disclosure_mode() == "full"
    assert len(core._build_tool_list(set(), set(), "x")) == len(all_schemas())
    monkeypatch.setenv("AANYA_TOOL_DISCLOSURE", "lightweight")
    assert core._disclosure_mode() == "lightweight"
    monkeypatch.setenv("AANYA_TOOL_DISCLOSURE", "nonsense")
    assert core._disclosure_mode() == "core"


def test_stub_description_is_the_first_sentence_capped():
    assert core._stub_description("Does X. Then a long second sentence about details.") == "Does X."
    long = "A" * 400
    assert len(core._stub_description(long)) <= core._STUB_DESCRIPTION_CHARS


def test_stable_usage_top_is_computed_once(monkeypatch):
    calls = []
    monkeypatch.setattr(tool_selection, "_usage_weights", lambda: calls.append(1) or {"a": 3.0, "b": 2.0, "c": 1.0})
    assert tool_selection.stable_usage_top(2) == {"a", "b"}
    assert tool_selection.stable_usage_top(2) == {"a", "b"}
    assert len(calls) == 1
    assert tool_selection.stable_usage_top(0) == set()


def test_quick_turn_skips_the_memory_rerank(monkeypatch):
    from orchestrator.memory import retrieval

    seen = {}
    monkeypatch.setattr(retrieval, "llm_filter", lambda q, hits: seen.setdefault("ran", True) or hits)
    monkeypatch.setattr(retrieval, "rerank_enabled", lambda: True)
    hit = {"id": 1, "type": "user", "content": "x", "confidence": 1.0, "score": 1.0}
    monkeypatch.setattr(retrieval, "retrieve", lambda *a, **k: [dict(hit)])
    monkeypatch.setattr(retrieval, "relevant_episodes", lambda *a, **k: [])
    monkeypatch.setattr(retrieval, "embed", lambda q: [0.01] * 1536)
    monkeypatch.setattr(retrieval.store, "resolve_entities", lambda q: [])
    monkeypatch.setattr(retrieval, "_assemble_context", lambda *a, **k: "ctx")
    monkeypatch.setattr(retrieval.store, "entity_summaries", lambda ids: [])
    assert retrieval.relevant_memories("q", rerank=False) == "ctx" and "ran" not in seen
    retrieval.relevant_memories("q", rerank=True)
    assert seen.get("ran") is True


def test_store_fact_without_a_snapshot_uses_the_vector_index(monkeypatch):
    from orchestrator.memory import consolidate, store

    emb = [0.01] * 1536
    monkeypatch.setattr(consolidate, "embed", lambda text: emb)
    asked = {}

    def fake_nearest(e, limit=60, **kw):
        asked["limit"] = limit
        return [{"id": 7, "type": "user", "content": "likes tea", "embedding": emb}]

    monkeypatch.setattr(store, "nearest_memories", fake_nearest)
    monkeypatch.setattr(store, "all_memories", lambda *a, **k: (_ for _ in ()).throw(AssertionError("full load")))
    # Identical content -> pure duplicate -> skipped, and only the ANN path was used.
    mem_id, _ = consolidate._store_fact(None, {"type": "user", "content": "likes tea", "confidence": 1.0})
    assert mem_id is None and asked["limit"] == 60


def test_warm_up_never_raises(monkeypatch):
    from orchestrator.memory import embeddings

    monkeypatch.setattr(embeddings, "embed", lambda t: (_ for _ in ()).throw(RuntimeError("no key")))
    core.warm_up()


def test_openai_reasoning_effort_passthrough(monkeypatch):
    from orchestrator.providers import openai_provider as op

    seen = {}

    class _Client:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    seen.update(kw)

                    class R:
                        model = "m"
                        choices = [type("C", (), {"message": type("M", (), {"content": "ok", "tool_calls": None})()})()]
                        usage = None

                        def model_dump(self):
                            return {}

                    return R()

    monkeypatch.setenv("OPENAI_API_KEY", "x")
    p = op.OpenAIProvider(model="gpt-5")
    p._client = _Client()
    monkeypatch.setattr(op, "usage_from_openai", lambda r: {})
    from orchestrator.providers.base import Message

    monkeypatch.delenv("OPENAI_REASONING_EFFORT", raising=False)
    p.complete([Message(role="user", content="hi")])
    assert "reasoning_effort" not in seen
    monkeypatch.setenv("OPENAI_REASONING_EFFORT", "low")
    p.complete([Message(role="user", content="hi")])
    assert seen["reasoning_effort"] == "low"


def _fake_openai_client(seen):
    class _Client:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    seen.clear()
                    seen.update(kw)

                    class R:
                        model = "m"
                        choices = [type("C", (), {"message": type("M", (), {"content": "ok", "tool_calls": None})()})()]
                        usage = None

                        def model_dump(self):
                            return {}

                    return R()

    return _Client()


def test_reasoning_effort_hint_reaches_openai_unless_env_overrides(monkeypatch):
    from orchestrator.providers import hints
    from orchestrator.providers import openai_provider as op
    from orchestrator.providers.base import Message

    seen = {}
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    monkeypatch.delenv("OPENAI_REASONING_EFFORT", raising=False)
    monkeypatch.setattr(op, "OpenAI", lambda api_key=None: _fake_openai_client(seen))
    msgs = [Message(role="user", content="hi")]

    gpt5 = op.OpenAIProvider(model="gpt-5-2025-08-07")
    gpt5.complete(msgs)
    assert "reasoning_effort" not in seen                   # no hint, no env: API default
    tok = hints.set_reasoning_effort("low")
    try:
        gpt5.complete(msgs)
        assert seen["reasoning_effort"] == "low"            # the run's hint
        op.OpenAIProvider(model="gpt-4o").complete(msgs)
        assert "reasoning_effort" not in seen               # a model that rejects the parameter
        monkeypatch.setenv("OPENAI_REASONING_EFFORT", "high")
        gpt5.complete(msgs)
        assert seen["reasoning_effort"] == "high"           # the environment wins
    finally:
        hints.reset_reasoning_effort(tok)
    assert hints.reasoning_effort.get() is None


def test_effort_hint_per_run_kind():
    from orchestrator.providers import hints

    assert hints.effort_for_run("quick", worker=False) == "low"
    assert hints.effort_for_run("standard", worker=False) == "low"
    assert hints.effort_for_run("deep", worker=False) is None
    assert hints.effort_for_run("standard", worker=True) is None


def test_core_sets_the_effort_hint_for_the_run_and_resets_it(monkeypatch):
    """A foreground standard turn runs the provider under the 'low' hint; a
    worker turn under none; and nothing leaks past the run."""
    from orchestrator.providers import hints
    from orchestrator import core as _core

    monkeypatch.setattr(_core, "_claims_unbacked_action", lambda t: False)      # counts the run's own calls only
    from orchestrator.providers.base import Response

    seen = []

    class _P:
        def complete(self, messages, tools=None, system=None):
            seen.append(hints.reasoning_effort.get())
            return Response(content="done", model="m", tool_calls=[], raw={}, usage=None)

    monkeypatch.setattr(core, "load_provider", lambda *a, **k: _P())
    monkeypatch.setenv("AANYA_NO_LEARN", "1")
    monkeypatch.setenv("AANYA_SUPERVISOR", "0")
    core.run("what is 2 plus 2")
    core.run("what is 2 plus 2", source="task:t9:worker brief")
    assert seen == ["low", None]
    assert hints.reasoning_effort.get() is None


def test_entity_matching_does_not_normalise_every_name_per_message(monkeypatch):
    from orchestrator.memory import store

    calls = []
    real = store._match_text
    monkeypatch.setattr(store, "_match_text", lambda t: (calls.append(1), real(t))[1])
    terms = [(real(f"Project {i}"), i, f"Project {i}", "thing", "", 1, False, f"Project {i}") for i in range(500)]
    monkeypatch.setattr(store, "_entity_terms", lambda: terms)
    hits = store.resolve_entities("what is the state of project 42's deploy")
    assert [h["name"] for h in hits] == ["Project 42"]
    assert len(calls) == 1                      # the message itself, not 500 names


def test_lookups_embedding_the_same_message_share_one_request(monkeypatch):
    import threading
    import time as _t

    from orchestrator.memory import embeddings

    n = []

    class Client:
        class embeddings:  # noqa: N801
            @staticmethod
            def create(model, input):  # noqa: A002
                n.append(input)
                _t.sleep(0.2)
                from types import SimpleNamespace as NS
                return NS(data=[NS(embedding=[0.1, 0.2])])

    monkeypatch.setattr(embeddings, "_get_client", lambda: Client)
    text = "a brand new message nobody embedded before 12345"
    out = []
    ts = [threading.Thread(target=lambda: out.append(embeddings.embed(text))) for _ in range(5)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert out == [[0.1, 0.2]] * 5 and len(n) == 1
    assert embeddings.embed(text) == [0.1, 0.2] and len(n) == 1     # and cached afterwards
