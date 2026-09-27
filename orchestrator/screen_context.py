"""Brain-side ingestion of the screen_context card (stage 2).

Stage 1 (``desktop/lib/screen-context.js`` + ``orchestrator/screen_probe.py``)
builds a card describing what's on the user's screen and attaches it to a
voice/chat turn only when the device's cheap, recall-biased gate fires
(``screen_related``). This module is what the brain does with that card once
it arrives on a real request — see ``docs/screen-context-card.md`` for the
wire format this reads, and ``docs/screen-context-brain.md`` for the
request/response contract this module defines for stage 3 (voice wiring).

Everything here is additive: a request with no card (or an unparseable one)
must behave byte-for-byte like a request with no ``screen_context`` field at
all — ``handle_screen_context`` returns ``signal=None`` in that case, and the
caller (``orchestrator/server.py``) must use the ORIGINAL, unaugmented text.

Design, in one pass:
  1. ``parse_card`` — ignore anything that isn't a recognised, positive v1
     card. Malformed/missing/unknown-version/not-screen-related all collapse
     to "no card", never an error.
  2. Relevance arbitration (``assess_screen_relevance``) — the device's gate
     is deliberately over-inclusive (any of "this"/"that"/"here"/... counts).
     This is the real judgement, ASYMMETRIC by construction: default to
     RELATED, only override to NOT_RELATED when confident. Mirrors
     ``turn_limit_inspector``'s shape (single structured LLM call, no tools,
     fail toward the safe default) but fails the OPPOSITE direction — that
     module fails toward stopping; this one fails toward proceeding, because
     silently discarding a real screen instruction is the worse failure.
     Skipped entirely when the gate fired on pointer motion alone (physical
     cursor movement, not a language artifact — much lower false-positive
     rate than the deictic word list, so there is nothing to arbitrate).
  3. Referent resolution (``resolve_referent``) — pure, deterministic. Tries,
     in order: an explicitly named window; a locator phrase ("bottom left")
     ranking OCR/AX inside that region of the RANKED candidate windows; the
     window nearest the pointer's last dwell/click; the top-ranked window's
     own text. A locator phrase always outranks pointer position — that's
     what makes "cursor top-right, but asks about the bottom-left" resolve
     correctly instead of being pulled toward the cursor.
  4. Only when text/AX genuinely isn't enough (the device already decided
     this per window via ``pixels_needed``) does resolution ask for pixels,
     and only for the WHOLE window frame already attached to the card (or,
     if not yet attached, emits ``need_frames`` so stage 3 can ``release()``
     already-held buffers rather than recapturing).
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field

from .providers.base import Message

CARD_VERSION = 1
CARD_KIND = "screen_context"

# ---- machine-readable signals returned to the caller (see docs/screen-context-brain.md) ----
SIGNAL_NOT_SCREEN_RELATED = "not_screen_related"
SIGNAL_RESOLVED = "resolved"
SIGNAL_AMBIGUOUS = "ambiguous"
SIGNAL_NEED_FRAMES = "need_frames"

DEFAULT_LLM_TIMEOUT_SECONDS = 20.0
_MAX_EVIDENCE_CHARS = 4000
_MAX_OCR_EXCERPT_CHARS = 220
_MAX_AMBIGUOUS_CANDIDATES = 5

# Device rank-score units (see desktop/lib/screen-context.js RANK_WEIGHTS).
# frontmost alone is 120; a dwell can add up to 300. Two windows within this
# margin of each other, with no other disambiguating signal, are genuinely
# too close to call automatically.
_CLOSE_SCORE_MARGIN = 60.0


# --------------------------------------------------------------------------
# Card parsing / gating — pure, never raises.
# --------------------------------------------------------------------------


def parse_card(raw: object) -> dict | None:
    """Validate the wire shape. Anything not recognised is ``None`` — the
    caller then behaves exactly as if no card were sent, per the hard
    "unknown/missing v is ignored, not an error" requirement."""
    if not isinstance(raw, dict):
        return None
    if raw.get("kind") != CARD_KIND:
        return None
    if raw.get("v") != CARD_VERSION:
        return None
    return raw


def is_positive_card(card: dict | None) -> bool:
    """True only for a card the device gate actually opened. The frozen
    ``NO_SCREEN_DATA_CARD`` (screen_related: false) is a valid, parseable
    card that still means "nothing to do here"."""
    return bool(card) and card.get("screen_related") is True


# --------------------------------------------------------------------------
# Locator grammar (requirement 5) — maps a directional phrase to a
# fractional region-of-interest WITHIN a window. This is a locator, not a
# crop: it's used to rank/filter OCR boxes and AX nodes, never to produce a
# pixel rectangle as the sole evidence.
# --------------------------------------------------------------------------

# Compound (two-word) directions are matched before the single-word ones so
# "top left" is not swallowed by the bare "top" pattern.
_LOCATOR_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\btop[\s-]*left\b|\bupper[\s-]*left\b", re.I), "top_left"),
    (re.compile(r"\btop[\s-]*right\b|\bupper[\s-]*right\b", re.I), "top_right"),
    (re.compile(r"\bbottom[\s-]*left\b|\blower[\s-]*left\b", re.I), "bottom_left"),
    (re.compile(r"\bbottom[\s-]*right\b|\blower[\s-]*right\b", re.I), "bottom_right"),
    (re.compile(r"\b(center|centre|middle)\b", re.I), "center"),
    (re.compile(r"\btop\b|\bupper\b", re.I), "top"),
    (re.compile(r"\bbottom\b|\blower\b", re.I), "bottom"),
    (re.compile(r"\bleft\b", re.I), "left"),
    (re.compile(r"\bright\b", re.I), "right"),
]

# (x0, y0, x1, y1) fractions of a window's own bounds.
_LOCATOR_RECTS: dict[str, tuple[float, float, float, float]] = {
    "top_left": (0.0, 0.0, 0.5, 0.5),
    "top_right": (0.5, 0.0, 1.0, 0.5),
    "bottom_left": (0.0, 0.5, 0.5, 1.0),
    "bottom_right": (0.5, 0.5, 1.0, 1.0),
    "center": (0.25, 0.25, 0.75, 0.75),
    "top": (0.0, 0.0, 1.0, 0.34),
    "bottom": (0.0, 0.66, 1.0, 1.0),
    "left": (0.0, 0.0, 0.34, 1.0),
    "right": (0.66, 0.0, 1.0, 1.0),
}


def parse_locator(transcript: str) -> dict | None:
    """First matching positional phrase, or ``None``. ``{"label", "rect"}``
    where ``rect`` is a fractional ``(x0, y0, x1, y1)`` tuple."""
    text = transcript or ""
    for pattern, label in _LOCATOR_PATTERNS:
        if pattern.search(text):
            return {"label": label, "rect": _LOCATOR_RECTS[label]}
    return None


def locator_rect_for_window(window_bounds: dict | None, locator: dict) -> dict:
    """The locator's fractional region, in GLOBAL screen points, for one
    window's bounds. This is what a downstream crop (if stage 3 ever wants
    one) would use — resolution itself only needs it to test point
    membership, never to capture."""
    b = window_bounds or {}
    x = float(b.get("x", 0) or 0)
    y = float(b.get("y", 0) or 0)
    w = float(b.get("w", 0) or 0)
    h = float(b.get("h", 0) or 0)
    x0f, y0f, x1f, y1f = locator["rect"]
    return {
        "x": x + x0f * w,
        "y": y + y0f * h,
        "w": (x1f - x0f) * w,
        "h": (y1f - y0f) * h,
    }


def _box_center(box: dict) -> tuple[float, float]:
    if box.get("cx") is not None and box.get("cy") is not None:
        return float(box["cx"]), float(box["cy"])
    x = float(box.get("x", 0) or 0)
    y = float(box.get("y", 0) or 0)
    w = float(box.get("w", 0) or 0)
    h = float(box.get("h", 0) or 0)
    return x + w / 2.0, y + h / 2.0


def _point_in_rect(pt: tuple[float, float], rect: dict) -> bool:
    x, y = pt
    return (
        rect["x"] <= x < rect["x"] + rect["w"]
        and rect["y"] <= y < rect["y"] + rect["h"]
    )


def rank_ocr_for_locator(window: dict, locator: dict | None) -> list[dict]:
    """OCR boxes for one window, with locator-region boxes moved to the
    front (reading order preserved within each group). No locator -> the
    device's own reading-order list, untouched."""
    boxes = list(window.get("ocr") or [])
    if not locator:
        return boxes
    rect = locator_rect_for_window(window.get("bounds"), locator)
    inside_ids = {id(b) for b in boxes if _point_in_rect(_box_center(b), rect)}
    inside = [b for b in boxes if id(b) in inside_ids]
    outside = [b for b in boxes if id(b) not in inside_ids]
    return inside + outside


