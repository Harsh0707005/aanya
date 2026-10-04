import os

from openai import OpenAI

from .base import Message, ModelProvider, Response, ToolCall
from .openai_provider import _to_openai_messages, _to_openai_tools, parse_tool_arguments, usage_from_openai

# xAI's OpenAI-compatible Chat Completions endpoint.
# https://docs.x.ai/developers/model-capabilities/legacy/chat-completions
_DEFAULT_BASE_URL = "https://api.x.ai/v1"
# Flagship text model. Confirmed on https://docs.x.ai/developers/models
# and https://docs.x.ai/developers/models/grok-4.7 ("Model name: grok-4.7").
_DEFAULT_MODEL = "grok-4.7"


def _parse_stop(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    return [s for s in (part.strip() for part in raw.split(",")) if s]


def _tool_call(call_id, name, arguments_raw, full_raw: dict | None = None):
    """Build a ToolCall, tolerating arguments the model malformed.

    `full_raw`, when given, is the provider's own tool-call dict verbatim —
    see ToolCall.raw's docstring (base.py). Same preservation the other
    OpenAI-shaped adapters do, so a later turn can replay extension fields.
    """
    arguments, bad = parse_tool_arguments(arguments_raw)
    return ToolCall(id=call_id, name=name, arguments=arguments, raw_arguments=bad, raw=full_raw)


class GrokProvider(ModelProvider):
    """Adapter for xAI's Grok API via the OpenAI-compatible chat endpoint.

    Grok's `/v1/chat/completions` wire format matches OpenAI chat-completions
    (request/response bodies, SSE streaming, tool-calling, image_url parts),
    so this reuses the OpenAI SDK client pointed at ``https://api.x.ai/v1``
    plus the same message/tool conversion helpers OpenAIProvider already
    defines — same approach as DeepSeekProvider and GeminiProvider. Default
    model is ``grok-4.7``; any other model string is passed through as-is
    via ``GROK_MODEL``.

    ``ModelProvider`` only requires ``complete()``. ``complete_stream()`` is
    the same extra method DeepSeek and Gemini expose: core's tool loop does
    not call it. It exists so a streaming consumer can use xAI's SSE stream.
    """

    def __init__(self, model: str | None = None) -> None:
        api_key = os.environ.get("GROK_API_KEY")
        if not api_key:
            raise RuntimeError("GROK_API_KEY is not set")
        base_url = os.environ.get("GROK_BASE_URL", _DEFAULT_BASE_URL)
        self._client = OpenAI(api_key=api_key, base_url=base_url)
        self._model = model or os.environ.get("GROK_MODEL", _DEFAULT_MODEL)

        # Optional passthrough sampling params, same "read from env" pattern
        # as DEEPSEEK_* / GEMINI_*. Unset = let xAI default.
        # GROK_MAX_TOKENS maps to max_completion_tokens: xAI deprecates
        # max_tokens on this endpoint.
        self._temperature = _optional_float("GROK_TEMPERATURE")
        self._top_p = _optional_float("GROK_TOP_P")
        self._max_completion_tokens = _optional_int("GROK_MAX_TOKENS")
        self._stop = _parse_stop(os.environ.get("GROK_STOP"))
        self._seed = _optional_int("GROK_SEED")
        self._reasoning_effort = (os.environ.get("GROK_REASONING_EFFORT") or "").strip() or None

    def _sampling_kwargs(self) -> dict:
        kwargs = {}
        if self._temperature is not None:
            kwargs["temperature"] = self._temperature
        if self._top_p is not None:
            kwargs["top_p"] = self._top_p
        if self._max_completion_tokens is not None:
            kwargs["max_completion_tokens"] = self._max_completion_tokens
        if self._stop is not None:
            kwargs["stop"] = self._stop
        if self._seed is not None:
            kwargs["seed"] = self._seed
        if self._reasoning_effort is not None:
            kwargs["reasoning_effort"] = self._reasoning_effort
        return kwargs

    def complete(
        self,
        messages: list[Message],
        tools: list[dict] | None = None,
        system: str | None = None,
    ) -> Response:
        kwargs = self._sampling_kwargs()
        if tools:
            kwargs["tools"] = _to_openai_tools(tools)
            kwargs["tool_choice"] = "auto"

        grok_messages = _to_openai_messages(messages)
        if system:
            grok_messages.insert(0, {"role": "system", "content": system})

        result = self._client.chat.completions.create(
            model=self._model,
            messages=grok_messages,
            **kwargs,
        )

        choice = result.choices[0]
        tool_calls = [
            _tool_call(tc.id, tc.function.name, tc.function.arguments, tc.model_dump())
            for tc in (choice.message.tool_calls or [])
        ]

        return Response(
            content=choice.message.content or "",
            model=result.model,
            tool_calls=tool_calls,
            raw=result.model_dump(),
            usage=usage_from_openai(result),
        )

    def complete_stream(
        self,
        messages: list[Message],
        tools: list[dict] | None = None,
        system: str | None = None,
    ):
        """Stream a completion, yielding incremental text deltas, then the
        assembled Response.

        Not called by core.py (same as DeepSeek/Gemini). Yields ``str``
        deltas, then a final ``Response``. Streamed tool calls are assembled
        from deltas and do not carry ``raw`` — there is no single response
        object to dump.
        """
        kwargs = self._sampling_kwargs()
        if tools:
            kwargs["tools"] = _to_openai_tools(tools)
            kwargs["tool_choice"] = "auto"

        grok_messages = _to_openai_messages(messages)
        if system:
            grok_messages.insert(0, {"role": "system", "content": system})

        content_parts: list[str] = []
        tool_call_chunks: dict[int, dict] = {}
        model_name = self._model

        stream = self._client.chat.completions.create(
            model=self._model,
            messages=grok_messages,
            stream=True,
            **kwargs,
        )
        for chunk in stream:
            model_name = chunk.model or model_name
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if delta and delta.content:
                content_parts.append(delta.content)
                yield delta.content
            if delta and delta.tool_calls:
                for tc_delta in delta.tool_calls:
                    slot = tool_call_chunks.setdefault(
                        tc_delta.index, {"id": None, "name": "", "arguments": ""}
                    )
                    if tc_delta.id:
                        slot["id"] = tc_delta.id
                    if tc_delta.function:
                        if tc_delta.function.name:
                            slot["name"] += tc_delta.function.name
                        if tc_delta.function.arguments:
                            slot["arguments"] += tc_delta.function.arguments

        tool_calls = [
            _tool_call(slot["id"], slot["name"], slot["arguments"])
            for slot in (tool_call_chunks[i] for i in sorted(tool_call_chunks))
        ]

        yield Response(
            content="".join(content_parts),
            model=model_name,
            tool_calls=tool_calls,
            raw={},
        )


def _optional_float(env_var: str) -> float | None:
    raw = os.environ.get(env_var)
    return float(raw) if raw else None


def _optional_int(env_var: str) -> int | None:
    raw = os.environ.get(env_var)
    return int(raw) if raw else None
