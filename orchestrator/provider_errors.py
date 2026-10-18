"""Telling a model provider's failure apart from aanya's own.

When the model API behind a turn refuses the call (out of credits, bad key,
model gone), the raw SDK error ("Error code: 403 - {'code': 'permission-denied',
...}") used to travel to the app as an ordinary string, and the app guessed
from the "403" in it that the person's sign-in had expired. Here the failure is
classified once, where it happens, and carried as ProviderUnavailable: a
sentence for people plus the provider, the reason and the raw detail.

classify() returns None for anything that is not a provider API failure (a bug
in our own code, a cancelled run), so those are never mistaken for one.
"""

from __future__ import annotations

OUT_OF_CREDITS = "out_of_credits"
AUTH = "auth"
NOT_FOUND = "not_found"
RATE_LIMITED = "rate_limited"
UNAVAILABLE = "unavailable"

_CREDIT_WORDS = (
    "credit", "spending limit", "billing", "insufficient balance", "insufficient_quota",
    "exceeded your current quota", "payment required", "prepayment",
)
_API_MODULES = ("openai", "anthropic", "httpx", "google")

_DISPLAY = {
    "claude": "Claude",
    "openai": "OpenAI",
    "deepseek": "DeepSeek",
    "gemini": "Gemini",
    "grok": "Grok (xAI)",
}

_REASON_TEXT = {
    OUT_OF_CREDITS: "is out of credits or over its spending limit",
    AUTH: "rejected aanya's API key",
    NOT_FOUND: "doesn't have the model aanya asked for",
    RATE_LIMITED: "is rate-limiting aanya right now",
    UNAVAILABLE: "isn't responding right now",
}


def _status(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)
    if not isinstance(status, int):
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return status if isinstance(status, int) else None


def _from_api(exc: BaseException) -> bool:
    return any((c.__module__ or "").split(".")[0] in _API_MODULES for c in type(exc).__mro__)


def classify(exc: BaseException) -> str | None:
    """The reason a provider call failed, or None when it isn't a provider API failure."""
    if isinstance(exc, ProviderUnavailable):
        return exc.reason
    status = _status(exc)
    if status is None and not _from_api(exc):
        return None
    text = str(exc).lower()
    if status == 402 or any(w in text for w in _CREDIT_WORDS):
        return OUT_OF_CREDITS
    if status in (401, 403):
        return AUTH
    if status == 404:
        return NOT_FOUND
    if status == 429:
        return RATE_LIMITED
    if status is None or status in (408, 409, 425) or status >= 500:
        return UNAVAILABLE
    # 400 / 422: the request itself was wrong. Another provider wouldn't fix
    # our own bug, so this stays an ordinary error.
    return None


def display_name(provider_key: str | None) -> str:
    return _DISPLAY.get(provider_key or "", provider_key or "the AI model")


class ProviderUnavailable(RuntimeError):
    """No configured model could answer. user_message is safe to show anyone."""

    def __init__(self, provider: str | None, reason: str, detail: str, tried: list[str] | None = None):
        self.provider = provider
        self.reason = reason
        self.detail = detail
        self.tried = list(tried or ([provider] if provider else []))
        names = ", ".join(display_name(p) for p in self.tried) or display_name(provider)
        what = _REASON_TEXT.get(reason, "couldn't answer")
        if len(self.tried) > 1:
            self.user_message = (
                f"aanya couldn't get an answer: {display_name(provider)} {what}, "
                f"and no other model could take over (tried {names})."
            )
        else:
            self.user_message = f"aanya couldn't get an answer: {display_name(provider)} {what}."
        super().__init__(f"{self.user_message} [{detail}]")
