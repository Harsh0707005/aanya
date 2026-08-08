import json
import os

from openai import OpenAI

from .base import Message, ModelProvider, Response, ToolCall


def parse_tool_arguments(text) -> tuple[dict, str | None]:
    """Parse a tool call's JSON arguments leniently.

    Returns (arguments, raw_text_if_unparseable). NEVER raises — see
    ToolCall.raw_arguments for why that matters.

    The lenient step earns its keep: the common real failure is "Extra data",
    i.e. valid JSON followed by more content (a second object, a stray
    fragment). raw_decode takes the first complete object, which is the
    intended payload, so a call that would otherwise have killed the whole run
    simply works.

    Shared with the DeepSeek adapter, which speaks the same wire format.
    """
    if not text:
        return {}, None
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        try:
            parsed, _end = json.JSONDecoder().raw_decode(str(text).lstrip())
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}, str(text)
    # A JSON scalar ("5", "null") parses fine but is not a set of arguments.
    if not isinstance(parsed, dict):
        return {}, str(text)
    return parsed, None


def _tool_call(call_id, name, raw):
    """Build a ToolCall, tolerating arguments the model malformed."""
    arguments, bad = parse_tool_arguments(raw)
    return ToolCall(id=call_id, name=name, arguments=arguments, raw_arguments=bad)


def _to_openai_tools(tools: list[dict]) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["parameters"],
            },
        }
        for t in tools
    ]


def _to_openai_messages(messages: list[Message]) -> list[dict]:
    out = []
    for m in messages:
        if m.role == "tool":
            out.append({"role": "tool", "tool_call_id": m.tool_call_id, "content": m.content})
        elif m.role == "assistant" and m.tool_calls:
            out.append(
                {
                    "role": "assistant",
                    "content": m.content or None,
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)},
                        }
                        for tc in m.tool_calls
                    ],
                }
            )
        elif m.role == "user" and m.images:
            # Vision: text part plus image_url data-URI part(s).
            content = []
            if m.content:
                content.append({"type": "text", "text": m.content})
            for img in m.images:
                content.append(
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img}"}}
                )
            out.append({"role": "user", "content": content})
        else:
            out.append({"role": m.role, "content": m.content})
    return out


class OpenAIProvider(ModelProvider):
    def __init__(self, model: str | None = None) -> None:
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is not set")
        self._client = OpenAI(api_key=api_key)
        self._model = model or os.environ.get("OPENAI_MODEL", "gpt-4o")

    def complete(
        self,
        messages: list[Message],
        tools: list[dict] | None = None,
        system: str | None = None,
    ) -> Response:
        kwargs = {}
        if tools:
            kwargs["tools"] = _to_openai_tools(tools)
            kwargs["tool_choice"] = "auto"

        openai_messages = _to_openai_messages(messages)
        if system:
            openai_messages.insert(0, {"role": "system", "content": system})

        result = self._client.chat.completions.create(
            model=self._model,
            messages=openai_messages,
            **kwargs,
        )

        choice = result.choices[0]
        tool_calls = [
            _tool_call(tc.id, tc.function.name, tc.function.arguments)
            for tc in (choice.message.tool_calls or [])
        ]

        return Response(
            content=choice.message.content or "",
            model=result.model,
            tool_calls=tool_calls,
            raw=result.model_dump(),
        )
