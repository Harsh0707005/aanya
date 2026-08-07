from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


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


@dataclass
class Response:
    content: str
    model: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    raw: dict = field(default_factory=dict)


class ModelProvider(ABC):
    """Fixed interface every model backend must satisfy.

    The orchestrator core only ever talks to this interface, never to a
    specific provider's SDK types directly.
    """

    @abstractmethod
    def complete(
        self,
        messages: list[Message],
        tools: list[dict] | None = None,
        system: str | list[str] | None = None,
    ) -> Response:
        """`system` may be a single string, or a list of SEGMENTS ordered
        most-stable-first.

        The segment form exists because the system prompt is part fixed (the
        prompt files, identical on every call) and part per-query (retrieved
        memories). Providers that cache a prompt prefix need to know where the
        fixed part ends: caching across the boundary means a miss on every
        query, which on some APIs costs MORE than not caching at all. Adapters
        that don't cache explicitly simply join the segments, so the model sees
        exactly the same text either way.
        """
        ...
