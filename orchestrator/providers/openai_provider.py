import os

from openai import OpenAI

from .base import Message, ModelProvider, Response


class OpenAIProvider(ModelProvider):
    def __init__(self) -> None:
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is not set")
        self._client = OpenAI(api_key=api_key)
        self._model = os.environ.get("OPENAI_MODEL", "gpt-4o")

    def complete(self, messages: list[Message], tools: list[dict] | None = None) -> Response:
        kwargs = {}
        if tools:
            kwargs["tools"] = tools

        result = self._client.chat.completions.create(
            model=self._model,
            messages=[{"role": m.role, "content": m.content} for m in messages],
            **kwargs,
        )

        choice = result.choices[0]
        return Response(content=choice.message.content or "", model=result.model, raw=result.model_dump())
