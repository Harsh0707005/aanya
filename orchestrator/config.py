import os
import re
import time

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


# Aliases that are ordinary words or other products ("use google to search",
# "post it on x") — they still resolve when named directly, but a sentence that
# merely contains them never switches the model.
_NOT_FOR_ROUTING = frozenset({"google", "x"})

# What may follow the provider's name for the phrase to mean "answer with this
# model": the end of the clause, "for this/that", "instead", "to <verb>", ... A
# following noun ("use Grok web search", "use the Gemini API", "ask Claude
# Code", "use OpenAI's key") means the user is talking ABOUT a product of that
# company, so the turn is not rerouted.
_ROUTE_TAIL = (
    r"(?=\s*(?:$|[.,;:!?)]|for\s+(?:this|that|it|me|now)\b|instead\b|here\b|now\b"
    r"|please\b|to\s+(?!the\b|a\b|an\b|my\b|your\b|its\b)\w+|and\s+(?:tell|answer|reply|say)\b))"
)


def _routing_alternation() -> str:
    names = (set(_PROVIDERS) | set(_PROVIDER_ALIASES)) - _NOT_FOR_ROUTING
    return "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))


def detect_provider_override(text: str) -> str | None:
    """Return a registry provider key if the user explicitly asked to route
    this turn to a different model, else None.

    Only fires on explicit routing phrases ("ask grok", "use gemini for this",
    "answer with claude") where the name stands alone as the model — never on a
    mention, and never when the name is followed by a product word ("use Grok
    web search", "the OpenAI API"). Does not modify env or any persistent config.
    """
    if not text:
        return None
    alt = _routing_alternation()
    name = rf"(?P<name>{alt})\b(?!'s|’s|-)"
    patterns = [
        rf"\b(?:ask|use|try|switch\s+to)\s+{name}{_ROUTE_TAIL}",
        rf"\bask\s+{name}\s+(?:what|how|why|who|when|where|which|whether|if|about|is|are|can|could|should|would|does|do)\b",
        rf"\bget\s+{name}\s+to\s+\w+",
        rf"\b(?:answer|reply|respond|run\s+(?:this\s+)?)\s*(?:this\s+)?(?:with|using|via)\s+{name}{_ROUTE_TAIL}",
        rf"\bhave\s+{name}\s+(?:handle|answer|do)\b",
        rf"^\s*{name}\s*[,:]",
        rf"\b{name}\s+(?:for\s+this|answers?\s+this)\b",
    ]
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            return resolve_provider_name(m.group("name"))
    return None


def provider_key(provider) -> str | None:
    """The registry key of a loaded provider instance (or None for a stand-in)."""
    for key, cls in _PROVIDERS.items():
        if type(provider) is cls:
            return key
    return None


def default_provider_key() -> str:
    return resolve_provider_name(os.environ.get("MODEL_PROVIDER", "claude")) or "claude"


def fallback_providers(exclude: set[str] | frozenset = frozenset()):
    """Configured providers to try when one fails: the default first, then the
    rest in registry order. Unconfigured ones (no API key) are skipped."""
    order = [default_provider_key()] + [k for k in _PROVIDERS if k != default_provider_key()]
    for key in order:
        if key in exclude:
            continue
        try:
            yield key, load_provider(key)
        except Exception:
            continue


# ---------------------------------------------------------------------------
# Model roles: a capable brain where judgment matters, cheap models elsewhere.
#
# "judgment" — planning, managing, the manager turn, background workers,
#   adjudication: use the best capable provider. Order is a preference; the
#   first that is configured AND currently healthy wins.
# "utility" — trivial/internal calls (the reviewer, spoken summaries, the
#   inspectors): use a cheap model.
#
# A provider that refuses a call (out of credits, bad key) is marked unhealthy
# for a short TTL so the resolver stops picking it and self-heals when credits
# return. The per-provider model is overridable; see the AANYA_*_MODEL_* envs
# below and in .env.example.

_API_KEY_ENV = {
    "claude": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "grok": "GROK_API_KEY",
}

_DEFAULT_JUDGMENT_ORDER = ["claude", "deepseek", "openai", "gemini"]
_DEFAULT_UTILITY_ORDER = ["deepseek", "openai", "gemini", "claude"]

