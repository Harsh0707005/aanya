from .config import load_provider
from .logging_store import log_exchange
from .providers.base import Message


def run(query: str) -> str:
    provider = load_provider()
    messages = [Message(role="user", content=query)]
    response = provider.complete(messages)

    log_exchange(
        provider=type(provider).__name__,
        model=response.model,
        query=query,
        response=response.content,
    )

    return response.content
