import json
import os

from openai import OpenAI

from .base import Message, ModelProvider, Response, ToolCall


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
        system: str | list[str] | None = None,
    ) -> Response:
        kwargs = {}
        if tools:
            kwargs["tools"] = _to_openai_tools(tools)
            kwargs["tool_choice"] = "auto"

        openai_messages = _to_openai_messages(messages)
        system_text = _join_system(system)
        if system_text:
            openai_messages.insert(0, {"role": "system", "content": system_text})

        result = self._client.chat.completions.create(
            model=self._model,
            messages=openai_messages,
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
