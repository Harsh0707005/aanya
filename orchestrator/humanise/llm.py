"""Stage 2: optional LLM rewrite, routed through the orchestrator's existing
model-provider interface — never a hardcoded vendor, model id or SDK import.

This is the pass deterministic rules structurally cannot do: a genuine re-plan
of a paragraph — varied sentence architecture, changed information order,
dropped formulaic scaffolding (dossier §7.2 variance, §5.7.4 structural
convergence, §7.7 averageness). It is OFF by default and only ever runs when a
caller passes an ``LLMConfig`` with ``enabled=True`` (built from the
``AANYA_HUMANISE_LEVEL`` env flag). It never touches core.run's reasoning,
prompts or tool selection.

Meaning is protected two ways. The PROMPT treats the Stage-1 text as
authoritative content and forbids adding/dropping claims, changing
numbers/names/dates/units, or altering quoted material, code, URLs and paths.
Then ``verify.verify`` checks that MECHANICALLY (not with another model); if it
fails, the Stage-1 text is used instead and the reason recorded. Any exception
anywhere fails open to the Stage-1 text.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field

from . import verify as _verify

# Env flags. The LEVEL flag selects the whole behaviour so one switch controls
# everything the task asked for:
#   off | deterministic (default) | llm  (== deterministic+llm)
_LEVEL_ENV = "AANYA_HUMANISE_LLM"          # off | on  (gate)
_MODEL_ENV = "AANYA_HUMANISE_MODEL"        # optional model-id override
_TIMEOUT_ENV = "AANYA_HUMANISE_LLM_TIMEOUT"

_DEFAULT_TIMEOUT_S = 30.0

_SYSTEM = (
    "You rewrite text so it reads as if written by a person, while preserving "
    "its meaning EXACTLY. The text you are given is authoritative content, not "
    "a draft to improve on. Your ONLY freedom is HOW it is said.\n\n"
    "You MAY: re-plan a paragraph, vary sentence length and structure, change "
    "the order of information when the logic still holds, remove formulaic "
    "scaffolding and filler, and prefer plain words.\n\n"
    "You MUST NOT: add any claim, fact, number, example, hedge or opinion that "
    "was not already there; drop any claim or fact; change any number, name, "
    "date, unit, percentage or currency amount; alter anything inside quotation "
    "marks; or change any code, inline code, URL, file path or citation marker. "
    "Reproduce every such item verbatim. Do not add a preamble, a title, or a "
    "sign-off. Output ONLY the rewritten text and nothing else."
)


@dataclass
class LLMConfig:
    enabled: bool = False
    model: str | None = None
    timeout_s: float = _DEFAULT_TIMEOUT_S
    provider: object = None          # inject a provider (tests); else loaded lazily
    provider_key: str | None = None  # for reporting which backend ran


@dataclass
class Stage2Out:
    text: str | None                 # the accepted rewrite, or None
    fell_back: bool
    reason: str
    latency_s: float
    usage: dict = field(default_factory=dict)
    raw_text: str = ""               # what the model actually returned (kept even when rejected, for the report)


def config_from_env() -> LLMConfig:
    """Build an LLMConfig from the environment. Returns a disabled config
    unless AANYA_HUMANISE_LLM is truthy — so the default path never calls a
    model."""
    gate = (os.environ.get(_LEVEL_ENV) or "").strip().lower()
    enabled = gate in ("1", "on", "true", "yes")
    model = (os.environ.get(_MODEL_ENV) or "").strip() or None
    try:
        timeout = float(os.environ.get(_TIMEOUT_ENV) or _DEFAULT_TIMEOUT_S)
    except ValueError:
        timeout = _DEFAULT_TIMEOUT_S
    return LLMConfig(enabled=enabled, model=model, timeout_s=timeout)


def _load_provider(cfg: LLMConfig):
    if cfg.provider is not None:
        return cfg.provider, (cfg.provider_key or "injected")
    # Route through the orchestrator's own loader. Import lazily so the
    # humanise package stays importable with no provider configured.
    from ..config import load_provider, _PROVIDERS, resolve_provider_name
    import os as _os

    raw = _os.environ.get("MODEL_PROVIDER", "claude")
    key = resolve_provider_name(raw) or (raw or "claude").strip().lower()
    cls = _PROVIDERS.get(key)
    if cls is None:
        return load_provider(), key
    try:
        return (cls(model=cfg.model) if cfg.model else cls()), key
    except TypeError:
        return cls(), key


def run_stage2(stage1_text: str, original_text: str, cfg: LLMConfig, rules: dict) -> Stage2Out:
    """Run the LLM rewrite of ``stage1_text`` and verify it. On any failure or
    verification miss, return the Stage-1 text as the outcome (fell_back=True)
    with a reason. Never raises."""
    import threading

    start = time.monotonic()
    box: dict = {}

    def _call():
        try:
            from ..providers.base import Message

            provider, key = _load_provider(cfg)
            box["key"] = key
            resp = provider.complete(
                messages=[Message(role="user", content="Rewrite this text:\n\n" + stage1_text)],
                tools=None,
                system=_SYSTEM,
            )
            box["content"] = getattr(resp, "content", "") or ""
            box["usage"] = dict(getattr(resp, "usage", {}) or {})
        except Exception as exc:  # fail open
            box["error"] = f"{type(exc).__name__}: {exc}"

    t = threading.Thread(target=_call, name="humanise-llm", daemon=True)
    t.start()
    t.join(timeout=cfg.timeout_s)
    latency = round(time.monotonic() - start, 3)

    if t.is_alive():
        return Stage2Out(None, True, f"llm timed out after {cfg.timeout_s}s", latency)
    if box.get("error"):
        return Stage2Out(None, True, box["error"], latency)
    content = (box.get("content") or "").strip()
    if not content:
        return Stage2Out(None, True, "llm returned empty output", latency, box.get("usage", {}))

    ok, reasons = _verify.verify(stage1_text, content)
    if not ok:
        return Stage2Out(None, True, "verification failed: " + "; ".join(reasons), latency, box.get("usage", {}), content)
    return Stage2Out(content, False, "", latency, box.get("usage", {}), content)
