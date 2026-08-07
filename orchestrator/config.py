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

# Providers known to accept image content via Message.images.
_VISION_CAPABLE = frozenset({"openai", "claude"})


def load_provider() -> ModelProvider:
    name = os.environ.get("MODEL_PROVIDER", "claude").lower()
    try:
        provider_cls = _PROVIDERS[name]
    except KeyError:
        raise RuntimeError(
            f"Unknown MODEL_PROVIDER '{name}'. Available: {', '.join(_PROVIDERS)}"
        )
    return provider_cls()


def load_vision_provider() -> ModelProvider:
    """Provider for screenshot / image Q&A — may differ from MODEL_PROVIDER.

    Selection (VISION_PROVIDER / VISION_MODEL are optional overrides):
      1. VISION_PROVIDER if set (openai|claude|deepseek)
      2. Else MODEL_PROVIDER when it is vision-capable (openai|claude)
      3. Else openai if OPENAI_API_KEY is set, else claude if ANTHROPIC_API_KEY
         is set, else fall back to MODEL_PROVIDER (will error clearly if that
         backend rejects images)
    Model: VISION_MODEL if set, else the selected provider's own *_MODEL env.
    """
    explicit = (os.environ.get("VISION_PROVIDER") or "").strip().lower()
    main = os.environ.get("MODEL_PROVIDER", "claude").lower()

    if explicit:
        name = explicit
    elif main in _VISION_CAPABLE:
        name = main
    elif os.environ.get("OPENAI_API_KEY"):
        name = "openai"
    elif os.environ.get("ANTHROPIC_API_KEY"):
        name = "claude"
    else:
        name = main

    try:
        provider_cls = _PROVIDERS[name]
    except KeyError:
        raise RuntimeError(
            f"Unknown vision provider '{name}'. "
            f"Set VISION_PROVIDER to one of: {', '.join(_PROVIDERS)}"
        )

    model = (os.environ.get("VISION_MODEL") or "").strip() or None
    return provider_cls(model=model)
