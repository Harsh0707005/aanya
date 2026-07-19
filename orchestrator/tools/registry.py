from .base import Tool

_REGISTRY: dict[str, Tool] = {}


def register(tool: Tool) -> None:
    _REGISTRY[tool.name] = tool


def all_schemas() -> list[dict]:
    return [t.schema() for t in _REGISTRY.values()]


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