# Capable model per provider for judgment work (None = the adapter's own
# default, i.e. its *_MODEL env). When Claude has no credits the foreground
# falls to DeepSeek (the brain it ran on for months) before OpenAI, so an
# out-of-credits Claude restores the familiar behaviour instead of gpt-5.
_JUDGMENT_MODELS = {
    "claude": ("AANYA_JUDGMENT_MODEL_CLAUDE", "claude-sonnet-4-5"),
    "openai": ("AANYA_JUDGMENT_MODEL_OPENAI", None),  # OPENAI_MODEL is already a capable gpt-5
    "deepseek": ("AANYA_JUDGMENT_MODEL_DEEPSEEK", None),
    "gemini": ("AANYA_JUDGMENT_MODEL_GEMINI", None),
}
# Cheap model per provider for utility work.
_UTILITY_MODELS = {
    "deepseek": ("AANYA_UTILITY_MODEL_DEEPSEEK", "deepseek-v4-flash"),
    "openai": ("AANYA_UTILITY_MODEL_OPENAI", "gpt-5.4-mini"),
    "gemini": ("AANYA_UTILITY_MODEL_GEMINI", None),  # GEMINI_MODEL is already a flash
    "claude": ("AANYA_UTILITY_MODEL_CLAUDE", "claude-haiku-4-5-20251001"),
}

_UNHEALTHY_TTL = 600  # seconds a refusing provider is skipped before re-trying it
_unhealthy: dict[str, float] = {}


def mark_provider_unhealthy(key: str | None, ttl: float = _UNHEALTHY_TTL) -> None:
    """Skip this provider in role selection for a while (it refused a call)."""
    if key:
        _unhealthy[key] = time.time() + ttl


def _is_healthy(key: str) -> bool:
    return _unhealthy.get(key, 0.0) <= time.time()


def _has_api_key(key: str) -> bool:
    env = _API_KEY_ENV.get(key)
    return bool(env and os.environ.get(env, "").strip())


def _role_order(role: str) -> list[str]:
    env = os.environ.get(
        "AANYA_JUDGMENT_ORDER" if role == "judgment" else "AANYA_UTILITY_ORDER", ""
    ).strip()
    if env:
        order = [resolve_provider_name(p) for p in re.split(r"[,\s]+", env)]
        order = [p for p in order if p]
        if order:
            return order
    return _DEFAULT_JUDGMENT_ORDER if role == "judgment" else _DEFAULT_UTILITY_ORDER


def _role_model(role: str, key: str) -> str | None:
    env_name, default = (_JUDGMENT_MODELS if role == "judgment" else _UTILITY_MODELS).get(
        key, (None, None)
    )
    if env_name and (v := os.environ.get(env_name, "").strip()):
        return v
    return default


def _instantiate(key: str, model: str | None) -> ModelProvider:
    cls = _PROVIDERS[key]
    if not model:
        return cls()
    try:
        return cls(model=model)
    except TypeError:  # an adapter that can't take a model keeps its default
        return cls()


def role_candidates(role: str, exclude: set[str] | frozenset = frozenset()):
    """Yield (key, provider) for a role, best first, skipping providers that
    are excluded, have no API key, or are currently marked unhealthy."""
    for key in _role_order(role):
        if key in exclude or key not in _PROVIDERS or not _has_api_key(key) or not _is_healthy(key):
            continue
        try:
            yield key, _instantiate(key, _role_model(role, key))
        except Exception:
            continue


def provider_for_role(role: str) -> ModelProvider:
    """The best configured, healthy provider for ``role`` ('judgment' or
    'utility'). Falls back to the process default (MODEL_PROVIDER) if nothing in
    the role order is usable — so this never leaves the caller without a model."""
    # A test (or caller) that replaced load_provider is using the established
    # seam for stubbing the model — honour it instead of resolving a real one.
    if load_provider is not _ORIGINAL_LOAD_PROVIDER:
        return load_provider()
    for _key, provider in role_candidates(role):
        return provider
    return load_provider()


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


# Captured after load_provider is defined so provider_for_role can tell when a
# test has replaced it (the model-stubbing seam) and defer to that stub.
_ORIGINAL_LOAD_PROVIDER = load_provider
