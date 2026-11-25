import os

from anthropic import Anthropic

from .base import Message, ModelProvider, Response, ToolCall, image_media_type


_CACHE = {"type": "ephemeral"}


def _to_anthropic_tools(tools: list[dict]) -> list[dict]:
    out = [
        {"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
        for t in tools
    ]
    # Breakpoint 1: the whole tool catalogue. Anthropic caches tools → system
    # → messages as one prefix; a marker on the LAST tool caches every tool.
    if out:
        out[-1] = {**out[-1], "cache_control": _CACHE}
    return out


def _system_blocks(system: str) -> list[dict]:
    # Breakpoint 2: the system prompt. core keeps it free of per-turn and
    # per-request text, so this block is identical across turns and across
    # most runs.
    return [{"type": "text", "text": system, "cache_control": _CACHE}]


def _mark_last_message(out: list[dict]) -> None:
    """Breakpoint 3, moving: the last block of the last message. Anthropic
    looks back up to 20 blocks for a previous breakpoint, so each turn's
    request reuses the cache written by the previous turn and only the newest
    tool results are new. Converts a plain-string content to a block list so
    the marker has somewhere to live."""
    if not out:
        return
    last = out[-1]
    content = last.get("content")
    if isinstance(content, str):
        if not content:
            return
        last["content"] = [{"type": "text", "text": content, "cache_control": _CACHE}]
        return
    if isinstance(content, list) and content:
        content[-1] = {**content[-1], "cache_control": _CACHE}


def _usage_from_anthropic(result) -> dict:
    try:
        u = result.usage
        out = {}
        for src, dst in (("input_tokens", "input"), ("output_tokens", "output"),
                         ("cache_read_input_tokens", "cache_read"),
                         ("cache_creation_input_tokens", "cache_write")):
            v = getattr(u, src, None)
            if v is not None:
                out[dst] = int(v)
        return out
    except Exception:
        return {}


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
                    "source": {"type": "base64", "media_type": image_media_type(img), "data": img},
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
        system: str | None = None,
    ) -> Response:
        kwargs = {}
        if tools:
            kwargs["tools"] = _to_anthropic_tools(tools)
        if system:
            kwargs["system"] = _system_blocks(system)
        anthropic_messages = _to_anthropic_messages(messages)
        _mark_last_message(anthropic_messages)

        # Stream and collect the final message: at the model's max output the
        # SDK refuses a non-streaming request (it estimates the response would
        # exceed the HTTP timeout). Streaming avoids that while giving the same
        # final Message object.
        with self._client.messages.stream(
            model=self._model,
            max_tokens=self._max_tokens,
            messages=anthropic_messages,
            **kwargs,
        ) as stream:
            from . import hints as _hints

            sink = _hints.current_sink()
            if sink is not None:
                for piece in stream.text_stream:
                    sink.write(piece)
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
            usage=_usage_from_anthropic(result),
        )