def rank_ax_for_locator(window: dict, locator: dict | None) -> list[dict]:
    """Same idea as ``rank_ocr_for_locator`` for AX nodes."""
    nodes = list(window.get("ax") or [])
    if not locator:
        return nodes
    rect = locator_rect_for_window(window.get("bounds"), locator)

    def _inside(node: dict) -> bool:
        b = node.get("bounds")
        if not b:
            return False
        cx = float(b.get("x", 0) or 0) + float(b.get("w", 0) or 0) / 2.0
        cy = float(b.get("y", 0) or 0) + float(b.get("h", 0) or 0) / 2.0
        return _point_in_rect((cx, cy), rect)

    inside_ids = {id(n) for n in nodes if _inside(n)}
    inside = [n for n in nodes if id(n) in inside_ids]
    outside = [n for n in nodes if id(n) not in inside_ids]
    return inside + outside


# --------------------------------------------------------------------------
# Pointer-proximity resolution (resolve order step "a"). Only consulted when
# there is NO locator phrase — a locator always wins (requirement 5 and the
# top-right-cursor/bottom-left-referent case).
# --------------------------------------------------------------------------


def _pointer_target(card: dict) -> tuple[float, float] | None:
    pointer = card.get("pointer") or {}
    dwells = pointer.get("dwells") or []
    if dwells:
        d = dwells[0]
        return float(d.get("x", 0) or 0), float(d.get("y", 0) or 0)
    cursor = card.get("cursor") or {}
    if cursor.get("x") is not None and cursor.get("y") is not None:
        return float(cursor["x"]), float(cursor["y"])
    return None


