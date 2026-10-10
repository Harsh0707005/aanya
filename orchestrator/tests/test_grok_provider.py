"""Hermetic tests for GrokProvider and the Models connector's Grok probe.

HTTP is mocked (OpenAI SDK client, or urllib for the connector). No live network.
"""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest

from orchestrator.config import _VISION_CAPABLE, resolve_provider_name
from orchestrator.providers.base import Message, ToolCall
from orchestrator.providers.grok_provider import GrokProvider


def _make_response(
    *,
    content: str | None = "hello",
    model: str = "grok-4.7",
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
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }
    return tc


def _request_error(status_code: int, exc_cls, message: str):
    req = httpx.Request("POST", "https://api.x.ai/v1/chat/completions")
    resp = httpx.Response(status_code, request=req)
    return exc_cls(message, response=resp, body=None)


def _stream_chunk(*, content: str | None = None, tool_call_deltas=None, model="grok-4.7"):
    delta = SimpleNamespace(content=content, tool_calls=tool_call_deltas)
    choice = SimpleNamespace(delta=delta, finish_reason=None)
    return SimpleNamespace(choices=[choice], model=model)


def _tool_call_delta(index: int, *, call_id: str | None = None, name: str = "", arguments: str = ""):
    function = SimpleNamespace(name=name, arguments=arguments) if (name or arguments) else None
    return SimpleNamespace(index=index, id=call_id, function=function)


@pytest.mark.parametrize(
    "token, expected",
    [("grok", "grok"), ("xai", "grok"), ("X", "grok"), ("nope", None)],
)
def test_resolve_grok_aliases(token, expected):
    assert resolve_provider_name(token) == expected


def test_grok_is_vision_capable():
    assert "grok" in _VISION_CAPABLE


@patch.dict("os.environ", {}, clear=True)
def test_missing_api_key_raises():
    with pytest.raises(RuntimeError, match="GROK_API_KEY"):
        GrokProvider()


@patch("orchestrator.providers.grok_provider.OpenAI")
@patch.dict("os.environ", {"GROK_API_KEY": "test-key"}, clear=True)
def test_default_base_url_and_model(mock_openai_cls):
    provider = GrokProvider()
    mock_openai_cls.assert_called_once_with(api_key="test-key", base_url="https://api.x.ai/v1")
    assert provider._model == "grok-4.7"


@patch("orchestrator.providers.grok_provider.OpenAI")
@patch.dict(
    "os.environ",
    {
        "GROK_API_KEY": "test-key",
        "GROK_BASE_URL": "https://proxy.example.com/v1",
        "GROK_MODEL": "grok-4.5",
    },
    clear=True,
)
def test_custom_base_url_and_model_from_env(mock_openai_cls):
    provider = GrokProvider()
    mock_openai_cls.assert_called_once_with(api_key="test-key", base_url="https://proxy.example.com/v1")
    assert provider._model == "grok-4.5"


@patch("orchestrator.providers.grok_provider.OpenAI")
@patch.dict("os.environ", {"GROK_API_KEY": "test-key", "GROK_MODEL": "grok-4.3"}, clear=True)
def test_arbitrary_model_string_is_passed_through(mock_openai_cls):
    provider = GrokProvider()
    assert provider._model == "grok-4.3"


