from dataclasses import dataclass
from typing import Callable


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict  # JSON schema for the tool's input
    handler: Callable[..., str]
    # Whether several calls to this tool (or a batch containing it) may execute
    # CONCURRENTLY. core.run runs the tool calls from one model response in
    # parallel, since they're independent by construction; a tool sets this
    # False to opt out and force that whole batch back to sequential.
    #
    # Set False when concurrent execution could corrupt something — a tool that
    # spawns a long autonomous agent mutating the workspace, does a
    # read-modify-write on shared state (read current values, then write back),
    # or drives a single exclusive resource (an interactive prompt, the screen).
    # Leave True for ordinary independent calls — fetching over HTTP, reading
    # files, querying an API — which is the common case and the whole point.
    # Declared per tool rather than listed in core.py deliberately: tools are
    # auto-discovered and can be machine-generated at runtime, so the core
    # cannot know their names in advance.
    parallel_safe: bool = True

    def schema(self) -> dict:
        """Canonical, provider-agnostic shape. Each adapter converts this to
        its own API's tool format."""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }
