import os

from openai import OpenAI

from .base import Message, ModelProvider, Response, ToolCall
from .openai_provider import _to_openai_messages, _to_openai_tools, parse_tool_arguments, usage_from_openai

# Official OpenAI-compatible endpoint for the Gemini Developer API:
# https://ai.google.dev/gemini-api/docs/openai
_DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
# Current stable Flash default (GA). Override with GEMINI_MODEL.
_DEFAULT_MODEL = "gemini-3.6-flash"


def _parse_stop(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    return [s for s in (part.strip() for part in raw.split(",")) if s]


def _tool_call(call_id, name, arguments_raw, full_raw: dict | None = None):
    """Build a ToolCall, tolerating arguments the model malformed.

    `full_raw`, when given, is the provider's own tool-call dict verbatim —
    see ToolCall.raw's docstring (base.py). CRITICAL for Gemini specifically:
    when the model used internal reasoning to decide on a tool call, it
    attaches an opaque `extra_content.google.thought_signature` that MUST be
    echoed back verbatim in the next turn's request or Gemini rejects it with
    a 400 ("Function call is missing a thought_signature..."). Passing
    `tc.model_dump()` here (the openai SDK's BaseModel uses `extra="allow"`,
    so unknown fields like extra_content survive the dump) is what lets
    _to_openai_messages() round-trip it without this adapter needing to know
    the field's exact shape."""
    arguments, bad = parse_tool_arguments(arguments_raw)
    return ToolCall(id=call_id, name=name, arguments=arguments, raw_arguments=bad, raw=full_raw)


class GeminiProvider(ModelProvider):
    """Adapter for Google's Gemini API via the OpenAI-compatible endpoint.

    Gemini's `/v1beta/openai/chat/completions` wire format matches OpenAI
    chat-completions (request/response bodies, SSE streaming, tool-calling),
    so this reuses the OpenAI SDK client pointed at Google's base URL plus
    the same message/tool conversion helpers OpenAIProvider already defines —
    same approach as DeepSeekProvider. Default model is gemini-3.6-flash;
    any other model string (e.g. gemini-2.5-flash, gemini-3.5-flash) is
    passed through as-is via GEMINI_MODEL.
    """

    def __init__(self, model: str | None = None) -> None:
        api_key = os.environ.get("GEMINI_API_KEY")
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is not set")
        base_url = os.environ.get("GEMINI_BASE_URL", _DEFAULT_BASE_URL)
        self._client = OpenAI(api_key=api_key, base_url=base_url)
        self._model = model or os.environ.get("GEMINI_MODEL", _DEFAULT_MODEL)

        # Optional passthrough sampling params, same "read from env" pattern
        # as DEEPSEEK_* / ANTHROPIC_MAX_TOKENS. Unset = let Gemini default.
        self._temperature = _optional_float("GEMINI_TEMPERATURE")
        self._top_p = _optional_float("GEMINI_TOP_P")
        self._max_tokens = _optional_int("GEMINI_MAX_TOKENS")
        self._stop = _parse_stop(os.environ.get("GEMINI_STOP"))
        self._seed = _optional_int("GEMINI_SEED")

    def _sampling_kwargs(self) -> dict:
        kwargs = {}
        if self._temperature is not None:
            kwargs["temperature"] = self._temperature
        if self._top_p is not None:
            kwargs["top_p"] = self._top_p
        if self._max_tokens is not None:
            kwargs["max_tokens"] = self._max_tokens
        if self._stop is not None:
            kwargs["stop"] = self._stop
        if self._seed is not None:
            kwargs["seed"] = self._seed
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

        gemini_messages = _to_openai_messages(messages)
        if system:
            gemini_messages.insert(0, {"role": "system", "content": system})

        result = self._client.chat.completions.create(
            model=self._model,
            messages=gemini_messages,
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
        """Stream a completion, yielding incremental text deltas as they
        arrive and finally the assembled Response.

        Not currently called anywhere in the orchestrator — core.py's
        tool-call loop only ever calls `complete()` (same as DeepSeek).
        This method exists so a future streaming consumer can plug into
        Gemini's OpenAI-compatible SSE stream via the SDK's `stream=True`.

        Yields `str` deltas for each incremental chunk, then finally the
        terminal `Response` object once the stream ends.

        KNOWN GAP if this ever gets wired up: unlike `complete()`, the
        resulting ToolCalls here don't get a `raw` dict (there's no single
        provider response object to `model_dump()` — tool calls are
        accumulated piecemeal from streamed deltas), so `thought_signature`
        (see `_tool_call`'s docstring) would NOT round-trip and a
        multi-turn tool-calling conversation over this path would hit the
        same 400 `complete()` used to hit before that fix. Not worth solving
        for a path nothing calls; revisit if that changes.
        """
        kwargs = self._sampling_kwargs()
        if tools:
            kwargs["tools"] = _to_openai_tools(tools)
            kwargs["tool_choice"] = "auto"

        gemini_messages = _to_openai_messages(messages)
        if system:
            gemini_messages.insert(0, {"role": "system", "content": system})

        content_parts: list[str] = []
        tool_call_chunks: dict[int, dict] = {}
        model_name = self._model

        stream = self._client.chat.completions.create(
            model=self._model,
            messages=gemini_messages,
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
