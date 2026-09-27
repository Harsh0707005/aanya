"""Spoken form of an answer that is already written in full.

One plain provider completion. No tools, no agent loop, no task, no
conversation write. The caller speaks the string this returns; the text the
user reads stays the original answer.

A failure, a timeout, or an empty completion returns None. Callers fall back
to the text they already have. This function never raises.
"""

from __future__ import annotations

import os
import threading

from .providers.base import Message

# Optional. Unset is normal: the configured provider's own cheap model is
# used when we know one, otherwise that provider's default. Never required.
_MODEL_ENV = "AANYA_SPOKEN_MODEL"

# Small models the adapters already accept via Provider(model=...). Only
# names those adapters document as their cheap/default chat models. A
# provider missing from this map keeps its configured default.
_CHEAP_MODELS = {
    "openai": "gpt-4o-mini",
    "claude": "claude-haiku-4-5",
    "deepseek": "deepseek-chat",
    "gemini": "gemini-2.5-flash",
}

_DEFAULT_TIMEOUT_S = 15.0

_SYSTEM_ANSWER = (
    "You are producing the SPOKEN form of an answer that has ALREADY been "
    "written out in full for the user to read. Say only the part that "
    "actually matters — the direct answer, in one or two plain spoken "
    "sentences. No preamble, no sign-off, no filler (\"On it\", \"Sure\", "
    "\"Here's what I found\"). Never read out markdown, JSON, identifiers, "
    "file paths, URLs, or tool, worker, or task names. If the answer is "
    "just a word or a number, say exactly that and nothing else. If the "
    "full answer's substance is that something ran into a problem, say "
    "plainly what failed. Output only the spoken sentences."
)

_SYSTEM_COMPLETION = (
    _SYSTEM_ANSWER
    + " This is the outcome of work that already finished. Phrase what was "
    "asked and what actually happened, and whether it succeeded, in one or "
    "two plain sentences. Do not narrate steps, tools, workers, or task ids. "
    "Do not end on an acknowledgement."
)

# Same-thread re-entry returns None. The completion itself never calls back
# into this function; the guard is so a future edit cannot loop.
_guard = threading.local()


def spoken_model_name(provider_key: str) -> str | None:
    """Model string to pass into the adapter, or None for the adapter default.

    ``AANYA_SPOKEN_MODEL`` wins when it is set. Otherwise a known cheap model
    for that provider. Never raises when the env var is unset.
    """
    override = (os.environ.get(_MODEL_ENV) or "").strip()
    if override:
        return override
    return _CHEAP_MODELS.get((provider_key or "").strip().lower())


def _system_for(kind: str) -> str:
    if kind == "completion":
        return _SYSTEM_COMPLETION
    return _SYSTEM_ANSWER


def _user_content(full_text: str, kind: str, context: str) -> str:
    parts: list[str] = []
    ctx = (context or "").strip()
    if ctx:
        parts.append(f"What was asked:\n{ctx}")
    parts.append("Full answer already shown to the user:\n" + full_text.strip())
    if kind == "completion":
        parts.append("Speak the outcome only.")
    else:
        parts.append("Speak only the part that answers the question.")
    return "\n\n".join(parts)


def _clean(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1].strip()
    lower = s.lower()
    for label in ("spoken:", "say:", "answer:"):
        if lower.startswith(label):
            s = s[len(label):].strip()
            break
    return s.strip()


def _load_provider():
    from .config import _PROVIDERS, load_provider, resolve_provider_name

    raw = os.environ.get("MODEL_PROVIDER", "claude")
    key = resolve_provider_name(raw) or (raw or "claude").strip().lower()
    cls = _PROVIDERS.get(key)
    model = spoken_model_name(key)
    if cls is None:
        return load_provider()
    try:
        if model:
            return cls(model=model)
        return cls()
    except TypeError:
        # An adapter that cannot take a model keeps its own default.
        return cls()


def _complete(full_text: str, kind: str, context: str) -> str:
    provider = _load_provider()
    response = provider.complete(
        messages=[Message(role="user", content=_user_content(full_text, kind, context))],
        tools=None,
        system=_system_for(kind),
    )
    return _clean(getattr(response, "content", "") or "")


def spoken_summary(
    full_text: str,
    *,
    kind: str = "answer",
    context: str = "",
    timeout_s: float | None = None,
) -> str | None:
    """Short spoken form of ``full_text``, or None if it cannot be produced.

    ``kind`` is ``"answer"`` (immediate reply) or ``"completion"`` (work that
    already finished). ``context`` is optional extra the speaker may use, such
    as what was asked. Nothing is stored. This never calls itself.
    """
    if getattr(_guard, "on", False):
        return None
    text = (full_text or "").strip()
    if not text:
        return None
    kind_n = "completion" if kind == "completion" else "answer"
    limit = _DEFAULT_TIMEOUT_S if timeout_s is None else float(timeout_s)
    if limit <= 0:
        return None

    _guard.on = True
    box: dict = {}

    def run() -> None:
        try:
            box["text"] = _complete(text, kind_n, context or "")
        except Exception as exc:
            box["error"] = exc

    worker = threading.Thread(target=run, name="spoken-summary", daemon=True)
    try:
        worker.start()
        worker.join(timeout=limit)
        if worker.is_alive():
            return None
        if box.get("error") is not None:
            return None
        spoken = box.get("text") or ""
        return spoken or None
    except Exception:
        return None
    finally:
        _guard.on = False
