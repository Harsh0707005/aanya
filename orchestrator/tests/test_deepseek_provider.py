"""Hermetic tests for DeepSeekProvider (HTTP mocked via the OpenAI SDK client; no live network)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest

from orchestrator.providers.base import Message, ToolCall
from orchestrator.providers.deepseek_provider import DeepSeekProvider


def _make_response(
    *,
    content: str | None = "hello",
    model: str = "deepseek-chat",
    tool_calls: list | None = None,
) -> SimpleNamespace:
    message = SimpleNamespace(content=content, tool_calls=tool_calls or [])
    choice = SimpleNamespace(message=message)
    result = SimpleNamespace(choices=[choice], model=model)
    result.model_dump = lambda: {"choices": [{"message": {"content": content}}], "model": model}
    return result


def _make_tool_call(call_id: str, name: str, arguments: dict) -> SimpleNamespace:
    function = SimpleNamespace(name=name, arguments=json.dumps(arguments))
    tc = SimpleNamespace(id=call_id, type="function", function=function)
    tc.model_dump = lambda: {
        "id": call_id, "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }
    return tc


def _request_error(status_code: int, exc_cls, message: str):
    req = httpx.Request("POST", "https://api.deepseek.com/v1/chat/completions")
    resp = httpx.Response(status_code, request=req)
    return exc_cls(message, response=resp, body=None)


@patch.dict("os.environ", {}, clear=True)
def test_missing_api_key_raises():
    with pytest.raises(RuntimeError, match="DEEPSEEK_API_KEY"):
        DeepSeekProvider()


@patch("orchestrator.providers.deepseek_provider.OpenAI")
@patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-key"}, clear=True)
def test_default_base_url_and_model(mock_openai_cls):
    DeepSeekProvider()
    mock_openai_cls.assert_called_once_with(api_key="test-key", base_url="https://api.deepseek.com")


@patch("orchestrator.providers.deepseek_provider.OpenAI")
@patch.dict(
    "os.environ",
    {
        "DEEPSEEK_API_KEY": "test-key",
        "DEEPSEEK_BASE_URL": "https://proxy.example.com",
        "DEEPSEEK_MODEL": "deepseek-reasoner",
    },
    clear=True,
)
def test_custom_base_url_and_model_from_env(mock_openai_cls):
    provider = DeepSeekProvider()
    mock_openai_cls.assert_called_once_with(api_key="test-key", base_url="https://proxy.example.com")
    assert provider._model == "deepseek-reasoner"


@patch("orchestrator.providers.deepseek_provider.OpenAI")
@patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-key"}, clear=True)
def test_arbitrary_model_string_is_passed_through(mock_openai_cls):
    with patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-key", "DEEPSEEK_MODEL": "deepseek-coder-v2"}):
        provider = DeepSeekProvider()
    assert provider._model == "deepseek-coder-v2"


@patch("orchestrator.providers.deepseek_provider.OpenAI")
@patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-key"}, clear=True)
def test_complete_non_streaming_success(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.return_value = _make_response(content="42", model="deepseek-chat")

    provider = DeepSeekProvider()
    response = provider.complete(
        [Message(role="user", content="what is 6*7")],
        system="be terse",
    )

    assert response.content == "42"
    assert response.model == "deepseek-chat"
    assert response.tool_calls == []

    _, kwargs = mock_client.chat.completions.create.call_args
    assert kwargs["model"] == "deepseek-chat"
    assert kwargs["messages"][0] == {"role": "system", "content": "be terse"}
    assert kwargs["messages"][1] == {"role": "user", "content": "what is 6*7"}
    assert "tools" not in kwargs


@patch("orchestrator.providers.deepseek_provider.OpenAI")
@patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-key"}, clear=True)
def test_complete_with_tool_calls(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    tool_call = _make_tool_call("call_1", "read_file", {"path": "/tmp/x.txt"})
    mock_client.chat.completions.create.return_value = _make_response(content=None, tool_calls=[tool_call])

    provider = DeepSeekProvider()
    tools = [{"name": "read_file", "description": "reads a file", "parameters": {"type": "object"}}]
    response = provider.complete([Message(role="user", content="read x.txt")], tools=tools)

    assert response.content == ""
    assert len(response.tool_calls) == 1
    tc = response.tool_calls[0]
    assert (tc.id, tc.name, tc.arguments) == ("call_1", "read_file", {"path": "/tmp/x.txt"})
    # Same provider-agnostic round-trip preservation Gemini's adapter relies
    # on (see test_gemini_provider.py's thought_signature tests) — kept
    # symmetric across every OpenAI-shaped adapter, not just Gemini's.
    assert tc.raw == tool_call.model_dump()

    _, kwargs = mock_client.chat.completions.create.call_args
    assert kwargs["tool_choice"] == "auto"
    assert kwargs["tools"][0]["function"]["name"] == "read_file"


@patch("orchestrator.providers.deepseek_provider.OpenAI")
@patch.dict(
    "os.environ",
    {
        "DEEPSEEK_API_KEY": "test-key",
        "DEEPSEEK_TEMPERATURE": "0.2",
        "DEEPSEEK_TOP_P": "0.9",
        "DEEPSEEK_MAX_TOKENS": "512",
        "DEEPSEEK_STOP": "###, END",
        "DEEPSEEK_SEED": "7",
    },
    clear=True,
)
def test_sampling_params_passthrough_from_env(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.return_value = _make_response()

    provider = DeepSeekProvider()
    provider.complete([Message(role="user", content="hi")])

    _, kwargs = mock_client.chat.completions.create.call_args
    assert kwargs["temperature"] == 0.2
    assert kwargs["top_p"] == 0.9
    assert kwargs["max_tokens"] == 512
    assert kwargs["stop"] == ["###", "END"]
    assert kwargs["seed"] == 7


@patch("orchestrator.providers.deepseek_provider.OpenAI")
@patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-key"}, clear=True)
def test_sampling_params_omitted_when_unset(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.return_value = _make_response()

    provider = DeepSeekProvider()
    provider.complete([Message(role="user", content="hi")])

    _, kwargs = mock_client.chat.completions.create.call_args
    for key in ("temperature", "top_p", "max_tokens", "stop", "seed"):
        assert key not in kwargs


@patch("orchestrator.providers.deepseek_provider.OpenAI")
@patch.dict("os.environ", {"DEEPSEEK_API_KEY": "bad-key"}, clear=True)
def test_401_authentication_error_propagates(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.side_effect = _request_error(
        401, openai.AuthenticationError, "Invalid API key"
    )

    provider = DeepSeekProvider()
    with pytest.raises(openai.AuthenticationError):
        provider.complete([Message(role="user", content="hi")])


@patch("orchestrator.providers.deepseek_provider.OpenAI")
@patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-key"}, clear=True)
def test_403_permission_denied_error_propagates(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.side_effect = _request_error(
        403, openai.PermissionDeniedError, "forbidden"
    )

    provider = DeepSeekProvider()
    with pytest.raises(openai.PermissionDeniedError):
        provider.complete([Message(role="user", content="hi")])


@patch("orchestrator.providers.deepseek_provider.OpenAI")
@patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-key"}, clear=True)
def test_429_rate_limit_error_propagates(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.side_effect = _request_error(
        429, openai.RateLimitError, "rate limited"
    )

    provider = DeepSeekProvider()
    with pytest.raises(openai.RateLimitError):
        provider.complete([Message(role="user", content="hi")])


@patch("orchestrator.providers.deepseek_provider.OpenAI")
@patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-key"}, clear=True)
def test_5xx_internal_server_error_propagates(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.side_effect = _request_error(
        500, openai.InternalServerError, "server error"
    )

    provider = DeepSeekProvider()
    with pytest.raises(openai.InternalServerError):
        provider.complete([Message(role="user", content="hi")])


def _stream_chunk(*, content: str | None = None, tool_call_deltas=None, model="deepseek-chat"):
    delta = SimpleNamespace(content=content, tool_calls=tool_call_deltas)
    choice = SimpleNamespace(delta=delta, finish_reason=None)
    return SimpleNamespace(choices=[choice], model=model)


def _tool_call_delta(index: int, *, call_id: str | None = None, name: str = "", arguments: str = ""):
    function = SimpleNamespace(name=name, arguments=arguments) if (name or arguments) else None
    return SimpleNamespace(index=index, id=call_id, function=function)


@patch("orchestrator.providers.deepseek_provider.OpenAI")
@patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-key"}, clear=True)
def test_complete_stream_yields_incremental_deltas_then_final_response(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.return_value = iter(
        [
            _stream_chunk(content="The "),
            _stream_chunk(content="answer "),
            _stream_chunk(content="is 42."),
        ]
    )

    provider = DeepSeekProvider()
    events = list(provider.complete_stream([Message(role="user", content="what is 6*7")]))

    deltas = [e for e in events if isinstance(e, str)]
    final = [e for e in events if not isinstance(e, str)][0]

    assert deltas == ["The ", "answer ", "is 42."]
    assert final.content == "The answer is 42."
    assert final.model == "deepseek-chat"
    assert final.tool_calls == []

    _, kwargs = mock_client.chat.completions.create.call_args
    assert kwargs["stream"] is True


@patch("orchestrator.providers.deepseek_provider.OpenAI")
@patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-key"}, clear=True)
def test_complete_stream_assembles_tool_call_deltas(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.return_value = iter(
        [
            _stream_chunk(
                tool_call_deltas=[_tool_call_delta(0, call_id="call_1", name="read_file", arguments="")]
            ),
            _stream_chunk(tool_call_deltas=[_tool_call_delta(0, name="", arguments='{"path": ')]),
            _stream_chunk(tool_call_deltas=[_tool_call_delta(0, name="", arguments='"x.txt"}')]),
        ]
    )

    provider = DeepSeekProvider()
    events = list(
        provider.complete_stream(
            [Message(role="user", content="read x.txt")],
            tools=[{"name": "read_file", "description": "d", "parameters": {"type": "object"}}],
        )
    )

    final = events[-1]
    assert final.tool_calls == [ToolCall(id="call_1", name="read_file", arguments={"path": "x.txt"})]


def test_thinking_can_be_switched_off_from_the_environment(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    with patch("orchestrator.providers.deepseek_provider.OpenAI"):
        from orchestrator.providers.deepseek_provider import DeepSeekProvider

        p = DeepSeekProvider()
        monkeypatch.delenv("DEEPSEEK_THINKING", raising=False)
        assert "extra_body" not in p._sampling_kwargs()
        monkeypatch.setenv("DEEPSEEK_THINKING", "on")
        assert "extra_body" not in p._sampling_kwargs()
        monkeypatch.setenv("DEEPSEEK_THINKING", "off")
        assert p._sampling_kwargs()["extra_body"] == {"thinking": {"type": "disabled"}}
