import json
import os
import re
import sys

from openai import OpenAI

from .base import Message, ModelProvider, Response, ToolCall, image_media_type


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


def _tool_call(call_id, name, arguments_raw, full_raw: dict | None = None):
    """Build a ToolCall, tolerating arguments the model malformed.

    `full_raw`, when given, is the provider's own tool-call dict verbatim
    (e.g. `tc.model_dump()`) — see ToolCall.raw's docstring for why this
    matters (round-tripping provider extensions like Gemini's
    thought_signature)."""
    arguments, bad = parse_tool_arguments(arguments_raw)
    return ToolCall(id=call_id, name=name, arguments=arguments, raw_arguments=bad, raw=full_raw)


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


def _tool_call_wire(tc: ToolCall) -> dict:
    """The dict to put in a request's `tool_calls` array for this call.

    Prefers `tc.raw` verbatim when it's present and OpenAI-tool-call-shaped
    (has a "function" key) — that's the provider's OWN original response
    object, so replaying it exactly preserves any extension fields the
    canonical id/name/arguments shape has no place for (see ToolCall.raw's
    docstring: this is what fixes Gemini's thought_signature 400). Falls
    back to reconstructing the minimal shape when there's no raw to reuse
    (Claude-originated calls, or any future adapter that doesn't set it) —
    same as before this existed, so nothing regresses for the common case.
    """
    if isinstance(tc.raw, dict) and isinstance(tc.raw.get("function"), dict):
        return tc.raw
    return {
        "id": tc.id,
        "type": "function",
        "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)},
    }


def stream_chat(client, model: str, messages: list, kwargs: dict, sink, make_tool_call) -> Response:
    """One chat completion, streamed: text goes to ``sink.write`` as it
    arrives, and the same Response a plain call builds is returned at the end
    (content, tool calls with their arguments joined, usage, finish reason).
    Shared by the adapters that speak this wire format."""
    params = dict(kwargs)
    params["stream"] = True
    params["stream_options"] = {"include_usage": True}
    content: list[str] = []
    calls: dict[int, dict] = {}
    model_name, finish, last_usage = model, None, None
    with client.chat.completions.create(model=model, messages=messages, **params) as stream:
        for chunk in stream:
            model_name = getattr(chunk, "model", None) or model_name
            if getattr(chunk, "usage", None) is not None:
                last_usage = chunk
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            if choice.finish_reason:
                finish = choice.finish_reason
            delta = choice.delta
            if delta is None:
                continue
            if delta.content:
                content.append(delta.content)
                sink.write(delta.content)
            for tc in delta.tool_calls or []:
                slot = calls.setdefault(tc.index, {"id": None, "name": "", "arguments": "", "extra": {}})
                if tc.id:
                    slot["id"] = tc.id
                if tc.function:
                    if tc.function.name:
                        slot["name"] += tc.function.name
                    if tc.function.arguments:
                        slot["arguments"] += tc.function.arguments
                        if slot["name"] == "make_image" and not slot.get("told") and hasattr(sink, "preparing"):
                            slot["told"] = True
                            sink.preparing("Making the picture")
                        if slot["name"] == "edit_file" and not slot.get("told") and hasattr(sink, "preparing"):
                            slot["told"] = True
                            sink.preparing("Making the changes")
                        if slot["name"] == "make_file" and not slot.get("told") and len(slot["arguments"]) < 600:
                            named = re.search(r'"filename"\s*:\s*"([^"\\]{1,80})"', slot["arguments"])
                            if named and hasattr(sink, "preparing"):
                                slot["told"] = True
                                sink.preparing(f"Writing {named[1]}")
    tool_calls = []
    for i in sorted(calls):
        c = calls[i]
        wire = {"id": c["id"], "type": "function",
                "function": {"name": c["name"], "arguments": c["arguments"]}}
        tool_calls.append(make_tool_call(c["id"], c["name"], c["arguments"], wire))
    return Response(
        content="".join(content),
        model=model_name,
        tool_calls=tool_calls,
        raw={"choices": [{"finish_reason": finish}], "streamed": True},
        usage=usage_from_openai(last_usage) if last_usage is not None else {},
    )


