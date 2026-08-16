"""Hermetic tests for GeminiProvider (HTTP mocked via the OpenAI SDK client; no live network)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import openai
import pytest

from orchestrator.providers.base import Message, ToolCall
from orchestrator.providers.gemini_provider import GeminiProvider


def _make_response(
    *,
    content: str | None = "hello",
    model: str = "gemini-3.6-flash",
    tool_calls: list | None = None,
) -> SimpleNamespace:
    message = SimpleNamespace(content=content, tool_calls=tool_calls or [])
    choice = SimpleNamespace(message=message)
    result = SimpleNamespace(choices=[choice], model=model)
    result.model_dump = lambda: {"choices": [{"message": {"content": content}}], "model": model}
    return result


def _make_tool_call(call_id: str, name: str, arguments: dict, extra_content: dict | None = None) -> SimpleNamespace:
    function = SimpleNamespace(name=name, arguments=json.dumps(arguments))
    tc = SimpleNamespace(id=call_id, type="function", function=function)
    dumped = {
        "id": call_id, "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }
    if extra_content is not None:
        dumped["extra_content"] = extra_content
    tc.model_dump = lambda: dumped
    return tc


def _request_error(status_code: int, exc_cls, message: str):
    req = httpx.Request(
        "POST",
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    )
    resp = httpx.Response(status_code, request=req)
    return exc_cls(message, response=resp, body=None)


@patch.dict("os.environ", {}, clear=True)
def test_missing_api_key_raises():
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        GeminiProvider()


@patch("orchestrator.providers.gemini_provider.OpenAI")
@patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=True)
def test_default_base_url_and_model(mock_openai_cls):
    provider = GeminiProvider()
    mock_openai_cls.assert_called_once_with(
        api_key="test-key",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
    )
    assert provider._model == "gemini-3.6-flash"


@patch("orchestrator.providers.gemini_provider.OpenAI")
@patch.dict(
    "os.environ",
    {
        "GEMINI_API_KEY": "test-key",
        "GEMINI_BASE_URL": "https://proxy.example.com/v1beta/openai/",
        "GEMINI_MODEL": "gemini-2.5-flash",
    },
    clear=True,
)
def test_custom_base_url_and_model_from_env(mock_openai_cls):
    provider = GeminiProvider()
    mock_openai_cls.assert_called_once_with(
        api_key="test-key",
        base_url="https://proxy.example.com/v1beta/openai/",
    )
    assert provider._model == "gemini-2.5-flash"


@patch("orchestrator.providers.gemini_provider.OpenAI")
@patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=True)
def test_arbitrary_model_string_is_passed_through(mock_openai_cls):
    with patch.dict("os.environ", {"GEMINI_API_KEY": "test-key", "GEMINI_MODEL": "gemini-3.5-flash"}):
        provider = GeminiProvider()
    assert provider._model == "gemini-3.5-flash"


@patch("orchestrator.providers.gemini_provider.OpenAI")
@patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=True)
def test_complete_non_streaming_success(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.return_value = _make_response(
        content="42", model="gemini-3.6-flash"
    )

    provider = GeminiProvider()
    response = provider.complete(
        [Message(role="user", content="what is 6*7")],
        system="be terse",
    )

    assert response.content == "42"
    assert response.model == "gemini-3.6-flash"
    assert response.tool_calls == []

    _, kwargs = mock_client.chat.completions.create.call_args
    assert kwargs["model"] == "gemini-3.6-flash"
    assert kwargs["messages"][0] == {"role": "system", "content": "be terse"}
    assert kwargs["messages"][1] == {"role": "user", "content": "what is 6*7"}
    assert "tools" not in kwargs


@patch("orchestrator.providers.gemini_provider.OpenAI")
@patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=True)
def test_complete_with_tool_calls(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    tool_call = _make_tool_call("call_1", "read_file", {"path": "/tmp/x.txt"})
    mock_client.chat.completions.create.return_value = _make_response(
        content=None, tool_calls=[tool_call]
    )

    provider = GeminiProvider()
    tools = [{"name": "read_file", "description": "reads a file", "parameters": {"type": "object"}}]
    response = provider.complete([Message(role="user", content="read x.txt")], tools=tools)

    assert response.content == ""
    assert len(response.tool_calls) == 1
    tc = response.tool_calls[0]
    assert (tc.id, tc.name, tc.arguments) == ("call_1", "read_file", {"path": "/tmp/x.txt"})
    # The provider's own tool-call dict is preserved (see thought_signature
    # round-trip tests below for why this matters), not just id/name/args.
    assert tc.raw == tool_call.model_dump()

    _, kwargs = mock_client.chat.completions.create.call_args
    assert kwargs["tool_choice"] == "auto"
    assert kwargs["tools"][0]["function"]["name"] == "read_file"


@patch("orchestrator.providers.gemini_provider.OpenAI")
@patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=True)
def test_thought_signature_survives_into_the_next_turns_request(mock_openai_cls):
    """Real incident, reproduced end-to-end at the adapter level: Gemini
    attaches extra_content.google.thought_signature to a tool call made with
    internal reasoning, and 400s the NEXT request if that signature isn't
    echoed back verbatim when replaying the assistant's own tool-call
    message. Drives two real GeminiProvider.complete() calls, as core.py's
    tool-call loop actually does, and inspects the SECOND request's outgoing
    messages for the signature — not just that .raw got set somewhere."""
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client

    signature = "Eu8BCuwB-opaque-signature-blob"
    tool_call = _make_tool_call(
        "call_1", "get_weather", {"city": "Paris"},
        extra_content={"google": {"thought_signature": signature}},
    )
    mock_client.chat.completions.create.return_value = _make_response(
        content=None, tool_calls=[tool_call]
    )

    provider = GeminiProvider()
    tools = [{"name": "get_weather", "description": "weather", "parameters": {"type": "object"}}]

    turn1 = [Message(role="user", content="weather in Paris?")]
    response = provider.complete(turn1, tools=tools)
    tc = response.tool_calls[0]

    # Exactly what core.py's loop does: append the assistant's tool-call
    # message, then the tool's result, then call complete() again.
    turn2 = turn1 + [
        Message(role="assistant", content=response.content, tool_calls=[tc]),
        Message(role="tool", tool_call_id=tc.id, content="Sunny, 22C"),
    ]
    mock_client.chat.completions.create.return_value = _make_response(
        content="It's sunny and 22C in Paris.", tool_calls=[]
    )
    provider.complete(turn2, tools=tools)

    _, kwargs = mock_client.chat.completions.create.call_args
    assistant_msg = next(m for m in kwargs["messages"] if m.get("role") == "assistant")
    sent_call = assistant_msg["tool_calls"][0]
    assert sent_call["extra_content"]["google"]["thought_signature"] == signature


@patch("orchestrator.providers.gemini_provider.OpenAI")
@patch.dict(
    "os.environ",
    {
        "GEMINI_API_KEY": "test-key",
        "GEMINI_TEMPERATURE": "0.2",
        "GEMINI_TOP_P": "0.9",
        "GEMINI_MAX_TOKENS": "512",
        "GEMINI_STOP": "###, END",
        "GEMINI_SEED": "7",
    },
    clear=True,
)
def test_sampling_params_passthrough_from_env(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.return_value = _make_response()

    provider = GeminiProvider()
    provider.complete([Message(role="user", content="hi")])

    _, kwargs = mock_client.chat.completions.create.call_args
    assert kwargs["temperature"] == 0.2
    assert kwargs["top_p"] == 0.9
    assert kwargs["max_tokens"] == 512
    assert kwargs["stop"] == ["###", "END"]
    assert kwargs["seed"] == 7


@patch("orchestrator.providers.gemini_provider.OpenAI")
@patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=True)
def test_sampling_params_omitted_when_unset(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.return_value = _make_response()

    provider = GeminiProvider()
    provider.complete([Message(role="user", content="hi")])

    _, kwargs = mock_client.chat.completions.create.call_args
    for key in ("temperature", "top_p", "max_tokens", "stop", "seed"):
        assert key not in kwargs


@patch("orchestrator.providers.gemini_provider.OpenAI")
@patch.dict("os.environ", {"GEMINI_API_KEY": "bad-key"}, clear=True)
def test_401_authentication_error_propagates(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.side_effect = _request_error(
        401, openai.AuthenticationError, "Invalid API key"
    )

    provider = GeminiProvider()
    with pytest.raises(openai.AuthenticationError):
        provider.complete([Message(role="user", content="hi")])


@patch("orchestrator.providers.gemini_provider.OpenAI")
@patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=True)
def test_403_permission_denied_error_propagates(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.side_effect = _request_error(
        403, openai.PermissionDeniedError, "forbidden"
    )

    provider = GeminiProvider()
    with pytest.raises(openai.PermissionDeniedError):
        provider.complete([Message(role="user", content="hi")])


@patch("orchestrator.providers.gemini_provider.OpenAI")
@patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=True)
def test_429_rate_limit_error_propagates(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.side_effect = _request_error(
        429, openai.RateLimitError, "rate limited"
    )

    provider = GeminiProvider()
    with pytest.raises(openai.RateLimitError):
        provider.complete([Message(role="user", content="hi")])


@patch("orchestrator.providers.gemini_provider.OpenAI")
@patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=True)
def test_5xx_internal_server_error_propagates(mock_openai_cls):
    mock_client = MagicMock()
    mock_openai_cls.return_value = mock_client
    mock_client.chat.completions.create.side_effect = _request_error(
        500, openai.InternalServerError, "server error"
    )

    provider = GeminiProvider()
    with pytest.raises(openai.InternalServerError):
        provider.complete([Message(role="user", content="hi")])


def _stream_chunk(*, content: str | None = None, tool_call_deltas=None, model="gemini-3.6-flash"):
    delta = SimpleNamespace(content=content, tool_calls=tool_call_deltas)
    choice = SimpleNamespace(delta=delta, finish_reason=None)
    return SimpleNamespace(choices=[choice], model=model)


def _tool_call_delta(index: int, *, call_id: str | None = None, name: str = "", arguments: str = ""):
    function = SimpleNamespace(name=name, arguments=arguments) if (name or arguments) else None
    return SimpleNamespace(index=index, id=call_id, function=function)


@patch("orchestrator.providers.gemini_provider.OpenAI")
@patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=True)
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

    provider = GeminiProvider()
    events = list(provider.complete_stream([Message(role="user", content="what is 6*7")]))

    deltas = [e for e in events if isinstance(e, str)]
    final = [e for e in events if not isinstance(e, str)][0]

    assert deltas == ["The ", "answer ", "is 42."]
    assert final.content == "The answer is 42."
    assert final.model == "gemini-3.6-flash"
    assert final.tool_calls == []

    _, kwargs = mock_client.chat.completions.create.call_args
    assert kwargs["stream"] is True


@patch("orchestrator.providers.gemini_provider.OpenAI")
@patch.dict("os.environ", {"GEMINI_API_KEY": "test-key"}, clear=True)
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

    provider = GeminiProvider()
    events = list(
        provider.complete_stream(
            [Message(role="user", content="read x.txt")],
            tools=[{"name": "read_file", "description": "d", "parameters": {"type": "object"}}],
        )
    )

    final = events[-1]
    assert final.tool_calls == [ToolCall(id="call_1", name="read_file", arguments={"path": "x.txt"})]
