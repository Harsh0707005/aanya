import json

from . import load_tools
from .base import Tool
from .registry import get_schemas, register


def _get_tool_schema(tool_names: list[str]) -> str:
    load_tools()
    schemas = get_schemas(tool_names)
    found = {s["name"] for s in schemas}
    missing = [n for n in tool_names if n not in found]

    result: dict = {"schemas": schemas}
    if missing:
        result["not_found"] = missing
    return json.dumps(result, indent=2)


register(
    Tool(
        name="get_tool_schema",
        description=(
            "Get the exact parameter schema (argument names, types, which are required) for one or "
            "more tools by name. Some tools are only listed with a short description and no visible "
            "parameters until you call this for them — call it for any tool whose description alone "
            "doesn't tell you exactly what arguments to pass, before you call that tool."
        ),
        parameters={
            "type": "object",
            "properties": {
                "tool_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "One or more tool names to get the full parameter schema for.",
                },
            },
            "required": ["tool_names"],
        },
        handler=_get_tool_schema,
    )
)
