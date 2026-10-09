"""Screen-snip fast path: one screenshot + one vision call, nothing else.

When the user says "aanya, what is this / what does this mean" while pointing
at the screen, the desktop sends ONE annotated screenshot (``screen_snip`` on
the /ask body, see docs/screen-context-brain.md "Snip mode") instead of a
text-extraction card. The brain answers it with a single tool-less vision
call: no OCR, no accessibility text, no agent loop, no memory retrieval, no
two-pass need_frames exchange.

Safety: the image is held in memory only, goes only to the configured vision
provider, and is never logged or persisted (the exchange row stores the
question and the answer text, not the pixels).

Anything that goes wrong (no vision provider, error, timeout, invalid snip)
returns None / an outcome with ``answer=None`` so the caller falls through to
the normal agent path unchanged.
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import sys
import time
from dataclasses import dataclass

from .providers.base import Message

SNIP_KIND = "screen_snip"
SNIP_VERSION = 1
MODES = ("crop", "full", "full+crop")
ANNOTATIONS = ("trail", "box", "trail+box", "none")
MAX_IMAGE_BYTES = 4 * 1024 * 1024
SIGNAL_ANSWERED = "snip_answered"
SIGNAL_ESCALATED = "snip_escalated"
ESCALATE = "ESCALATE"

_DEFAULT_TIMEOUT_S = 8.0

# A request to DO something (not to understand what is on screen) belongs to
# the full agent. The vision call is then used only to describe the spot.
_ACTION_RE = re.compile(
    r"\b(send|email|e-mail|message|text|reply|forward|share|post|tweet|book|buy|order|purchase|"
    r"pay|schedule|remind|set|create|add|delete|remove|install|uninstall|deploy|run|open|launch|"
    r"click|fill|submit|download|upload|save|move|rename|turn on|turn off|call|dial|search for|"
    r"look up|find me|go to|navigate)\b",
    re.I,
)
_UNDERSTAND_RE = re.compile(
    r"\b(what|what's|whats|why|how|who|which|explain|read|translate|mean|meaning|says?|summari[sz]e|"
    r"describe|tell me|is this|does this)\b",
    re.I,
)


@dataclass
class SnipOutcome:
    """Mirrors the attributes server.py reads off a screen-context outcome."""

    augmented_text: str
    signal: str | None = None
    candidates: list[dict] | None = None
    exclude_tools: set[str] | None = None
    # The finished answer when the snip alone answered the question; None
    # means "run the normal agent with augmented_text".
    answer: str | None = None
    ms: dict | None = None


def enabled() -> bool:
    return (os.environ.get("AANYA_SCREEN_MODE", "snip") or "snip").strip().lower() != "card"


def validate(snip) -> dict | None:
    """The snip when it is well-formed, else None (ignored like an invalid
    card). Checks shape and size only; the bytes are never decoded to pixels
    here."""
    if not isinstance(snip, dict):
        return None
    if snip.get("v") != SNIP_VERSION or snip.get("kind") != SNIP_KIND:
        return None
    if snip.get("mode") not in MODES:
        return None
    if snip.get("annotation") not in ANNOTATIONS:
        return None
    mime = snip.get("mime")
    if mime not in ("image/png", "image/jpeg"):
        return None
    data = snip.get("image_b64")
    if not isinstance(data, str) or not data or len(data) > (MAX_IMAGE_BYTES * 4) // 3 + 8:
        return None
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(raw) > MAX_IMAGE_BYTES:
        return None
    magic_png = raw.startswith(b"\x89PNG")
    magic_jpg = raw.startswith(b"\xff\xd8")
    if (mime == "image/png" and not magic_png) or (mime == "image/jpeg" and not magic_jpg):
        return None
    return snip


def annotation_sentence(snip: dict) -> str:
    """One sentence telling the model what the marks on the image mean."""
    ann = snip.get("annotation")
    mode = snip.get("mode")
    parts: list[str] = []
    if ann in ("trail", "trail+box"):
        parts.append(
            "A coloured line on the image is the path the user's mouse cursor travelled "
            "(blue before they started speaking, amber while speaking); it is thicker "
            "where the cursor lingered, so the thick part is what they are pointing at"
        )
    if ann in ("box", "trail+box"):
        parts.append("A translucent box marks the area the cursor covered, which is what they mean")
    if not parts:
        parts.append("There are no marks on the image")
    if mode == "crop":
        parts.append("the image is a close-up crop around that spot, not the whole screen")
    elif mode == "full+crop":
        parts.append("the first image is the whole screen and the second is a close-up crop of the marked spot")
    return "; ".join(parts) + "."


_SYSTEM = (
    "The user is talking to a voice assistant while pointing at their Mac screen. "
    "You get a screenshot and their question; the answer is spoken aloud. "
    "Answer the question about the marked spot directly, in plain spoken sentences with no "
    "markdown, no lists and no preamble. Be short and concise, because the answer is spoken exactly as you write it: lead with the answer in 1 to 3 short sentences, and use at most about 5 short sentences for something that genuinely needs explaining. Never speak a long paragraph or a one-word label; if there is more worth saying, give the headline and let them ask for more. "
    "Read text exactly as shown rather than autocorrecting it. "
    "The question is a speech transcript: if they correct themselves ('sorry, not that', 'I mean', 'no wait'), "
    "answer only the corrected version. "
    "Answer ONLY from what is visible in the image. If the image does not show what they ask "
    "about, or answering needs anything not on screen (checking a website, an account or an app, "
    "current or live data, something they taught or told the assistant before), do not say it is "
    "not shown: reply exactly `ESCALATE: ` followed by one sentence describing what is on screen, "
    "and the full assistant will handle it. "
    "If they want something DONE (send, open, book, change, search, run) rather than explained, "
    "also reply `ESCALATE: ` with that one sentence."
)
_DESCRIBE_SYSTEM = (
    "The user is talking to a voice assistant while pointing at their Mac screen. "
    "Do not answer or act. Reply exactly `ESCALATE: ` followed by one or two plain sentences "
    "describing what is at the marked spot, reading any text exactly as shown."
)


def build_system(snip: dict, describe_only: bool = False) -> str:
    return f"{_DESCRIBE_SYSTEM if describe_only else _SYSTEM} {annotation_sentence(snip)}"


def _is_action_request(question: str) -> bool:
    q = question or ""
    return bool(_ACTION_RE.search(q)) and not _UNDERSTAND_RE.search(q)


def _timeout_s() -> float:
    try:
        return float(os.environ.get("AANYA_SNIP_TIMEOUT_S", _DEFAULT_TIMEOUT_S))
    except ValueError:
        return _DEFAULT_TIMEOUT_S


# Benchmarked on 12 screens (gpt-4.1-mini: median 1.2 s, ~$0.0009/call, target
# identified 12/12, quality 1.71/2) vs the vision default this used to resolve to
# (a gpt-5 reasoning model: 4-8 s, one 8 s timeout). Fallback: xAI's
# non-reasoning model (1.25 s median, same quality, ~2x cost). Reasoning models
# of either vendor took 3-19 s — too slow for a spoken answer.
_DEFAULT_SNIP_MODELS = (
    ("openai", "gpt-4.1-mini", "OPENAI_API_KEY"),
    ("grok", "grok-4.20-0309-non-reasoning", "GROK_API_KEY"),
)


def _default_pair() -> tuple[str, str] | None:
    for provider, model, key_env in _DEFAULT_SNIP_MODELS:
        if (os.environ.get(key_env) or "").strip():
            return provider, model
    return None


def _load_provider(skip: tuple[str, ...] = ()):
    from . import config

    prev = (os.environ.get("VISION_PROVIDER"), os.environ.get("VISION_MODEL"))
    over_p = (os.environ.get("AANYA_SNIP_PROVIDER") or "").strip()
    over_m = (os.environ.get("AANYA_SNIP_MODEL") or "").strip()
    if not (over_p or over_m):
        # No explicit override: the benchmarked fast model if its key exists,
        # else whatever vision provider the install already uses.
        for provider, model, key_env in _DEFAULT_SNIP_MODELS:
            if provider in skip or not (os.environ.get(key_env) or "").strip():
                continue
            over_p, over_m = provider, model
            break
    if not (over_p or over_m):
        return config.load_vision_provider()
    # Per-call override without leaking into other vision callers.
    try:
        if over_p:
            os.environ["VISION_PROVIDER"] = over_p
        if over_m:
            os.environ["VISION_MODEL"] = over_m
        return config.load_vision_provider()
    finally:
        for key, old in zip(("VISION_PROVIDER", "VISION_MODEL"), prev):
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


def _recent_text_turns(limit: int = 2) -> list[Message]:
    try:
        from .memory import history

        turns = history.recent_turns()
    except Exception:
        return []
    out = [Message(role=t.role, content=t.content) for t in turns if t.role in ("user", "assistant") and t.content]
    return out[-limit:]


def _call(provider, messages: list[Message], system: str):
    """One tool-less completion bounded by the snip timeout."""
    import concurrent.futures as cf

    pool = cf.ThreadPoolExecutor(max_workers=1)
    try:
        fut = pool.submit(provider.complete, messages, None, system)
        return fut.result(timeout=_timeout_s())
    finally:
        pool.shutdown(wait=False)


def handle(question: str, snip: dict, conversation_id: str | None = None) -> SnipOutcome:
    """Answer with one vision call, or return an outcome whose ``answer`` is
    None so the caller runs the normal agent on ``augmented_text``."""
    t0 = time.monotonic()
    fallthrough = SnipOutcome(augmented_text=question)
    try:
        provider = _load_provider()
    except Exception as exc:
        print(f"[screen_snip] no vision provider: {exc}", file=sys.stderr, flush=True)
        return fallthrough

    describe_only = _is_action_request(question)
    context = []
    app = str(snip.get("app") or "").strip()
    title = str(snip.get("window_title") or "").strip()
    if app:
        context.append(f"App: {app}")
    if title:
        context.append(f"Window: {title[:200]}")
    user_text = question.strip()
    if context:
        user_text += "\n\n(" + "; ".join(context) + ")"
    images = [snip["image_b64"]]
    extra = snip.get("crop_b64")
    if isinstance(extra, str) and extra and snip.get("mode") == "full+crop":
        images.append(extra)
    messages = _recent_text_turns(2) + [Message(role="user", content=user_text, images=images)]

    t_call = time.monotonic()
    try:
        response = _call(provider, messages, build_system(snip, describe_only))
    except Exception as exc:
        print(f"[screen_snip] vision call failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        # One retry on the other benchmarked fast model (only when no explicit
        # override pinned this to a single provider).
        response = None
        if not ((os.environ.get("AANYA_SNIP_PROVIDER") or "").strip() or (os.environ.get("AANYA_SNIP_MODEL") or "").strip()):
            try:
                first = type(provider).__name__.replace("Provider", "").lower()
                alt = _load_provider(skip=(first,))
                if type(alt).__name__ != type(provider).__name__:
                    provider = alt
                    response = _call(provider, messages, build_system(snip, describe_only))
            except Exception as exc2:
                print(f"[screen_snip] fallback vision call failed: {type(exc2).__name__}: {exc2}",
                      file=sys.stderr, flush=True)
                response = None
        if response is None:
            return fallthrough
    call_ms = int((time.monotonic() - t_call) * 1000)
    text = (response.content or "").strip()
    if not text:
        return fallthrough

    usage = response.usage or {}
    ms = {"model": call_ms, "total": int((time.monotonic() - t0) * 1000)}
    provider_name = type(provider).__name__.replace("Provider", "").lower()
    escalated = text.upper().startswith(ESCALATE)
    print(
        f"[screen_snip] {'escalated' if escalated else 'answered'} {provider_name}/{response.model} {call_ms}ms "
        f"mode={snip.get('mode')} ann={snip.get('annotation')} in={usage.get('input', 0)} out={usage.get('output', 0)}",
        file=sys.stderr,
        flush=True,
    )

    from . import stage_log

    stage_log.emit("screen snip handed to the full agent" if escalated else "screen snip answered",
                   f"{provider_name}/{response.model} · {snip.get('mode')} crop, "
                   f"{snip.get('annotation')} marks · {usage.get('input', 0)} in / {usage.get('output', 0)} out",
                   call_ms)
    if escalated:
        desc = text[len(ESCALATE):].lstrip(" :\n").strip()
        augmented = question
        if desc:
            augmented = f"{question}\n\n[What the user is pointing at on screen: {desc}]"
        return SnipOutcome(augmented_text=augmented, signal=SIGNAL_ESCALATED, ms=ms)

    _record(provider_name, response, question, text, conversation_id, usage)
    return SnipOutcome(augmented_text=question, signal=SIGNAL_ANSWERED, answer=text, ms=ms)


def _record(provider_name, response, question, answer, conversation_id, usage) -> None:
    """Log the exchange (text only, never pixels) and charge the quota."""
    try:
        from .logging_store import log_exchange

        log_exchange(
            provider=provider_name,
            model=response.model,
            query=question,
            response=answer,
            actions=None,
            source="api",
            conversation_id=conversation_id,
        )
    except Exception:
        pass
    try:
        from . import quota

        quota.record({
            "calls": 1,
            "input": int(usage.get("input") or 0),
            "output": int(usage.get("output") or 0),
            "cache_read": int(usage.get("cache_read") or 0),
        })
    except Exception:
        pass
