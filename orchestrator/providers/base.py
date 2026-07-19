from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class Message:
    role: str
    content: str


@dataclass
class Response:
    content: str
    model: str
    raw: dict = field(default_factory=dict)


class ModelProvider(ABC):
    """Fixed interface every model backend must satisfy.

    The orchestrator core only ever talks to this interface, never to a
    specific provider's SDK types directly.
    """

    @abstractmethod
    def complete(self, messages: list[Message], tools: list[dict] | None = None) -> Response:
        ...
