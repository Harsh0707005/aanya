import json
import os

from openai import OpenAI

from .base import Message, ModelProvider, Response, ToolCall
from .openai_provider import _to_openai_messages, _to_openai_tools


def _join_system(system):
    """Flatten the segmented system prompt into one string.

    This API has no explicit prompt-cache markers — it caches a long prefix
    automatically — and since the segments are ordered stable-first, that
    automatic caching already lands on the right boundary. Joining keeps the
    text the model sees identical to the single-string form.
    """
    if system is None:
        return None
    if isinstance(system, str):
        return system
    return "\n\n".join(s for s in system if s)


_DEFAULT_BASE_URL = "https://api.deepseek.com"
_DEFAULT_MODEL = "deepseek-chat"


def _parse_stop(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    return [s for s in (part.strip() for part in raw.split(",")) if s]


class DeepSeekProvider(ModelProvider):
    """Adapter for DeepSeek's /v1/chat/completions API.

    DeepSeek's wire format is the OpenAI chat-completions shape (request and
    response bodies, SSE streaming format, tool-calling), so this reuses the
    OpenAI SDK client pointed at DeepSeek's base URL plus the same
    message/tool conversion helpers OpenAIProvider already defines — no
    separate translation layer needed. Model choices: "deepseek-chat"
    (default) and "deepseek-reasoner"; any other string is passed through
    as-is.
    """

    def __init__(self, model: str | None = None) -> None:
        api_key = os.environ.get("DEEPSEEK_API_KEY")
        if not api_key:
            raise RuntimeError("DEEPSEEK_API_KEY is not set")
        base_url = os.environ.get("DEEPSEEK_BASE_URL", _DEFAULT_BASE_URL)
        self._client = OpenAI(api_key=api_key, base_url=base_url)
        self._model = model or os.environ.get("DEEPSEEK_MODEL", _DEFAULT_MODEL)

        # Optional passthrough sampling params, same "read from env" pattern
        # as ANTHROPIC_MAX_TOKENS on the Claude adapter. Unset = let DeepSeek
        # use its own default for that parameter.
        self._temperature = _optional_float("DEEPSEEK_TEMPERATURE")
        self._top_p = _optional_float("DEEPSEEK_TOP_P")
        self._max_tokens = _optional_int("DEEPSEEK_MAX_TOKENS")
        self._stop = _parse_stop(os.environ.get("DEEPSEEK_STOP"))
        self._seed = _optional_int("DEEPSEEK_SEED")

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
        system: str | list[str] | None = None,
    ) -> Response:
        kwargs = self._sampling_kwargs()
        if tools:
            kwargs["tools"] = _to_openai_tools(tools)
            kwargs["tool_choice"] = "auto"

        deepseek_messages = _to_openai_messages(messages)
        system_text = _join_system(system)
        if system_text:
            deepseek_messages.insert(0, {"role": "system", "content": system_text})

        result = self._client.chat.completions.create(
            model=self._model,
            messages=deepseek_messages,
            **kwargs,
        )

        choice = result.choices[0]
        tool_calls = [
            ToolCall(id=tc.id, name=tc.function.name, arguments=json.loads(tc.function.arguments))
            for tc in (choice.message.tool_calls or [])
        ]

        return Response(
            content=choice.message.content or "",
            model=result.model,
            tool_calls=tool_calls,
            raw=result.model_dump(),
        )

    def complete_stream(
        self,
        messages: list[Message],
        tools: list[dict] | None = None,
        system: str | list[str] | None = None,
    ):
        """Stream a completion, yielding incremental text deltas as they
        arrive and finally the assembled Response.

        Not currently called anywhere in the orchestrator — core.py's
        tool-call loop only ever calls `complete()` (no provider in this
        codebase surfaces token-by-token streaming to the app; Claude's own
        adapter uses `.stream()` internally purely to dodge an SDK timeout
        guard, still returning one final Response). This method exists so a
        future streaming consumer has something to plug into for DeepSeek's
        OpenAI-compatible SSE stream, built on the SDK's own `stream=True`
        (which already parses the `data: {...}` / `data: [DONE]` framing).

        Yields `str` deltas for each incremental chunk, then finally the
        terminal `Response` object (mirroring `complete()`'s return value)
        once the stream reaches its final chunk.
        """
        kwargs = self._sampling_kwargs()
        if tools:
            kwargs["tools"] = _to_openai_tools(tools)
            kwargs["tool_choice"] = "auto"

        deepseek_messages = _to_openai_messages(messages)
        system_text = _join_system(system)
        if system_text:
            deepseek_messages.insert(0, {"role": "system", "content": system_text})

        content_parts: list[str] = []
        tool_call_chunks: dict[int, dict] = {}
        model_name = self._model

        stream = self._client.chat.completions.create(
            model=self._model,
            messages=deepseek_messages,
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
            ToolCall(id=slot["id"], name=slot["name"], arguments=json.loads(slot["arguments"] or "{}"))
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
