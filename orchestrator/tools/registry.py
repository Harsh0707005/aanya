from .base import Tool

_REGISTRY: dict[str, Tool] = {}


def register(tool: Tool) -> None:
    _REGISTRY[tool.name] = tool


def all_schemas() -> list[dict]:
    return [t.schema() for t in _REGISTRY.values()]


def all_summaries() -> list[dict]:
    """name + description only, no parameters — the lightweight form used
    once the tool count is large enough that sending every full schema on
    every call starts being wasteful. See core.py's tool-disclosure logic."""
    return [{"name": t.name, "description": t.description} for t in _REGISTRY.values()]


def get_schemas(names: list[str]) -> list[dict]:
    """Full schemas for specific tool names. Silently skips names that
    don't exist — callers that care check which of their requested names
    came back."""
    return [_REGISTRY[n].schema() for n in names if n in _REGISTRY]


def registered_names() -> set[str]:
    return set(_REGISTRY)


def execute(name: str, arguments: dict) -> str:
    try:
        tool = _REGISTRY[name]
    except KeyError:
        return f"error: unknown tool '{name}'"
    try:
        return tool.handler(**arguments)
    except Exception as exc:
        return f"error: tool '{name}' failed: {exc}"
