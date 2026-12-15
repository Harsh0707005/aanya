from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict
    # Set ONLY when the provider returned arguments that could not be parsed,
    # holding the raw text it sent. Providers must never raise on malformed
    # arguments: a single bad tool call is the model's mistake and it can fix
    # it if told, whereas raising kills the entire task. Observed exactly that
    # — a worker died outright with "Extra data: line 1 column 946", which
    # named neither the tool nor the problem.
    raw_arguments: str | None = None
    # The exact provider-returned representation of this tool call, if the
    # adapter chose to keep it — lets a NEXT turn round-trip provider-specific
    # extensions (fields the canonical id/name/arguments shape has no place
    # for) back into the request untouched, without every provider needing
    # bespoke handling for whatever the other one invented. Concretely: Gemini
    # attaches an opaque `extra_content.google.thought_signature` to each tool
    # call when the model used internal reasoning to decide on it, and REJECTS
    # the next request with a 400 if that signature isn't echoed back exactly
    # when replaying the assistant's own prior tool-call message. None for any
    # adapter that doesn't populate it (e.g. Claude, which has its own message
    # shape entirely) — never required, just preserved when available.
    raw: dict | None = None


@dataclass
class Message:
    role: str  # "user" | "assistant" | "tool"
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)  # set on assistant messages that invoked tools
    tool_call_id: str | None = None  # set on "tool" messages, references the ToolCall.id being answered
    # Base64-encoded PNG images attached to a "user" message (e.g. a screenshot).
    # Each provider adapter translates these into its own vision-content format.
    # Requires the configured model to support image input.
    images: list[str] = field(default_factory=list)


def image_media_type(b64: str) -> str:
    """MIME type of a base64 image, sniffed from its magic bytes. Messages
    carry PNGs by default; the screen-snip path may send JPEG."""
    head = (b64 or "")[:8]
    if head.startswith("/9j/"):
        return "image/jpeg"
    if head.startswith("UklGR"):
        return "image/webp"
    return "image/png"


@dataclass
class Response:
    content: str
    model: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    raw: dict = field(default_factory=dict)
    # Normalized token accounting for this one call, when the provider
    # reports it: {input, output, cache_read, cache_write} (ints). Lets
    # core sum a run's cost and show how much of the prompt actually hit
    # the provider's cache — the thing the prompt layout is tuned for.
    usage: dict = field(default_factory=dict)


class ModelProvider(ABC):
    """Fixed interface every model backend must satisfy.

    The orchestrator core only ever talks to this interface, never to a
    specific provider's SDK types directly.
    """

    def __init_subclass__(cls, **kwargs):
        """Every adapter's ``complete`` is counted, whoever calls it. Done
        here so a new adapter, or a new helper that calls a model, is metered
        without remembering to (see orchestrator/metering.py)."""
        super().__init_subclass__(**kwargs)
        own = cls.__dict__.get("complete")
        if own is None or getattr(own, "_metered", False):
            return

        def complete(self, *args, **kw):
            response = own(self, *args, **kw)
            try:
                from .. import metering

                name = metering.provider_key(self)
                metering.record_call(name, getattr(response, "model", "") or "", getattr(response, "usage", None),
                                     input_includes_cached=name != "claude")
            except Exception:
                pass
            return response

        complete._metered = True
        complete.__doc__ = own.__doc__
        cls.complete = complete

    @abstractmethod
    def complete(
        self,
        messages: list[Message],
        tools: list[dict] | None = None,
        system: str | None = None,
    ) -> Response:
        ...
