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
        system: str | None = None,
    ) -> Response:
        ...
