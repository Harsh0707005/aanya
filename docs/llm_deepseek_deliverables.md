# DeepSeek Provider — Deliverables

Concrete evidence for the DeepSeek `ModelProvider` adapter added on 2026-07-29.

## Files added/changed

- `orchestrator/providers/deepseek_provider.py` (new) — the adapter itself.
- `orchestrator/tests/test_deepseek_provider.py` (new) — hermetic unit tests.
- `orchestrator/config.py` (modified) — registers `"deepseek"` in the provider map.
- `.env.example` (modified) — documents the new env vars.
- `CLAUDE.md` (modified) — project-state documentation of the feature.

## Key excerpts

### `orchestrator/providers/deepseek_provider.py`

Provider selection registers `deepseek` by importing this class; the class itself
reuses the OpenAI SDK client and OpenAI's own message/tool conversion helpers
rather than re-implementing them:

```python
from openai import OpenAI

from .base import Message, ModelProvider, Response, ToolCall
from .openai_provider import _to_openai_messages, _to_openai_tools

_DEFAULT_BASE_URL = "https://api.deepseek.com"
_DEFAULT_MODEL = "deepseek-chat"

class DeepSeekProvider(ModelProvider):
```

Config/env handling — `DEEPSEEK_API_KEY` is required (raises like the other two
adapters do for their own key), `DEEPSEEK_BASE_URL` defaults to DeepSeek's own
endpoint but is overridable:

```python
    def __init__(self) -> None:
        api_key = os.environ.get("DEEPSEEK_API_KEY")
        if not api_key:
            raise RuntimeError("DEEPSEEK_API_KEY is not set")
        base_url = os.environ.get("DEEPSEEK_BASE_URL", _DEFAULT_BASE_URL)
        self._client = OpenAI(api_key=api_key, base_url=base_url)
        self._model = os.environ.get("DEEPSEEK_MODEL", _DEFAULT_MODEL)
```

Non-streaming call path (`complete`), the method required by the `ModelProvider`
ABC and the only one `core.py` actually calls:

```python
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

        deepseek_messages = _to_openai_messages(messages)
        if system:
            deepseek_messages.insert(0, {"role": "system", "content": system})

        result = self._client.chat.completions.create(
            model=self._model,
            messages=deepseek_messages,
            **kwargs,
        )
        ...
        return Response(
            content=choice.message.content or "",
            model=result.model,
            tool_calls=tool_calls,
            raw=result.model_dump(),
        )
```

Streaming call path (`complete_stream`) — not part of the `ModelProvider` ABC
(nothing in `core.py` consumes token deltas today), built on the SDK's own
`stream=True` SSE parsing, yielding text deltas then a final `Response`:

```python
    def complete_stream(
        self,
        messages: list[Message],
        tools: list[dict] | None = None,
        system: str | None = None,
    ):
        ...
        stream = self._client.chat.completions.create(
            model=self._model,
            messages=deepseek_messages,
            stream=True,
            **kwargs,
        )
        for chunk in stream:
            ...
            if delta and delta.content:
                content_parts.append(delta.content)
                yield delta.content
            if delta and delta.tool_calls:
                for tc_delta in delta.tool_calls:
                    slot = tool_call_chunks.setdefault(
                        tc_delta.index, {"id": None, "name": "", "arguments": ""}
                    )
                    ...
        yield Response(content="".join(content_parts), model=model_name, tool_calls=tool_calls, raw={})
```

Error mapping — deliberately no custom wrapper. Because the adapter reuses the
`openai` SDK against an OpenAI-compatible API, HTTP failures already surface as
the SDK's own typed exceptions for free (verified by the 401/403/429/5xx tests
below); there is no `try/except` translation layer in the adapter.

### `orchestrator/config.py`

Provider registration — the one line that makes `MODEL_PROVIDER=deepseek` work,
mirroring how `claude`/`openai` are registered:

```python
from .providers.deepseek_provider import DeepSeekProvider

_PROVIDERS = {
    "claude": ClaudeProvider,
    "openai": OpenAIProvider,
    "deepseek": DeepSeekProvider,
}
```

### `.env.example`

```
DEEPSEEK_API_KEY=
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-chat
```

### `orchestrator/tests/test_deepseek_provider.py`

Error-mapping tests confirm SDK exceptions propagate untouched (no bespoke
error type):

```python
def test_401_authentication_error_propagates(mock_openai_cls):
    ...
    with pytest.raises(openai.AuthenticationError):
        provider.complete([...])
```

Streaming assembly test confirms tool-call argument fragments are correctly
accumulated across chunks by index:

```python
def test_complete_stream_assembles_tool_call_deltas(mock_openai_cls):
```

## Tests run

Command: `.venv/bin/pytest orchestrator/tests/test_deepseek_provider.py -v`

Result: **14 passed, 0 failed** in 1.88s. Coverage includes: missing-API-key
error, default/custom `base_url`+model from env, arbitrary model passthrough,
non-streaming success (asserts exact `messages`/`system` shape sent to the
SDK), tool-call round-trip, sampling-param passthrough (present and absent),
401/403/429/5xx propagating as the SDK's own exception types, and
`complete_stream` for both plain text deltas and multi-chunk tool-call
assembly. All mocks patch at the `OpenAI` client boundary
(`patch("orchestrator.providers.deepseek_provider.OpenAI")`) — no network
calls. The full suite was not re-run per the scoped ask; only this file.

## Design note vs. OpenAI/Anthropic

`DeepSeekProvider` follows the same adapter shape as `ClaudeProvider` and
`OpenAIProvider` — a class implementing `ModelProvider.complete(messages,
tools, system) -> Response`, reading its API key from an env var and raising
`RuntimeError` if unset — but its internals are a thinner wrapper than either
sibling. `OpenAIProvider` and `ClaudeProvider` each own their message/tool
schema conversion because their wire formats differ from each other
(`input_schema` vs. `{"type": "function", ...}`); `DeepSeekProvider` needs no
such layer of its own because DeepSeek's `/v1/chat/completions` API is
byte-for-byte OpenAI's chat-completions shape, so it imports
`_to_openai_messages`/`_to_openai_tools` directly from `openai_provider.py`
and constructs the official `openai.OpenAI` client pointed at a different
`base_url`. The other difference is optional sampling-parameter passthrough
(`DEEPSEEK_TEMPERATURE`/`TOP_P`/`MAX_TOKENS`/`STOP`/`SEED`, all read from env
at `__init__` and merged into the request only if set) — neither
`OpenAIProvider` nor `ClaudeProvider` exposes this today (Claude only exposes
`ANTHROPIC_MAX_TOKENS` for its own token-cap workaround). Finally,
`DeepSeekProvider` adds `complete_stream`, a generator not present on either
sibling and not part of the `ModelProvider` ABC, since neither existing
adapter surfaces token-level streaming to `core.py` — it's provided as a
ready-to-use capability for a future streaming consumer, not wired into the
app today.