def usage_from_openai(result) -> dict:
    """Normalize an OpenAI-shaped `usage` object. Shared by every adapter
    that speaks this wire format (OpenAI, DeepSeek, Gemini-compat).

    OpenAI reports cached input under prompt_tokens_details.cached_tokens;
    DeepSeek reports prompt_cache_hit_tokens / prompt_cache_miss_tokens at
    the top level of usage. Both are read; absent fields are simply omitted.
    Never raises — accounting must not break a call."""
    try:
        u = getattr(result, "usage", None)
        if u is None:
            return {}
        d = u.model_dump() if hasattr(u, "model_dump") else dict(u)
        out: dict = {}
        if d.get("prompt_tokens") is not None:
            out["input"] = int(d["prompt_tokens"])
        if d.get("completion_tokens") is not None:
            out["output"] = int(d["completion_tokens"])
        hit = d.get("prompt_cache_hit_tokens")
        if hit is None:
            hit = (d.get("prompt_tokens_details") or {}).get("cached_tokens")
        if hit is not None:
            out["cache_read"] = int(hit)
        return out
    except Exception:
        return {}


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
                    "tool_calls": [_tool_call_wire(tc) for tc in m.tool_calls],
                }
            )
        elif m.role == "user" and m.images:
            # Vision: text part plus image_url data-URI part(s).
            content = []
            if m.content:
                content.append({"type": "text", "text": m.content})
            for img in m.images:
                content.append(
                    {"type": "image_url", "image_url": {"url": f"data:{image_media_type(img)};base64,{img}"}}
                )
            out.append({"role": "user", "content": content})
        else:
            out.append({"role": m.role, "content": m.content})
    return out


def _takes_reasoning_effort(model: str) -> bool:
    """Only the reasoning families accept `reasoning_effort`; gpt-4o-class
    models reject the request outright ("Unrecognized request argument")."""
    m = (model or "").lower()
    return m.startswith("gpt-5") or bool(re.match(r"^o\d", m))


# Models to use when the configured one has been retired (the API answers 404).
# OpenAI retires dated names on a schedule; without this the whole provider is
# dead as a backup until someone edits a setting (it was, for a credit outage).
_REPLACEMENTS = ("gpt-5.4-mini", "gpt-4.1-mini", "gpt-4o-mini")
_retired: dict[str, str] = {}          # configured name -> the one that works
_no_effort: set[str] = set()           # models that refuse reasoning_effort (with tools)


def _is_retired(exc: Exception) -> bool:
    return getattr(exc, "status_code", None) == 404 and "model" in str(exc).lower()


def _call_adapting(call, model: str, kwargs: dict):
    """Run ``call(model, kwargs)``, repairing the two refusals that are about
    the model's name or options, not about the request."""
    model = _retired.get(model, model)
    if model in _no_effort and kwargs.get("tools"):
        kwargs = {k: v for k, v in kwargs.items() if k != "reasoning_effort"}
    try:
        return call(model, kwargs)
    except Exception as exc:
        text = str(exc)
        if getattr(exc, "status_code", None) == 400 and "reasoning_effort" in text and "reasoning_effort" in kwargs:
            _no_effort.add(model)
            return call(model, {k: v for k, v in kwargs.items() if k != "reasoning_effort"})
        if not _is_retired(exc):
            raise
        kwargs = {k: v for k, v in kwargs.items() if k != "reasoning_effort"}
        for alt in _REPLACEMENTS:
            if alt == model:
                continue
            try:
                out = call(alt, kwargs)
            except Exception as again:
                if _is_retired(again):
                    continue
                raise
            _retired[model] = alt
            print(f"[openai] {model} has been retired; using {alt} instead (set OPENAI_MODEL)", file=sys.stderr)
            return out
        raise


class OpenAIProvider(ModelProvider):
    def __init__(self, model: str | None = None) -> None:  # noqa: D107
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
        # OPENAI_REASONING_EFFORT=minimal|low|medium|high for reasoning models
        # (gpt-5 family) overrides everything; otherwise the run's own hint
        # (providers/hints.py: 'low' for a foreground quick/standard turn,
        # the API default for deep requests and background work). A model
        # that does not take the parameter (gpt-4o) gets none.
        from . import hints as _hints

        effort = os.environ.get("OPENAI_REASONING_EFFORT", "").strip().lower()
        if effort not in {"minimal", "low", "medium", "high"}:
            effort = (_hints.reasoning_effort.get() or "").strip().lower()
        if effort in {"minimal", "low", "medium", "high"} and _takes_reasoning_effort(self._model):
            kwargs["reasoning_effort"] = effort

        sink = _hints.current_sink()
        if sink is not None:
            return _call_adapting(
                lambda m, kw: stream_chat(self._client, m, openai_messages, kw, sink, _tool_call),
                self._model, kwargs)

        _t = _hints.request_timeout.get()
        if _t:
            kwargs["timeout"] = _t
        result = _call_adapting(
            lambda m, kw: self._client.chat.completions.create(model=m, messages=openai_messages, **kw),
            self._model, kwargs)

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