def nearest_item_at_pointer(card: dict, window: dict, max_distance: float = 120.0) -> dict | None:
    """The AX node or OCR box nearest the pointer's last dwell (or plain
    cursor position, if no dwell), within ``max_distance`` screen points and
    within this one window. ``None`` if nothing is close enough — the
    pointer is a hint, not something to force a match onto."""
    target = _pointer_target(card)
    if target is None:
        return None
    best: dict | None = None
    best_d = max_distance
    for box in window.get("ocr") or []:
        d = _dist(_box_center(box), target)
        if d < best_d:
            best_d = d
            best = {"kind": "ocr", "item": box, "distance": d}
    for node in window.get("ax") or []:
        b = node.get("bounds")
        if not b:
            continue
        cx = float(b.get("x", 0) or 0) + float(b.get("w", 0) or 0) / 2.0
        cy = float(b.get("y", 0) or 0) + float(b.get("h", 0) or 0) / 2.0
        d = _dist((cx, cy), target)
        if d < best_d:
            best_d = d
            best = {"kind": "ax", "item": node, "distance": d}
    return best


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5


# --------------------------------------------------------------------------
# Naming — which window(s) the transcript itself names, by token overlap
# with app/title. Mirrors the device's own `tokensOf`/named-window ranking
# (desktop/lib/screen-context.js) so "was that in Slack or Safari" resolves
# the same names the device already scored higher.
# --------------------------------------------------------------------------

_STOPWORDS = frozenset({
    "the", "a", "an", "of", "to", "and", "in", "on", "for", "my", "is", "it",
    "this", "that", "what", "with", "from", "your", "you", "are", "was", "how",
    "does", "say", "at", "left", "right", "bottom", "top", "screen", "page",
    "look", "see", "click", "select", "here", "there", "these", "those",
    "please", "can", "me", "do", "did", "about", "just", "have", "has", "its",
    "not", "but", "or", "if", "we", "be", "as", "by", "so", "up", "out",
})


def _tokens_of(text: str) -> set[str]:
    parts = re.split(r"[^a-z0-9]+", (text or "").lower())
    return {p for p in parts if len(p) >= 3 and p not in _STOPWORDS}


def _name_tokens(transcript: str) -> set[str]:
    return _tokens_of(transcript)


def named_windows(windows: list[dict], transcript: str) -> list[dict]:
    """Windows whose app/title shares a real token with the transcript.
    Order preserved from the (already-ranked) input list."""
    query_tokens = _name_tokens(transcript)
    if not query_tokens:
        return []
    out = []
    for w in windows:
        win_tokens = _tokens_of(f"{w.get('app', '')} {w.get('title', '')}")
        if query_tokens & win_tokens:
            out.append(w)
    return out


# --------------------------------------------------------------------------
# Referent resolution — the core algorithm (requirements 3, 5, 6).
# --------------------------------------------------------------------------


@dataclass
class ResolutionResult:
    kind: str  # "text" | "pixels" | "ambiguous" | "need_frames" | "empty"
    window_ids: list[int] = field(default_factory=list)
    evidence: str = ""
    candidates: list[dict] = field(default_factory=list)
    locator: dict | None = None


def _candidate_desc(window: dict) -> dict:
    return {
        "window_id": window.get("window_id"),
        "app": window.get("app"),
        "title": window.get("title"),
    }


def _ocr_excerpt(window: dict, locator: dict | None, limit: int = _MAX_OCR_EXCERPT_CHARS) -> str:
    boxes = rank_ocr_for_locator(window, locator)
    text = " ".join(str(b.get("text", "")) for b in boxes).strip()
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _format_window_text(window: dict, locator: dict | None, hit: dict | None = None) -> str:
    lines = [f"[{window.get('window_id')}] {window.get('app')} — \"{window.get('title')}\""]
    if hit is not None:
        item = hit["item"]
        if hit["kind"] == "ocr":
            lines.append(f"  at the pointer: \"{item.get('text', '')}\"")
        else:
            label = item.get("title") or item.get("value") or item.get("description") or item.get("role")
            lines.append(f"  at the pointer ({item.get('role')}): \"{label}\"")
    excerpt = _ocr_excerpt(window, locator)
    if excerpt:
        lines.append(f"  text: \"{excerpt}\"")
    ax_ranked = rank_ax_for_locator(window, locator)
    labeled = [n for n in ax_ranked if n.get("title") or n.get("value") or n.get("description")]
    if labeled:
        ax_bits = "; ".join(
            f"{n.get('role')}: {n.get('title') or n.get('value') or n.get('description')}"
            for n in labeled[:8]
        )
        lines.append(f"  controls: {ax_bits}")
    return "\n".join(lines)


def _frames_index(card: dict) -> dict:
    """window_id -> frame entry, for frames that already carry image bytes
    (``release()`` was called) — a bare ``peek()`` metadata entry has no
    ``data`` key and does not count as "already attached"."""
    out = {}
    for frame in card.get("frames") or []:
        wid = frame.get("window_id")
        if wid is not None and frame.get("data"):
            out[wid] = frame
    return out


def _resolve_windows(card: dict, windows: list[dict], locator: dict | None, hit: dict | None = None) -> ResolutionResult:
    """Given the final target window(s), decide text vs pixels vs need_frames."""
    window_ids = [w.get("window_id") for w in windows]
    needs_pixels = [w for w in windows if w.get("pixels_needed")]
    text_ok = [w for w in windows if not w.get("pixels_needed")]

    evidence = "\n\n".join(
        _format_window_text(w, locator, hit if w is windows[0] else None) for w in text_ok
    )

    if not needs_pixels:
        return ResolutionResult(kind="text", window_ids=window_ids, evidence=evidence, locator=locator)

    frames = _frames_index(card)
    missing = [w for w in needs_pixels if w.get("window_id") not in frames]
    if missing:
        return ResolutionResult(
            kind="need_frames",
            window_ids=window_ids,
            evidence=evidence,
            candidates=[_candidate_desc(w) for w in missing],
            locator=locator,
        )
    return ResolutionResult(
        kind="pixels",
        window_ids=[w.get("window_id") for w in needs_pixels],
        evidence=evidence,
        locator=locator,
    )


def resolve_referent(card: dict, transcript: str) -> ResolutionResult:
    """The resolve-order algorithm. Never drops a window from consideration
    (every window in the card is a candidate); returns which one(s) answer
    the question and how."""
    windows = card.get("windows") or []
    if not windows:
        return ResolutionResult(kind="empty")

    locator = parse_locator(transcript)
    named = named_windows(windows, transcript)

    # Explicitly named window(s) — including the legitimate multi-window
    # comparison case ("was that in Slack or Safari?"): naming two windows
    # IS the disambiguation, so use both rather than asking.
    if named:
        return _resolve_windows(card, named, locator)

    # A locator phrase ("bottom left") always outranks pointer position —
    # it's checked before nearest-at-pointer so a dwell in the wrong corner
    # can never pull the answer away from what was actually asked about.
    if locator:
        return _resolve_windows(card, [windows[0]], locator)

    # No naming, no locator: try the AX/OCR item nearest the pointer's last
    # dwell/click, WITHIN THE TOP-RANKED WINDOW ONLY. Deliberately not a scan
    # across every window on the card — that would let an unrelated, lower-
    # ranked window's text "steal" the answer just because it happens to have
    # something near the pointer, while the actual top candidate (e.g. a
    # photo with no OCR/AX content at all) gets silently skipped. If the top
    # window has nothing near the pointer, fall through to its own
    # whole-window resolution below (text, or pixels if it needs them) —
    # never to a different window found this way.
    pointer = card.get("pointer") or {}
    has_dwell_or_click = bool(pointer.get("dwells")) or bool(pointer.get("clicks"))
    if has_dwell_or_click:
        hit = nearest_item_at_pointer(card, windows[0])
        if hit is not None:
            return _resolve_windows(card, [windows[0]], None, hit=hit)

    # Nothing named, no locator, no pointer hit — fall back to the
    # top-ranked window, UNLESS the top two are genuinely too close to call
    # (ambiguous) and nothing here (naming, locator, a real pointer signal)
    # disambiguates them.
    top = windows[0]
    second = windows[1] if len(windows) > 1 else None
    strong_signal = bool(top.get("frontmost")) or has_dwell_or_click
    if not strong_signal and second is not None:
        top_score = float(top.get("score", 0) or 0)
        second_score = float(second.get("score", 0) or 0)
        if (top_score - second_score) < _CLOSE_SCORE_MARGIN:
            return ResolutionResult(
                kind="ambiguous",
                candidates=[_candidate_desc(w) for w in windows[:_MAX_AMBIGUOUS_CANDIDATES]],
            )

    return _resolve_windows(card, [top], None)


# --------------------------------------------------------------------------
# Deterministic evidence pack for the relevance-arbitration prompt. No
# images, ever — this is exactly the "serialise into the model prompt
# WITHOUT images when text suffices" deliverable.
# --------------------------------------------------------------------------


def build_evidence_summary(card: dict, locator: dict | None = None) -> str:
    windows = card.get("windows") or []
    lines: list[str] = []
    for w in windows:
        why = ",".join(w.get("why") or []) or "none"
        cov = w.get("coverage") or {}
        line = (
            f"- [{w.get('window_id')}] {w.get('app')} — \"{w.get('title')}\" "
            f"(why={why}, ocr_chars={cov.get('ocr_chars', 0)}, "
            f"pixels_needed={bool(w.get('pixels_needed'))})"
        )
        excerpt = _ocr_excerpt(w, locator, limit=180)
        if excerpt:
            line += f'\n    text: "{excerpt}"'
        lines.append(line)
    text = "\n".join(lines)
    if len(text) > _MAX_EVIDENCE_CHARS:
        text = text[:_MAX_EVIDENCE_CHARS] + "\n… [truncated]"
    return text or "(no window information)"


# --------------------------------------------------------------------------
# Relevance arbitration — one structured LLM call, no tools, asymmetric
# fail-open. Mirrors turn_limit_inspector.py's shape exactly.
# --------------------------------------------------------------------------

_RELEVANCE_SYSTEM_PROMPT = """\
You are judging whether a spoken instruction to an AI assistant is actually \
about something currently showing on the user's screen, versus being an \
ordinary question or command with no connection to the screen.

A cheap, DELIBERATELY over-inclusive check has already run (the sentence has \
a word like "this"/"that"/"here"/"look"/"click"/"select", or a phrase like \
"on screen"). Your job is the real judgement, using the actual on-screen \
evidence gathered (which windows are open, their text).

Be ASYMMETRIC. Silently ignoring a real instruction about the screen is a \
much worse failure than doing one extra, harmless check. So:
  - Default to RELATED whenever there is ANY plausible reading where the \
    utterance refers to the screen.
  - Only answer NOT_RELATED when you are CONFIDENT the utterance has nothing \
    to do with the screen — e.g. it is clearly a general-knowledge question, \
    a command about something unrelated, or the deictic word plainly refers \
    to something already discussed in the conversation, not a visible window.
  - A short follow-up like "continue", "try again", "check again", "is it \
    stuck" is a LEGITIMATE screen-related follow-up when the PRIOR turn was \
    about the screen — use the prior turn to judge this. Do not mark it \
    NOT_RELATED just because it has no deictic word of its own.

Reply with EXACTLY this shape (no markdown, no preamble):
VERDICT: RELATED
REASON: <one short sentence>
or
VERDICT: NOT_RELATED
REASON: <one short sentence>
"""


@dataclass
class RelevanceResult:
    related: bool
    reason: str = ""
    fallback: bool = False
    raw: str = ""


def _build_relevance_prompt(transcript: str, prior_turn: str, evidence: str, gate_reason: str) -> str:
    parts = [
        f"Current utterance:\n{transcript!r}",
        f"Device-side gate reason (why screen data was attached at all): {gate_reason or 'unknown'}",
    ]
    if prior_turn.strip():
        parts.append(f"Prior turn (for judging a bare follow-up like \"continue\"):\n{prior_turn.strip()}")
    else:
        parts.append("Prior turn: (none available)")
    parts.append(f"On-screen evidence (ranked windows and their text):\n{evidence}")
    parts.append("Is this utterance about the screen? Answer with VERDICT and REASON only.")
    return "\n\n".join(parts)


def _parse_relevance_verdict(text: str) -> tuple[bool | None, str]:
    raw = (text or "").strip()
    if not raw:
        return None, "empty inspector reply"
    reason = ""
    verdict_line = ""
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.upper().startswith("REASON:"):
            reason = stripped.split(":", 1)[1].strip()
        if stripped.upper().startswith("VERDICT:"):
            verdict_line = stripped
    blob = (verdict_line or raw).upper()
    has_related = "RELATED" in blob and "NOT_RELATED" not in blob and "NOT RELATED" not in blob
    has_not_related = "NOT_RELATED" in blob or "NOT RELATED" in blob
    if has_related and not has_not_related:
        return True, reason or "model judged related"
    if has_not_related and not has_related:
        return False, reason or "model judged not related"
    return None, reason or "unparseable relevance reply"


def assess_screen_relevance(
    transcript: str,
    prior_turn: str,
    evidence: str,
    gate_reason: str = "",
    provider=None,
    llm_timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS,
) -> RelevanceResult:
    """Fail-OPEN: any provider/parse/timeout failure -> related=True. This is
    the opposite fail direction from turn_limit_inspector on purpose — here,
    the safe default is to keep processing the screen context, not to
    discard it."""
    prompt = _build_relevance_prompt(transcript, prior_turn, evidence, gate_reason)

    def _run() -> RelevanceResult:
        nonlocal provider
        try:
            if provider is None:
                from .config import load_provider

                provider = load_provider()
            response = provider.complete(
                messages=[Message(role="user", content=prompt)],
                tools=None,
                system=_RELEVANCE_SYSTEM_PROMPT,
            )
            text = (response.content or "").strip()
        except Exception as exc:
            return RelevanceResult(
                related=True,
                reason=f"relevance check failed ({exc}); defaulting to related",
                fallback=True,
            )
        related, reason = _parse_relevance_verdict(text)
        if related is None:
            return RelevanceResult(
                related=True,
                reason=f"unusable relevance reply ({reason}); defaulting to related",
                fallback=True,
                raw=text,
            )
        return RelevanceResult(related=related, reason=reason, fallback=False, raw=text)

    # Don't use `with ThreadPoolExecutor` — its __exit__ blocks on shutdown
    # even after a timeout fires. Same trap documented in turn_limit_inspector.
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        fut = pool.submit(_run)
        try:
            return fut.result(timeout=max(1.0, float(llm_timeout_seconds)))
        except FuturesTimeoutError:
            return RelevanceResult(
                related=True,
                reason=f"relevance check timed out after {llm_timeout_seconds:.0f}s; defaulting to related",
                fallback=True,
            )
    finally:
        pool.shutdown(wait=False)


# --------------------------------------------------------------------------
# Top-level orchestration — what server.py calls.
# --------------------------------------------------------------------------


@dataclass
class ScreenContextOutcome:
    augmented_text: str
    signal: str | None = None
    candidates: list[dict] | None = None
    relevance_reason: str | None = None
    used_images: bool = False


def _format_ambiguous_block(candidates: list[dict]) -> str:
    names = "; ".join(f"{c.get('app')} (\"{c.get('title')}\")" for c in candidates)
    return (
        "[Screen context: ambiguous which on-screen window this refers to — "
        f"candidates: {names}. If the answer genuinely depends on which one, "
        "ask the user to clarify before proceeding; if it doesn't matter, "
        "answer directly.]"
    )


def _format_need_frames_block(resolution: ResolutionResult) -> str:
    names = "; ".join(
        f"[{c.get('window_id')}] {c.get('app')} (\"{c.get('title')}\")" for c in resolution.candidates
    )
    body = resolution.evidence or "(no text evidence available for these windows)"
    return (
        "[Screen context: text/accessibility info was not enough for: "
        f"{names} — a closer look (screenshot) is needed but not attached to "
        "this request yet. Other evidence gathered so far:\n"
        f"{body}\n"
        "Answer using what's available if you can; otherwise say a closer "
        "look at the screen is needed.]"
    )


def _format_resolved_block(evidence: str, image_description: str | None) -> str:
    parts = ["[Screen context — what's on the user's screen, relevant to this request:"]
    if evidence:
        parts.append(evidence)
    if image_description:
        parts.append(f"Visual description (from a screenshot): {image_description}")
    parts.append("]")
    return "\n".join(parts)


def _describe_via_vision(card: dict, window_ids: list[int], question: str) -> str | None:
    """Whole-window frame(s) already attached to the card -> a vision
    description, via the SAME model-agnostic vision path the screen_capture
    tool uses. Never a crop as the sole image; any crop for these windows
    rides along additively."""
    frames = _frames_index(card)
    images: list[str] = []
    descriptions = []
    windows_by_id = {w.get("window_id"): w for w in (card.get("windows") or [])}
    for wid in window_ids:
        frame = frames.get(wid)
        if frame and frame.get("data"):
            images.append(frame["data"])
            w = windows_by_id.get(wid) or {}
            descriptions.append(f"{w.get('app', '?')} (\"{w.get('title', '')}\")")
    # Additive crops for the same windows (never the sole evidence — full
    # frames above are already in `images`).
    for crop in card.get("crops") or []:
        if crop.get("data"):
            images.append(crop["data"])
    if not images:
        return None
    from .vision import analyze_multi

    context = "On-screen window(s): " + "; ".join(descriptions) if descriptions else None
    return analyze_multi(images, question, context)


