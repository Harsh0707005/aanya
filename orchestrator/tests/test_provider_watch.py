"""The model accounts are checked before a person finds out; a retired model name heals itself."""
import types

import pytest

from orchestrator import config, metering, provider_watch as w
from orchestrator.providers import openai_provider as op


class _Err(Exception):
    def __init__(self, code, text):
        super().__init__(text); self.status_code = code


@pytest.fixture(autouse=True)
def _clean():
    op._retired.clear(); op._no_effort.clear(); config._unhealthy.clear()
    yield
    op._retired.clear(); op._no_effort.clear(); config._unhealthy.clear()


def test_retired_model_is_replaced_and_remembered():
    tried = []

    def call(m, kw):
        tried.append(m)
        if m == "gpt-5-2025-08-07":
            raise _Err(404, "The model `gpt-5-2025-08-07` has been deprecated")
        return m
    assert op._call_adapting(call, "gpt-5-2025-08-07", {}) == "gpt-5.4-mini"
    assert op._call_adapting(call, "gpt-5-2025-08-07", {}) == "gpt-5.4-mini"
    assert tried == ["gpt-5-2025-08-07", "gpt-5.4-mini", "gpt-5.4-mini"]


def test_refused_effort_option_is_dropped_once():
    seen = []

    def call(m, kw):
        seen.append("reasoning_effort" in kw)
        if "reasoning_effort" in kw:
            raise _Err(400, "Function tools with reasoning_effort are not supported")
        return "ok"
    kw = {"tools": [1], "reasoning_effort": "low"}
    assert op._call_adapting(call, "gpt-5.4", kw) == "ok" == op._call_adapting(call, "gpt-5.4", kw)
    assert seen == [True, False, False]


def test_other_errors_pass_through():
    def call(m, kw):
        raise _Err(429, "slow down")
    with pytest.raises(_Err):
        op._call_adapting(call, "gpt-5.4", {})


def test_refusing_provider_is_skipped_and_comes_back(monkeypatch):
    monkeypatch.setattr(config, "_has_api_key", lambda k: True)
    state = {"ok": False}
    monkeypatch.setattr(w, "probe", lambda k: {"ok": state["ok"] if k == "claude" else True, "why": "out of credit"})
    w.check(); assert not config._is_healthy("claude") and config._is_healthy("deepseek")
    state["ok"] = True; w.check(); assert config._is_healthy("claude")


def test_what_the_operator_hears():
    good = {"deepseek": {"ok": True, "balance": 40.0}, "openai": {"ok": True, "why": ""}}
    assert w.problems(good, "deepseek") == {}
    assert "$2.00" in w.problems({**good, "deepseek": {"ok": True, "balance": 2.0}}, "deepseek")["main"]
    dead = {"deepseek": {"ok": True, "balance": 40.0}, "openai": {"ok": False, "why": "its key is rejected"}}
    assert "No backup" in w.problems(dead, "deepseek")["backup"]


def test_helper_spend_names_its_source():
    mod = types.ModuleType("orchestrator.memory.fake")
    exec("def go(f):\n    return (lambda: f())()", mod.__dict__)
    assert metering._who_asked() in ("helper",) or metering._who_asked().startswith("helper: ")
    tok = metering.purpose.set("chat")
    try:
        assert metering._who_asked() == "chat"
    finally:
        metering.purpose.reset(tok)
