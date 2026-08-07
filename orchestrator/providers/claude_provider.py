import os

from anthropic import Anthropic

from .base import Message, ModelProvider, Response, ToolCall


def _to_anthropic_system(system: str | list[str]) -> list[dict]:
    """Anthropic's system blocks, with a cache breakpoint at the stable/volatile
    boundary.

    Anthropic caches only what you explicitly mark (unlike DeepSeek and OpenAI,
    which cache a long prefix automatically — verified against DeepSeek: a
    repeat call reported 7,424 of 7,531 prompt tokens as a cache hit). A
    breakpoint caches everything up to AND INCLUDING itself, and tools are sent
    ahead of the system prompt, so marking the end of the fixed prompt text
    also caches the tool schemas — together ~14,400 tokens that are identical
    on every call.

    The boundary matters more than it looks. Marking the WHOLE system prompt
    would put the per-query memory block inside the cached span, so the prefix
    would differ on nearly every question and essentially never hit — and a
    cache WRITE costs 1.25x a normal input token against 0.1x for a read, so
    that version made calls ~25% more expensive rather than cheaper. Measured:
    the assembled prompt for two different questions is byte-identical up to
    char 33,268 and diverges immediately after, exactly where the retrieved
    memories are appended.

    A bare string carries no boundary information, so it gets no breakpoint —
    correct by default, since a wrong one costs money rather than saving it.
    """
    segments = [s for s in ([system] if isinstance(system, str) else list(system)) if s]
    if not segments:
        return []
    blocks = []
    for i, text in enumerate(segments):
        block = {"type": "text", "text": text}
        # Everything before the final segment is the stable prefix.
        if i < len(segments) - 1:
            block["cache_control"] = {"type": "ephemeral"}
        blocks.append(block)
    return blocks


def _to_anthropic_tools(tools: list[dict]) -> list[dict]:
    return [
        {"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
        for t in tools
    ]


def _to_anthropic_messages(messages: list[Message]) -> list[dict]:
    out = []
    for m in messages:
        if m.role == "tool":
            out.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": m.tool_call_id, "content": m.content}
                    ],
                }
            )
        elif m.role == "assistant" and m.tool_calls:
            blocks = []
            if m.content:
                blocks.append({"type": "text", "text": m.content})
            for tc in m.tool_calls:
                blocks.append({"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.arguments})
            out.append({"role": "assistant", "content": blocks})
        elif m.role == "user" and m.images:
            # Vision: image block(s) followed by the text question.
            blocks = [
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": img},
                }
                for img in m.images
            ]
            if m.content:
                blocks.append({"type": "text", "text": m.content})
            out.append({"role": "user", "content": blocks})
        else:
            out.append({"role": m.role, "content": m.content})
    return out


class ClaudeProvider(ModelProvider):
    def __init__(self, model: str | None = None) -> None:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set")
        self._client = Anthropic(api_key=api_key)
        self._model = model or os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5")
        # The Anthropic API requires max_tokens (it can't be omitted), so
        # "no cap" means the model's maximum output — 128K for claude-sonnet-5.
        # Overridable for models with a different ceiling (e.g. Haiku is 64K).
        self._max_tokens = int(os.environ.get("ANTHROPIC_MAX_TOKENS", "64000"))

    def complete(
        self,
        messages: list[Message],
        tools: list[dict] | None = None,
        system: str | list[str] | None = None,
    ) -> Response:
        kwargs = {}
        if tools:
            kwargs["tools"] = _to_anthropic_tools(tools)
        if system:
            kwargs["system"] = _to_anthropic_system(system)

        # Stream and collect the final message: at the model's max output the
        # SDK refuses a non-streaming request (it estimates the response would
        # exceed the HTTP timeout). Streaming avoids that while giving the same
        # final Message object.
        with self._client.messages.stream(
            model=self._model,
            max_tokens=self._max_tokens,
            messages=_to_anthropic_messages(messages),
            **kwargs,
        ) as stream:
            result = stream.get_final_message()

        text_parts = []
        tool_calls = []
        for block in result.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                tool_calls.append(ToolCall(id=block.id, name=block.name, arguments=block.input))

        # A tool call truncated by the token cap has incomplete/invalid
        # arguments — do not return it as if it were a real call, or the
        # orchestrator will execute a broken call and (worse) retry it into a
        # loop. Fail loudly with actionable guidance instead.
        if result.stop_reason == "max_tokens" and tool_calls:
            raise RuntimeError(
                f"model response was truncated at the {self._max_tokens}-token cap while emitting a "
                f"tool call, so its arguments are incomplete. Raise ANTHROPIC_MAX_TOKENS and retry."
            )

        return Response(
            content="".join(text_parts),
            model=result.model,
            tool_calls=tool_calls,
            raw=result.model_dump(),
        )