@patch("orchestrator.providers.grok_provider.OpenAI")
@patch.dict("os.environ", {"GROK_API_KEY": "test-key"}, clear=True)
def test_complete_non_streaming_success(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.return_value = _make_response(content="42", model="grok-4.7")

    provider = GrokProvider()
    response = provider.complete(
        [Message(role="user", content="what is 6*7")],
        system="be terse",
    )

    assert response.content == "42"
    assert response.model == "grok-4.7"
    assert response.tool_calls == []

    _, kwargs = mock_client.chat.completions.create.call_args
    assert kwargs["model"] == "grok-4.7"
    assert kwargs["messages"][0] == {"role": "system", "content": "be terse"}
    assert kwargs["messages"][1] == {"role": "user", "content": "what is 6*7"}
    assert "tools" not in kwargs


@patch("orchestrator.providers.grok_provider.OpenAI")
@patch.dict("os.environ", {"GROK_API_KEY": "test-key"}, clear=True)
def test_complete_with_tool_calls(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    tool_call = _make_tool_call("call_1", "read_file", {"path": "/tmp/x.txt"})
    mock_client.chat.completions.create.return_value = _make_response(content=None, tool_calls=[tool_call])

    provider = GrokProvider()
    tools = [{"name": "read_file", "description": "reads a file", "parameters": {"type": "object"}}]
    response = provider.complete([Message(role="user", content="read x.txt")], tools=tools)

    assert response.content == ""
    assert len(response.tool_calls) == 1
    tc = response.tool_calls[0]
    assert (tc.id, tc.name, tc.arguments) == ("call_1", "read_file", {"path": "/tmp/x.txt"})
    assert tc.raw == tool_call.model_dump()

    _, kwargs = mock_client.chat.completions.create.call_args
    assert kwargs["tool_choice"] == "auto"
    assert kwargs["tools"][0]["function"]["name"] == "read_file"


@patch("orchestrator.providers.grok_provider.OpenAI")
@patch.dict("os.environ", {"GROK_API_KEY": "test-key"}, clear=True)
def test_complete_sends_image_as_data_uri(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.return_value = _make_response(content="red")

    provider = GrokProvider()
    provider.complete([Message(role="user", content="what color?", images=["AAAA"])])

    _, kwargs = mock_client.chat.completions.create.call_args
    content = kwargs["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "what color?"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"] == "data:image/png;base64,AAAA"


@patch("orchestrator.providers.grok_provider.OpenAI")
@patch.dict(
    "os.environ",
    {
        "GROK_API_KEY": "test-key",
        "GROK_TEMPERATURE": "0.2",
        "GROK_TOP_P": "0.9",
        "GROK_MAX_TOKENS": "512",
        "GROK_STOP": "###, END",
        "GROK_SEED": "7",
        "GROK_REASONING_EFFORT": "low",
    },
    clear=True,
)
def test_sampling_params_passthrough_from_env(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.return_value = _make_response()

    provider = GrokProvider()
    provider.complete([Message(role="user", content="hi")])

    _, kwargs = mock_client.chat.completions.create.call_args
    assert kwargs["temperature"] == 0.2
    assert kwargs["top_p"] == 0.9
    assert kwargs["max_completion_tokens"] == 512
    assert "max_tokens" not in kwargs
    assert kwargs["stop"] == ["###", "END"]
    assert kwargs["seed"] == 7
    assert kwargs["reasoning_effort"] == "low"


@patch("orchestrator.providers.grok_provider.OpenAI")
@patch.dict("os.environ", {"GROK_API_KEY": "test-key"}, clear=True)
def test_sampling_params_omitted_when_unset(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.return_value = _make_response()

    provider = GrokProvider()
    provider.complete([Message(role="user", content="hi")])

    _, kwargs = mock_client.chat.completions.create.call_args
    for key in ("temperature", "top_p", "max_tokens", "max_completion_tokens", "stop", "seed", "reasoning_effort"):
        assert key not in kwargs


@pytest.mark.parametrize(
    "status, exc_cls",
    [
        (401, openai.AuthenticationError),
        (403, openai.PermissionDeniedError),
        (429, openai.RateLimitError),
        (500, openai.InternalServerError),
    ],
)
@patch("orchestrator.providers.grok_provider.OpenAI")
@patch.dict("os.environ", {"GROK_API_KEY": "test-key"}, clear=True)
def test_sdk_errors_propagate(mock_openai_cls, status, exc_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.side_effect = _request_error(status, exc_cls, "upstream")

    provider = GrokProvider()
    with pytest.raises(exc_cls):
        provider.complete([Message(role="user", content="hi")])


@patch("orchestrator.providers.grok_provider.OpenAI")
@patch.dict("os.environ", {"GROK_API_KEY": "test-key"}, clear=True)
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

    provider = GrokProvider()
    events = list(provider.complete_stream([Message(role="user", content="what is 6*7")]))

    deltas = [e for e in events if isinstance(e, str)]
    final = [e for e in events if not isinstance(e, str)][0]

    assert deltas == ["The ", "answer ", "is 42."]
    assert final.content == "The answer is 42."
    assert final.model == "grok-4.7"
    assert final.tool_calls == []

    _, kwargs = mock_client.chat.completions.create.call_args
    assert kwargs["stream"] is True


@patch("orchestrator.providers.grok_provider.OpenAI")
@patch.dict("os.environ", {"GROK_API_KEY": "test-key"}, clear=True)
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

    provider = GrokProvider()
    events = list(
        provider.complete_stream(
            [Message(role="user", content="read x.txt")],
            tools=[{"name": "read_file", "description": "d", "parameters": {"type": "object"}}],
        )
    )

    final = events[-1]
    assert final.tool_calls == [ToolCall(id="call_1", name="read_file", arguments={"path": "x.txt"})]
