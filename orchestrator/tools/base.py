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
    # Optional group name for tools that are DESIGNED TO BE USED TOGETHER —
    # e.g. every tool mounted from one MCP server (a browser session: navigate,
    # snapshot, click, type, select, upload...). Tool disclosure treats a family
    # as one unit: once any member earns a full parameter schema this turn, the
    # whole family gets one. Real incident: with 76 tools registered, only the
    # 3 most-used browser tools shipped their schemas; the other 5 the task
    # needed (select_option, wait_for, file_upload, type, evaluate) were sent
    # with EMPTY parameter lists, and every one of the 15 guessed-parameter
    # errors in that run was on exactly those tools. Declared per tool, like
    # parallel_safe, because tools are auto-discovered/machine-generated and
    # the core cannot know their names.
    family: str | None = None

    def schema(self) -> dict:
        """Canonical, provider-agnostic shape. Each adapter converts this to
        its own API's tool format."""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }
