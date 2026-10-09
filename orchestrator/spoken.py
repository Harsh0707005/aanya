"""Spoken form of an answer that is already written in full.

One plain provider completion. No tools, no agent loop, no task, no
conversation write. The caller speaks the string this returns; the text the
user reads stays the original answer.

A failure, a timeout, or an empty completion returns None. Callers fall back
to the text they already have. This function never raises.
"""

from __future__ import annotations

import os
import re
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

# One completion produces BOTH forms — the spoken sentences TTS says, and a
# tiny glanceable label for a small on-screen indicator (the desktop notch;
# see desktop/lib/notch-copy.js) — so callers never pay for a second provider
# round trip just to get a display string alongside the spoken one.
_SYSTEM_ANSWER = (
    "You are producing two short forms of an answer that has ALREADY been "
    "written out in full for the user to read. Output EXACTLY two lines, in "
    "this format, and nothing else:\n"
    "SPOKEN: <the spoken form, on ONE line>\n"
    "DISPLAY: <at most 4 words, at most 20 characters, no trailing "
    "punctuation, no ellipsis>\n\n"
    "For SPOKEN: say the answer aloud the way a person would, with the length "
    "the content and the question call for. Do not compress by default: if the "
    "full answer is brief, say it briefly; if it carries real substance the "
    "user asked to understand, keep that substance and its order as flowing "
    "plain prose instead of boiling it down to a gist. Only drop what cannot "
    "be said aloud (markup, tables, code, "
    "identifiers). No preamble, no "
    "sign-off, no filler (\"On it\", \"Sure\", \"Here's what I found\"). "
    "Never read out markdown, JSON, identifiers, file paths, URLs, or "
    "tool, worker, or task names. If the answer is just a word or a "
    "number, say exactly that and nothing else. If the full answer's "
    "substance is that something ran into a problem, say plainly what "
    "failed.\n"
    "For DISPLAY: a tiny glanceable label naming the gist — not a "
    "sentence, no markdown, no quotes, no trailing period or ellipsis."
)

_SYSTEM_COMPLETION = (
    _SYSTEM_ANSWER
    + "\n\nThis is the outcome of work that already finished. SPOKEN should "
    "phrase what was asked and what actually happened, and whether it "
    "succeeded, in one or two plain sentences — do not narrate steps, "
    "tools, workers, or task ids, and do not end on an acknowledgement. "
    "One exception: when the full answer says it got the result some other "
    "way than the obvious or requested one (a fallback because the first way "
    "was blocked, e.g. the browser was not signed in so the database was "
    "read instead), say where the answer came from in a few plain words, so "
    "the user knows it is verified and nothing is stuck. "
    "DISPLAY should name the outcome (e.g. \"done\", \"3 unread\", "
    "\"deploy failed\")."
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
        parts.append("Speak the answer at the length it deserves; do not compress real substance.")
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Display-label fitting. Deliberate line-for-line mirror of
# desktop/lib/notch-copy.js — same whitespace/markdown stripping, first
# sentence, word cap then char cap trimmed on a word boundary, a single
# ellipsis appended only when something was actually dropped. The desktop
# notch and this file must agree on what a "glanceable label" looks like, so
# this is a port, not a rough approximation. Kept as free functions (no DOM,
# no provider) so they are trivially unit-testable on their own.
# ---------------------------------------------------------------------------

# Mirrors notch-copy.js MAX_WORDS / MAX_CHARS exactly.
_DISPLAY_MAX_WORDS = 6
_DISPLAY_MAX_CHARS = 22
_ELLIPSIS = "…"

_LEADING_MARKERS_RE = re.compile(r"^(?:[#>*\-•]+\s*|\d+[.)]\s*)+")
_TRAILING_SOFT_RE = re.compile(r"[\s,;:\-–—]+$")
_SENTENCE_END_CHARS = frozenset(".!?…")
_ABBREV_RE = re.compile(
    r"(?:^|\s)(?:e\.g|i\.e|etc|vs|mr|mrs|ms|dr|prof|st|no|fig|approx|dept)\.$",
    re.IGNORECASE,
)


def _collapse_whitespace(text: object) -> str:
    return re.sub(r"\s+", " ", text if isinstance(text, str) else "").strip()


def _strip_markup(text: object) -> str:
    """Mirrors notch-copy.js::stripMarkup."""
    s = _collapse_whitespace(text)
    if not s:
        return ""
    s = re.sub(r"`{3,}", " ", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    s = s.replace("**", "").replace("__", "").replace("`", "")
    s = _LEADING_MARKERS_RE.sub("", s)
    return _collapse_whitespace(s)


def _first_sentence(text: str) -> str:
    """Mirrors notch-copy.js::firstSentence.

    A '.' only ends a sentence when followed by a space or end-of-string, and
    a known abbreviation ("e.g.", "i.e.", ...) never ends one, so "4.5" and
    "e.g. this" survive intact.
    """
    s = text or ""
    for i, ch in enumerate(s):
        if ch not in _SENTENCE_END_CHARS:
            continue
        nxt = s[i + 1] if i + 1 < len(s) else ""
        if nxt and nxt != " ":
            continue
        head = s[: i + 1]
        if ch == "." and _ABBREV_RE.search(head.rstrip()):
            continue
        return head.strip()
    return s.strip()


def _fit_display(
    text: object,
    max_words: int = _DISPLAY_MAX_WORDS,
    max_chars: int = _DISPLAY_MAX_CHARS,
) -> str:
    """A short glanceable label deterministically derived from ``text``.

    At most ``max_words`` words and ``max_chars`` characters, trimmed on a
    word boundary, with a single ellipsis appended only when something was
    actually dropped — never a mid-word clip, never a dangling ellipsis into
    nothing. See the module docstring above: this mirrors
    desktop/lib/notch-copy.js::summarize exactly, constants included.
    """
    ellipsis = _ELLIPSIS if max_chars > 1 else ""
    clean = _strip_markup(text)
    if not clean:
        return ""
    words = [w for w in _first_sentence(clean).split(" ") if w]
    if not words:
        return ""

    truncated = False
    kept = words[:max_words]
    if len(kept) < len(words):
        truncated = True
    body = _TRAILING_SOFT_RE.sub("", " ".join(kept))

    # Nothing was dropped by the word cap and it already fits: keep it verbatim.
    if not truncated and len(body) <= max_chars:
        return body

    # Too wide: drop whole words, always leaving room for the ellipsis.
    if len(body) + len(ellipsis) > max_chars:
        truncated = True
        budget = max(1, max_chars - len(ellipsis))
        while len(kept) > 1 and len(_TRAILING_SOFT_RE.sub("", " ".join(kept))) > budget:
            kept.pop()
        body = _TRAILING_SOFT_RE.sub("", " ".join(kept))

    out = body + ellipsis if truncated else body
    # Last resort: a single unbroken token can still blow the budget — this is
    # the only case allowed to clip mid-word.
    if len(out) > max_chars:
        out = out[: max(1, max_chars - len(ellipsis))] + ellipsis
    return out


# ---------------------------------------------------------------------------
# Parsing the two-label completion.
# ---------------------------------------------------------------------------

_LABEL_PREFIX_RE = re.compile(r"^(?:spoken|display|say|answer)\s*:\s*", re.IGNORECASE)
_SPOKEN_LABEL_RE = re.compile(r"\bspoken\s*:\s*", re.IGNORECASE)
_DISPLAY_LABEL_RE = re.compile(r"\bdisplay\s*:\s*", re.IGNORECASE)


def _clean_value(raw: object) -> str:
    """Strip whitespace, a repeated label prefix, and wrapping quotes."""
    if not isinstance(raw, str):
        return ""
    s = raw.strip()
    if not s:
        return ""
    # A label's value is meant to live on one line.
    s = s.splitlines()[0].strip()
    while True:
        stripped = _LABEL_PREFIX_RE.sub("", s, count=1)
        if stripped == s:
            break
        s = stripped.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1].strip()
    return s.strip()


def _clean_spoken(raw: object) -> str:
    """Like ``_clean_value`` but keeps a multi-sentence answer that wrapped lines."""
    if not isinstance(raw, str):
        return ""
    lines = [ln.strip() for ln in raw.strip().splitlines() if ln.strip()]
    return _clean_value(" ".join(lines)) if lines else ""


def _parse_spoken_display(raw: str) -> tuple[str, str]:
    """Split a completion's raw text into ``(spoken, display)``.

    Tolerant of case, surrounding whitespace/quotes, and either label coming
    first (or being the only one present). When neither label appears at
    all — a model that ignored the format — the whole text is treated as the
    spoken form and the display half is left for the caller to derive.
    """
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        return "", ""
    s_match = _SPOKEN_LABEL_RE.search(text)
    d_match = _DISPLAY_LABEL_RE.search(text)
    spoken_part = ""
    display_part = ""
    if s_match and d_match:
        if s_match.start() <= d_match.start():
            spoken_part = text[s_match.end():d_match.start()]
            display_part = text[d_match.end():]
        else:
            display_part = text[d_match.end():s_match.start()]
            spoken_part = text[s_match.end():]
    elif s_match:
        spoken_part = text[s_match.end():]
    elif d_match:
        display_part = text[d_match.end():]
    else:
        spoken_part = text
    return _clean_spoken(spoken_part), _clean_value(display_part)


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
    content = getattr(response, "content", "") or ""
    return content if isinstance(content, str) else str(content)


def spoken_and_display(
    full_text: str,
    *,
    kind: str = "answer",
    context: str = "",
    timeout_s: float | None = None,
) -> tuple[str | None, str | None]:
    """Spoken form and a short display label of ``full_text``, from ONE call.

    ``kind`` is ``"answer"`` (immediate reply) or ``"completion"`` (work that
    already finished). ``context`` is optional extra the speaker may use, such
    as what was asked. Nothing is stored. This never calls itself, and it
    never raises — a failure, a timeout, or an empty completion returns
    ``(None, None)`` and the caller falls back to what it already has.

    A single provider completion produces both the spoken sentences and the
    display label (see ``_SYSTEM_ANSWER``'s two-line format) — never a second
    round trip just to get the other one. When the model's DISPLAY line is
    missing or unusable, a display label is instead derived deterministically
    from the spoken text (or, failing that, the full text) via ``_fit_display``,
    so the caller always gets *something* short to show even if the model
    ignored the format.
    """
    if getattr(_guard, "on", False):
        return None, None
    text = (full_text or "").strip()
    if not text:
        return None, None
    kind_n = "completion" if kind == "completion" else "answer"
    limit = _DEFAULT_TIMEOUT_S if timeout_s is None else float(timeout_s)
    if limit <= 0:
        return None, None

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
            return None, None
        if box.get("error") is not None:
            return None, None
        raw = box.get("text") or ""
        spoken_raw, display_raw = _parse_spoken_display(raw)
        if not spoken_raw and not display_raw:
            return None, None
        spoken = spoken_raw or None
        display_source = display_raw or spoken_raw or text
        display = _fit_display(display_source) or None
        return spoken, display
    except Exception:
        return None, None
    finally:
        _guard.on = False


def spoken_summary(
    full_text: str,
    *,
    kind: str = "answer",
    context: str = "",
    timeout_s: float | None = None,
) -> str | None:
    """The spoken half of the pair produced above.

    Kept working exactly as before so existing callers that only want the
    spoken form are unaffected — it is a thin wrapper, not a second call.
    """
    spoken, _display = spoken_and_display(full_text, kind=kind, context=context, timeout_s=timeout_s)
    return spoken


# ---------------------------------------------------------------------------
# Deterministic spoken cap (no model call). With the second pass off, a long
# written answer (a multi-section report, headings, bullets) would otherwise be
# read aloud in full. This keeps the first few sentences of plain prose and
# points to the screen for the rest. Short answers are returned untouched (None).
_SPOKEN_CAP_CHARS = 450
_SPOKEN_SOFT_LIMIT = 600   # answers at or under this are spoken as written


def cap_for_speech(answer: str, *, cap_chars: int = _SPOKEN_CAP_CHARS) -> str | None:
    """None when ``answer`` is short enough to speak as is, else a short spoken
    version: leading plain sentences up to ``cap_chars`` plus a pointer to the screen."""
    try:
        from . import markdown_lite

        text = (answer or "").strip()
        if len(text) <= _SPOKEN_SOFT_LIMIT:
            return None
        plain = markdown_lite.to_plain_text(text)
        # Drop heading-ish / bullet-ish lines: they read badly aloud and repeat what follows.
        lines = [ln.strip() for ln in plain.splitlines() if ln.strip()]
        prose = [ln for ln in lines if len(ln) > 40 or ln.endswith((".", "?", "!"))]
        flat = " ".join(prose or lines)
        flat = re.sub(r"\b[0-9a-fA-F]{12,}\b", "", flat)   # ids read badly aloud
        flat = re.sub(r"\s{2,}", " ", flat)
        sentences = re.split(r"(?<=[.!?])\s+", flat)
        out = ""
        for sent in sentences:
            if out and len(out) + 1 + len(sent) > cap_chars:
                break
            out = f"{out} {sent}".strip()
            if len(out) >= cap_chars:
                break
        out = out[:cap_chars].rstrip()
        if not out:
            return None
        return out + " The full details are on your screen."
    except Exception:
        return None
