from .config import load_provider
from .logging_store import log_exchange
from .providers.base import Message
from .tools import all_schemas, execute

MAX_TOOL_TURNS = 8


def run(query: str) -> str:
    provider = load_provider()
    messages = [Message(role="user", content=query)]
    tools = all_schemas() or None

    for _ in range(MAX_TOOL_TURNS):
        response = provider.complete(messages, tools=tools)

        if not response.tool_calls:
            log_exchange(
                provider=type(provider).__name__,
                model=response.model,
                query=query,
                response=response.content,
            )
            return response.content

        messages.append(Message(role="assistant", content=response.content, tool_calls=response.tool_calls))
        for call in response.tool_calls:
            result = execute(call.name, call.arguments)
            messages.append(Message(role="tool", content=result, tool_call_id=call.id))

    raise RuntimeError(f"exceeded {MAX_TOOL_TURNS} tool-call turns without a final answer")
