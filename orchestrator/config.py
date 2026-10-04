import os
import re

from .providers.base import ModelProvider
from .providers.claude_provider import ClaudeProvider
from .providers.deepseek_provider import DeepSeekProvider
from .providers.gemini_provider import GeminiProvider
from .providers.grok_provider import GrokProvider
from .providers.openai_provider import OpenAIProvider

_PROVIDERS = {
    "claude": ClaudeProvider,
    "openai": OpenAIProvider,
    "deepseek": DeepSeekProvider,
    "gemini": GeminiProvider,
    "grok": GrokProvider,
}

# Spoken / informal names → registry keys. Registry keys themselves are also
# matchable (see resolve_provider_name), so a brand-new provider added to
# _PROVIDERS works for "ask <name>" without touching this map — aliases are
# only for alternate spellings of existing entries.
_PROVIDER_ALIASES = {
    "claude": "claude",
    "anthropic": "claude",
    "openai": "openai",
    "gpt": "openai",
    "deepseek": "deepseek",
    "gemini": "gemini",
    "google": "gemini",
    "grok": "grok",
    "xai": "grok",
    "x": "grok",
}

# Providers known to accept image content via Message.images.
# grok: confirmed with a real grok-4.7 call on a 32x32 PNG (docs:
# https://docs.x.ai/developers/models/grok-4.7 — modalities "text, image → text").
_VISION_CAPABLE = frozenset({"openai", "claude", "gemini", "grok"})


def resolve_provider_name(token: str) -> str | None:
    """Map an alias or registry key to a canonical _PROVIDERS key, or None."""
    t = (token or "").strip().lower()
    if not t:
        return None
    if t in _PROVIDER_ALIASES:
        return _PROVIDER_ALIASES[t]
    if t in _PROVIDERS:
        return t
    return None


def _provider_name_alternation() -> str:
    """Longest-first alternation of every matchable provider token."""
    names = set(_PROVIDERS) | set(_PROVIDER_ALIASES)
    return "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))


def detect_provider_override(text: str) -> str | None:
    """Return a registry provider key if the user explicitly asked to route
    this turn to a different model, else None.

    Only fires on explicit routing phrases (ask/use/get/… <provider>) — never
    on mere mentions. Does not modify env or any persistent config.
    """
    if not text:
        return None
    alt = _provider_name_alternation()
    # (?!\s*code) keeps "use claude code" / "ask claude code" from stealing
    # the coding-agent request for the Claude *model* provider.
    patterns = [
        rf"\bask\s+(?P<name>{alt})\b(?!\s*code)",
        rf"\buse\s+(?P<name>{alt})\b(?!\s*code)",
        rf"\bget\s+(?P<name>{alt})\s+to\b",
        rf"\b(?P<name>{alt})\s+for\s+this\b",
        rf"\b(?P<name>{alt})\s+answer(?:s)?\s+this\b",
        rf"\brun\s+(?:this\s+)?with\s+(?P<name>{alt})\b",
        rf"\bhave\s+(?P<name>{alt})\s+(?:handle|answer)\b",
    ]
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            return resolve_provider_name(m.group("name"))
    return None


def load_provider(name: str | None = None) -> ModelProvider:
    """Load a ModelProvider.

    With no argument: the process default from MODEL_PROVIDER (unchanged).
    With a name/alias: that provider from the registry, for a one-shot override.
    Never writes env or config.
    """
    if name is None:
        key = os.environ.get("MODEL_PROVIDER", "claude").lower()
    else:
        resolved = resolve_provider_name(name)
        if resolved is None:
            raise RuntimeError(
                f"Unknown provider '{name}'. Available: {', '.join(_PROVIDERS)}"
            )
        key = resolved
    try:
        provider_cls = _PROVIDERS[key]
    except KeyError:
        raise RuntimeError(
            f"Unknown MODEL_PROVIDER '{key}'. Available: {', '.join(_PROVIDERS)}"
        )
    return provider_cls()


def load_vision_provider() -> ModelProvider:
    """Provider for screenshot / image Q&A — may differ from MODEL_PROVIDER.

    Selection (VISION_PROVIDER / VISION_MODEL are optional overrides):
      1. VISION_PROVIDER if set (openai|claude|deepseek|gemini|grok)
      2. Else MODEL_PROVIDER when it is vision-capable (openai|claude|gemini|grok)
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
