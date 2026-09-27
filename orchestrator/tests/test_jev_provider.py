"""Hermetic tests for the Jev client (HTTP mocked via an injected Transport;
no live network). Mirrors the style of test_deepseek_provider.py."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from orchestrator.providers.jev import (
    ChoiceQuestion,
    JevClient,
    NoulQuestion,
    ScoreQuestion,
    approx_tokens,
)

# The exact raw response the manager live-validated against the real API
# (3 questions, one of each type) — used as a recorded fixture so the parser
# is checked against a real, not hand-constructed, response shape.
LIVE_FIXTURE_RESPONSE = {
    "model": "jev-1.13.0",
    "answers": {
        "sky_blue": {"type": "noul", "noul": 0.99},
        "tone": {
            "type": "choice",
            "choice": "neutral",
            "confidence": 0.48,
            "probabilities": {"negative": 0.0, "positive": 0.35, "neutral": 0.65},
        },
        "greenness": {
            "type": "score",
            "score": 1.04,
            "confidence": 0.91,
            "legend": {"0": "Not green at all", "1": "Somewhat green", "2": "Very green"},
            "probabilities": {"0": 0.01, "1": 0.94, "2": 0.05},
        },
    },
    "usage": {"input_tokens": 390, "output_tokens": 71},
}


def _run(coro):
    return asyncio.run(coro)


class _FakeResponse:
    def __init__(self, status_code: int, json_body=None, text: str = ""):
        self.status_code = status_code
        self._json_body = json_body
        self.text = text if text else (json.dumps(json_body) if json_body is not None else "")

    def json(self):
        if self._json_body is None:
            raise ValueError("no json body")
        return self._json_body


class _FakeTransport:
    """Captures the exact call it received and returns a scripted response
    (or raises a scripted exception)."""

    def __init__(self, response=None, exception=None):
        self._response = response
        self._exception = exception
        self.calls: list[dict] = []

    async def post(self, url, *, headers, json, timeout):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        if self._exception is not None:
            raise self._exception
        return self._response


def _three_questions():
    return {
        "sky_blue": NoulQuestion(instructions="is the sky blue?"),
        "tone": ChoiceQuestion(
            instructions="what tone is this message?",
            criteria={"negative": None, "positive": None, "neutral": None},
        ),
        "greenness": ScoreQuestion(
            instructions="how green is this?",
            criteria=["Not green at all", "Somewhat green", "Very green"],
        ),
    }


def test_live_fixture_response_shape_parses_correctly():
    transport = _FakeTransport(response=_FakeResponse(200, LIVE_FIXTURE_RESPONSE))
    client = JevClient(api_key="test-key", transport=transport)

    result = _run(client.ask("the sky is blue and grass is green", _three_questions()))

    assert result.ok is True
    assert result.model == "jev-1.13.0"
    assert result.input_tokens == 390
    assert result.output_tokens == 71
    assert result.latency_seconds >= 0.0

    noul = result.get("sky_blue")
    assert noul.type == "noul"
    assert noul.noul == 0.99
    assert 0.9 < noul.effective_confidence <= 1.0  # far from the 0.5 midpoint

    choice = result.get("tone")
    assert choice.type == "choice"
    assert choice.choice == "neutral"
    assert choice.confidence == 0.48
    assert choice.probabilities == {"negative": 0.0, "positive": 0.35, "neutral": 0.65}
    assert choice.effective_confidence == 0.48

    score = result.get("greenness")
    assert score.type == "score"
    assert score.score == 1.04
    assert score.confidence == 0.91
    assert score.legend == {"0": "Not green at all", "1": "Somewhat green", "2": "Very green"}


def test_request_body_matches_documented_wire_shape():
    transport = _FakeTransport(response=_FakeResponse(200, LIVE_FIXTURE_RESPONSE))
    client = JevClient(api_key="test-key", transport=transport, model="jev-latest")

    _run(client.ask("some state", _three_questions()))

    assert len(transport.calls) == 1
    call = transport.calls[0]
    assert call["url"] == "https://api.typesafe.ai/v1/systemone"
    assert call["headers"]["Authorization"] == "Bearer test-key"
    assert call["headers"]["Content-Type"] == "application/json"
    body = call["json"]
    assert body["state"] == "some state"
    assert body["model"] == "jev-latest"
    assert body["questions"]["sky_blue"] == {"type": "noul", "instructions": "is the sky blue?"}
    assert body["questions"]["tone"] == {
        "type": "choice",
        "instructions": "what tone is this message?",
        "criteria": {"negative": None, "positive": None, "neutral": None},
    }
    assert body["questions"]["greenness"] == {
        "type": "score",
        "instructions": "how green is this?",
        "criteria": ["Not green at all", "Somewhat green", "Very green"],
    }


def test_missing_api_key_returns_unavailable_not_raised(monkeypatch):
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    client = JevClient(transport=_FakeTransport())

    assert client.available is False
    result = _run(client.ask("x", {"q": NoulQuestion(instructions="?")}))

    assert result.ok is False
    assert "key" in result.reason.lower()
    assert result.answers == {}


def test_timeout_returns_unavailable():
    transport = _FakeTransport(exception=httpx.TimeoutException("boom"))
    client = JevClient(api_key="test-key", transport=transport)

    result = _run(client.ask("x", {"q": NoulQuestion(instructions="?")}))

    assert result.ok is False
    assert "timed out" in result.reason
    assert result.latency_seconds >= 0.0


def test_connection_error_returns_unavailable():
    transport = _FakeTransport(exception=httpx.ConnectError("no route to host"))
    client = JevClient(api_key="test-key", transport=transport)

    result = _run(client.ask("x", {"q": NoulQuestion(instructions="?")}))

    assert result.ok is False
    assert "connection error" in result.reason


@pytest.mark.parametrize("status", [429, 529, 401, 500])
def test_http_error_statuses_return_unavailable(status):
    transport = _FakeTransport(response=_FakeResponse(status, text="oops"))
    client = JevClient(api_key="test-key", transport=transport)

    result = _run(client.ask("x", {"q": NoulQuestion(instructions="?")}))

    assert result.ok is False
    assert str(status) in result.reason


def test_malformed_json_body_returns_unavailable():
    transport = _FakeTransport(response=_FakeResponse(200, json_body=None, text="not json{"))
    client = JevClient(api_key="test-key", transport=transport)

    result = _run(client.ask("x", {"q": NoulQuestion(instructions="?")}))

    assert result.ok is False
    assert "malformed" in result.reason.lower() or "json" in result.reason.lower()


def test_missing_answer_for_one_of_several_questions():
    partial = {
        "model": "jev-1.13.0",
        "answers": {"sky_blue": {"type": "noul", "noul": 0.99}},
        "usage": {"input_tokens": 10, "output_tokens": 2},
    }
    transport = _FakeTransport(response=_FakeResponse(200, partial))
    client = JevClient(api_key="test-key", transport=transport)

    result = _run(client.ask("x", _three_questions()))

    assert result.ok is False
    assert "tone" in result.reason or "greenness" in result.reason


def test_wrong_answer_type_returns_unavailable():
    wrong_type = {
        "model": "jev-1.13.0",
        "answers": {"q": {"type": "choice", "choice": "x"}},  # asked a noul question
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    transport = _FakeTransport(response=_FakeResponse(200, wrong_type))
    client = JevClient(api_key="test-key", transport=transport)

    result = _run(client.ask("x", {"q": NoulQuestion(instructions="?")}))

    assert result.ok is False
    assert "q" in result.reason


def test_answer_missing_required_field_returns_unavailable():
    missing_field = {
        "model": "jev-1.13.0",
        "answers": {"q": {"type": "noul"}},  # no "noul" value
        "usage": {},
    }
    transport = _FakeTransport(response=_FakeResponse(200, missing_field))
    client = JevClient(api_key="test-key", transport=transport)

    result = _run(client.ask("x", {"q": NoulQuestion(instructions="?")}))

    assert result.ok is False


def test_ask_one_convenience_wraps_a_single_question():
    single = {
        "model": "jev-1.13.0",
        "answers": {"answer": {"type": "noul", "noul": 0.5}},
        "usage": {"input_tokens": 5, "output_tokens": 1},
    }
    transport = _FakeTransport(response=_FakeResponse(200, single))
    client = JevClient(api_key="test-key", transport=transport)

    result = _run(client.ask_one("x", NoulQuestion(instructions="?")))

    assert result.ok is True
    assert result.get("answer").noul == 0.5
    # A 0.5 noul is maximally uncertain — confidence should reflect that.
    assert result.get("answer").effective_confidence == 0.0


def test_no_questions_returns_unavailable_without_a_network_call():
    transport = _FakeTransport(response=_FakeResponse(200, LIVE_FIXTURE_RESPONSE))
    client = JevClient(api_key="test-key", transport=transport)

    result = _run(client.ask("x", {}))

    assert result.ok is False
    assert transport.calls == []


def test_available_property_reflects_key_presence(monkeypatch):
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    assert JevClient().available is False
    assert JevClient(api_key="k").available is True


def test_env_key_fallback_order(monkeypatch):
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.setenv("TYPESAFE_API_KEY", "fallback-key")
    client = JevClient(transport=_FakeTransport(response=_FakeResponse(200, LIVE_FIXTURE_RESPONSE)))
    assert client.available is True

    monkeypatch.setenv("JEV_API_KEY", "primary-key")
    transport = _FakeTransport(response=_FakeResponse(200, LIVE_FIXTURE_RESPONSE))
    client2 = JevClient(transport=transport)
    _run(client2.ask("x", {"sky_blue": NoulQuestion(instructions="?")}))
    assert transport.calls[0]["headers"]["Authorization"] == "Bearer primary-key"


def test_approx_tokens_is_a_rough_chars_over_four_estimate():
    assert approx_tokens("abcd" * 100) == 100
    assert approx_tokens({"a": "b"}) > 0
