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
