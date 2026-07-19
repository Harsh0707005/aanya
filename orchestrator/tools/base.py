from dataclasses import dataclass
from typing import Callable


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict  # JSON schema for the tool's input
    handler: Callable[..., str]

    def schema(self) -> dict:
        """Canonical, provider-agnostic shape. Each adapter converts this to
        its own API's tool format."""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }
