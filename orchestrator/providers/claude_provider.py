import os

from anthropic import Anthropic

from .base import Message, ModelProvider, Response


class ClaudeProvider(ModelProvider):
    def __init__(self) -> None:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set")
        self._client = Anthropic(api_key=api_key)
        self._model = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5")

    def complete(self, messages: list[Message], tools: list[dict] | None = None) -> Response:
        kwargs = {}
        if tools:
            kwargs["tools"] = tools

        result = self._client.messages.create(
            model=self._model,
            max_tokens=1024,
            messages=[{"role": m.role, "content": m.content} for m in messages],
            **kwargs,
        )

        text = "".join(block.text for block in result.content if block.type == "text")
        return Response(content=text, model=result.model, raw=result.model_dump())