def _fetch_prior_turn(conversation_id: str | None) -> str:
    """Best-effort, degrades to "" on any DB/lookup failure — never raises,
    never blocks the request on a slow/unavailable store."""
    try:
        if conversation_id:
            from . import conversations as conv_store

            exchanges = conv_store.conversation_exchanges(conversation_id)
            if exchanges:
                last = exchanges[-1]
                return f"User: {last.get('query', '')}\nAanya: {last.get('response', '')}"
        else:
            from .memory import store as mem_store

            exchanges = mem_store.recent_exchanges(limit=1, within_minutes=180)
            if exchanges:
                last = exchanges[-1]
                return f"User: {last.get('query', '')}\nAanya: {last.get('response', '')}"
    except Exception:
        pass
    return ""


def handle_screen_context(
    text: str,
    raw_card: object,
    conversation_id: str | None = None,
    prior_turn: str | None = None,
    provider=None,
    llm_timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS,
) -> ScreenContextOutcome:
    """The single entry point ``server.py`` calls. Returns the (possibly
    augmented) text to hand to ``core.run`` plus a machine-readable signal.

    No card, an unparseable card, or a negative (``screen_related: false``)
    card all return ``signal=None`` and ``augmented_text == text`` — the
    hard "byte-identical when there's no card" requirement.
    """
    card = parse_card(raw_card)
    if not is_positive_card(card):
        return ScreenContextOutcome(augmented_text=text, signal=None)

    gate_reason = card.get("reason") or ""
    # Pointer motion alone is physical evidence, not a language artifact —
    # much lower false-positive rate than the deictic word list, so there is
    # nothing worth arbitrating and we skip the extra LLM round trip.
    if "deictic" in gate_reason:
        if prior_turn is None:
            prior_turn = _fetch_prior_turn(conversation_id)
        evidence_for_relevance = build_evidence_summary(card, parse_locator(text))
        relevance = assess_screen_relevance(
            text, prior_turn, evidence_for_relevance, gate_reason,
            provider=provider, llm_timeout_seconds=llm_timeout_seconds,
        )
        if not relevance.related:
            return ScreenContextOutcome(
                augmented_text=text,
                signal=SIGNAL_NOT_SCREEN_RELATED,
                relevance_reason=relevance.reason,
            )

    resolution = resolve_referent(card, text)

    if resolution.kind == "empty":
        return ScreenContextOutcome(augmented_text=text, signal=None)

    if resolution.kind == "ambiguous":
        block = _format_ambiguous_block(resolution.candidates)
        return ScreenContextOutcome(
            augmented_text=f"{block}\n\n{text}",
            signal=SIGNAL_AMBIGUOUS,
            candidates=resolution.candidates,
        )

    if resolution.kind == "need_frames":
        block = _format_need_frames_block(resolution)
        return ScreenContextOutcome(
            augmented_text=f"{block}\n\n{text}",
            signal=SIGNAL_NEED_FRAMES,
            candidates=resolution.candidates,
        )

    if resolution.kind == "pixels":
        image_description = _describe_via_vision(card, resolution.window_ids, text)
        block = _format_resolved_block(resolution.evidence, image_description)
        return ScreenContextOutcome(
            augmented_text=f"{block}\n\n{text}",
            signal=SIGNAL_RESOLVED,
            used_images=image_description is not None,
        )

    # kind == "text"
    block = _format_resolved_block(resolution.evidence, None)
    return ScreenContextOutcome(augmented_text=f"{block}\n\n{text}", signal=SIGNAL_RESOLVED)
