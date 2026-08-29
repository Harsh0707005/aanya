import inspect
import threading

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


def families() -> dict[str, str]:
    """tool name -> family name, for every tool that declared one (see
    Tool.family). Tools without a family are simply absent."""
    return {t.name: t.family for t in _REGISTRY.values() if t.family}


def parallel_safe(name: str) -> bool:
    """Whether `name` may run concurrently with other tool calls (see
    Tool.parallel_safe). An unknown tool is reported safe — execute() will
    return its 'unknown tool' error anyway, and one bad name shouldn't
    serialize an otherwise parallelizable batch."""
    tool = _REGISTRY.get(name)
    return True if tool is None else tool.parallel_safe


def _validate_arguments(name: str, tool: Tool, arguments: dict) -> str | None:
    """Reject a call whose arguments don't match the tool's declared schema,
    returning a corrective error (or None if valid). This is the hard guarantee
    that aanya never runs a tool with GUESSED parameter names: a wrong/unknown
    or missing-required argument never executes — the model is handed the exact
    real parameter list and must call again correctly. Works regardless of
    whether the full schema was disclosed up front or fetched on demand."""
    params = tool.schema().get("parameters") or {}
    props = params.get("properties")
    if props is None:
        return None  # tool declares no parameter schema — nothing to validate
    required = params.get("required") or []
    unknown = [k for k in arguments if k not in props]
    missing = [r for r in required if arguments.get(r) is None]
    if not unknown and not missing:
        return None
    valid = ", ".join(f"{k} (required)" if k in required else k for k in props) or "(no parameters)"
    problems = []
    if unknown:
        problems.append(f"unknown parameter(s): {', '.join(unknown)}")
    if missing:
        problems.append(f"missing required parameter(s): {', '.join(missing)}")
    return (
        f"error: invalid arguments for '{name}' — {'; '.join(problems)}. "
        f"Do NOT guess parameter names. This tool's exact parameters are: {valid}. "
        "If unsure, call get_tool_schema(['" + name + "']) to see the full schema, then call it correctly."
    )


def _accepts_cancel_event(handler) -> bool:
    """Whether `handler` opted into runtime cancellation by declaring a
    `cancel_event` parameter. This is never something the MODEL passes (it's
    not part of the tool's JSON-schema arguments) — it's plumbing execute()
    injects only for handlers that ask for it, so ordinary tools are
    unaffected and no tool names need to be known here."""
    try:
        return "cancel_event" in inspect.signature(handler).parameters
    except (TypeError, ValueError):
        return False


def execute(name: str, arguments: dict, cancel_event: "threading.Event | None" = None) -> str:
    try:
        tool = _REGISTRY[name]
    except KeyError:
        return f"error: unknown tool '{name}'"
    validation_error = _validate_arguments(name, tool, arguments)
    if validation_error is not None:
        return validation_error
    try:
        if cancel_event is not None and _accepts_cancel_event(tool.handler):
            return tool.handler(**arguments, cancel_event=cancel_event)
        return tool.handler(**arguments)
    except Exception as exc:
        return f"error: tool '{name}' failed: {exc}"
