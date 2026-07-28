import os

from .providers.base import ModelProvider
from .providers.claude_provider import ClaudeProvider
from .providers.deepseek_provider import DeepSeekProvider
from .providers.openai_provider import OpenAIProvider

_PROVIDERS = {
    "claude": ClaudeProvider,
    "openai": OpenAIProvider,
    "deepseek": DeepSeekProvider,
}


def load_provider() -> ModelProvider:
    name = os.environ.get("MODEL_PROVIDER", "claude").lower()
    try:
        provider_cls = _PROVIDERS[name]
    except KeyError:
        raise RuntimeError(
            f"Unknown MODEL_PROVIDER '{name}'. Available: {', '.join(_PROVIDERS)}"
        )
    return provider_cls()
