import sys
from typing import Callable

from .config import load_provider
from .logging_store import log_exchange
from .providers.base import Message
from .system_prompt import load_system_prompt
from .tools import all_schemas, execute

MAX_TOOL_TURNS = 12


def _status(msg: str) -> None:
    print(f"→ {msg}", file=sys.stderr, flush=True)


def _preview(arguments: dict) -> str:
    parts = []
    for key, value in arguments.items():
        text = str(value)
        if len(text) > 60:
            text = text[:57] + "..."
        parts.append(f"{key}={text}")
    return ", ".join(parts)


def run(
    query: str,
    voice: bool = False,
    on_tool_start: Callable[[str], None] | None = None,
) -> str:
    provider = load_provider()
    provider_name = type(provider).__name__
    messages = [Message(role="user", content=query)]
    system = load_system_prompt(voice=voice)

    for _ in range(MAX_TOOL_TURNS):
        # Re-read each turn: a tool built by create_tool mid-run must appear here.
        tools = all_schemas() or None
        _status(f"thinking ({provider_name})...")
        response = provider.complete(messages, tools=tools, system=system)

        if not response.tool_calls:
            log_exchange(
                provider=provider_name,
                model=response.model,
                query=query,
                response=response.content,
            )
            return response.content

        messages.append(Message(role="assistant", content=response.content, tool_calls=response.tool_calls))
        for call in response.tool_calls:
            _status(f"using tool: {call.name}({_preview(call.arguments)})")
            if on_tool_start:
                on_tool_start(call.name)
            result = execute(call.name, call.arguments)
            _status(f"tool {call.name} done")
            messages.append(Message(role="tool", content=result, tool_call_id=call.id))

    raise RuntimeError(f"exceeded {MAX_TOOL_TURNS} tool-call turns without a final answer")
