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

from orchestrator.screen_trail import point_in_polygon

import math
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
_MAX_EVIDENCE_CHARS = 12000
_MAX_OCR_EXCERPT_CHARS = 1200
_MAX_AMBIGUOUS_CANDIDATES = 5

# The pointer is a scope (where it rested, plus the path it swept), not a
# single forced match. A locator phrase still outranks every one of these.
_POINTER_SCOPE_MAX_POINTS = 64
_POINTER_HIT_MAX = 24
_POINTER_MAX_DISTANCE = 120.0
_POINTER_DEDUPE_PT = 2.0

# Question turns already have the screen. Action turns still need
# desktop_control so a requested click/type can run.
_ACTION_VERBS = re.compile(
    r"\b(click|tap|press|select|choose|type|enter|drag|drop|scroll|open|close|quit|toggle|check|uncheck|tick|submit|fill|pick|hover|button|checkbox|dropdown|menu item)\b",
    re.I,
)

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


def _finite_point(obj: object) -> tuple[float, float] | None:
    if not isinstance(obj, dict):
        return None
    try:
        x = float(obj["x"])
        y = float(obj["y"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (math.isfinite(x) and math.isfinite(y)):
        return None
    return x, y


def _opt_float(obj: dict, key: str) -> float | None:
    if key not in obj or obj[key] is None:
        return None
    try:
        value = float(obj[key])
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def pointer_scope(card: dict) -> list[dict]:
    """Points the pointer occupied, most-recent-first.

    Priority: the live cursor, then clicks, then dwells / visited / samples
    each reversed (those lists are chronological, oldest first). A point
    within ``_POINTER_DEDUPE_PT`` of one already kept is dropped so the
    higher-priority copy wins.
    """
    pointer = card.get("pointer") or {}
    raw: list[tuple[str, dict]] = []
    cursor = card.get("cursor")
    if isinstance(cursor, dict):
        raw.append(("cursor", cursor))
    clicks = pointer.get("clicks")
    if isinstance(clicks, list):
        for click in clicks:
            if isinstance(click, dict):
                raw.append(("click", click))
    for dwell in reversed(list(pointer.get("dwells") or [])):
        if isinstance(dwell, dict):
            raw.append(("dwell", dwell))
    for visit in reversed(list(pointer.get("visited") or [])):
        if isinstance(visit, dict):
            raw.append(("visited", visit))
    for sample in reversed(list(pointer.get("samples") or [])):
        if isinstance(sample, dict):
            raw.append(("sample", sample))

    out: list[dict] = []
    for source, obj in raw:
        xy = _finite_point(obj)
        if xy is None:
            continue
        x, y = xy
        if any(_dist((x, y), (p["x"], p["y"])) <= _POINTER_DEDUPE_PT for p in out):
            continue
        out.append({
            "x": x,
            "y": y,
            "source": source,
            "order": len(out),
            "t_ms": _opt_float(obj, "t_ms"),
            "weight": _opt_float(obj, "weight"),
        })
        if len(out) >= _POINTER_SCOPE_MAX_POINTS:
            break
    return out


def _pointer_target(card: dict) -> tuple[float, float] | None:
    pointer = card.get("pointer") or {}
    dwells = pointer.get("dwells") or []
    if dwells:
        # Last dwell: where the pointer came to rest, i.e. what the user was on when they spoke.
        d = dwells[-1]
        return float(d.get("x", 0) or 0), float(d.get("y", 0) or 0)
    clicks = pointer.get("clicks")
    if isinstance(clicks, list):
        for click in reversed(clicks):
            if isinstance(click, dict) and click.get("x") is not None and click.get("y") is not None:
                return float(click.get("x", 0) or 0), float(click.get("y", 0) or 0)
    # The card's `clicks` field is a count. A click still lives on the samples.
    for sample in reversed(list(pointer.get("samples") or [])):
        if isinstance(sample, dict) and sample.get("click"):
            xy = _finite_point(sample)
            if xy is not None:
                return xy
    cursor = card.get("cursor") or {}
    if isinstance(cursor, dict) and cursor.get("x") is not None and cursor.get("y") is not None:
        return float(cursor["x"]), float(cursor["y"])
    return None


def _enclosure_polygon(card: dict) -> list | None:
    enc = (card.get("pointer") or {}).get("enclosure")
    if isinstance(enc, list) and len(enc) >= 3:
        return enc
    return None


def _hit_center(hit: dict) -> tuple[float, float]:
    item = hit.get("item") or {}
    if hit.get("kind") == "ocr":
        return _box_center(item)
    return _ax_center(item)


def _precise_hit(shown: list[dict], card: dict) -> dict | None:
    """The one item the precise line names.

    Nearest the pointer's last rest (last dwell, else last click, else the
    cursor). With no rest point at all, the last item in sweep order — not
    the first.
    """
    if not shown:
        return None
    target = _pointer_target(card)
    if target is None:
        return shown[-1]
    best = shown[0]
    best_d = _dist(_hit_center(shown[0]), target)
    for hit in shown[1:]:
        d = _dist(_hit_center(hit), target)
        if d < best_d:
            best = hit
            best_d = d
    return best


def _ax_center(node: dict) -> tuple[float, float]:
    b = node.get("bounds") or {}
    return (
        float(b.get("x", 0) or 0) + float(b.get("w", 0) or 0) / 2.0,
        float(b.get("y", 0) or 0) + float(b.get("h", 0) or 0) / 2.0,
    )


def _closest_scope_point(center: tuple[float, float], scope: list[dict]) -> tuple[dict | None, float]:
    best: dict | None = None
    best_d = 0.0
    for point in scope:
        d = _dist(center, (point["x"], point["y"]))
        if best is None or d < best_d:
            best = point
            best_d = d
    return best, best_d


def _rendered_label(kind: str, item: dict) -> str:
    if kind == "ocr":
        return str(item.get("text") or "").strip().lower()
    return str(item.get("title") or item.get("value") or item.get("description") or "").strip().lower()


def _hit_sort_key(hit: dict) -> tuple[float, float]:
    # Scope ``order`` is most-recent-first, so a descending sort is the
    # order the pointer swept the items.
    return (-float(hit["point"].get("order", 0)), float(hit["distance"]))


def items_at_pointer(
    card: dict,
    window: dict,
    max_distance: float = _POINTER_MAX_DISTANCE,
    limit: int = _POINTER_HIT_MAX,
) -> list[dict]:
    """OCR boxes and labelled AX nodes the pointer's scope passed near.

    A hit is kept when its centre is within ``max_distance`` of ANY scope
    point. Same rendered label collapses to one hit, preferring OCR. The
    list is the sweep order (oldest visited first), then closer first.
    """
    scope = pointer_scope(card)
    if not scope:
        return []
    hits: list[dict] = []
    for box in window.get("ocr") or []:
        point, dist = _closest_scope_point(_box_center(box), scope)
        if point is not None and dist <= max_distance:
            hits.append({"kind": "ocr", "item": box, "distance": dist, "point": point})
    for node in window.get("ax") or []:
        if not node.get("bounds"):
            continue
        if not str(node.get("title") or node.get("value") or node.get("description") or "").strip():
            continue
        point, dist = _closest_scope_point(_ax_center(node), scope)
        if point is not None and dist <= max_distance:
            hits.append({"kind": "ax", "item": node, "distance": dist, "point": point})

    best_by_label: dict[str, dict] = {}
    unlabeled: list[dict] = []
    for hit in hits:
        label = _rendered_label(hit["kind"], hit["item"])
        if not label:
            unlabeled.append(hit)
            continue
        prev = best_by_label.get(label)
        if prev is None:
            best_by_label[label] = hit
            continue
        if prev["kind"] != "ocr" and hit["kind"] == "ocr":
            best_by_label[label] = hit
            continue
        if prev["kind"] == "ocr" and hit["kind"] != "ocr":
            continue
        if hit["distance"] < prev["distance"] or (
            hit["distance"] == prev["distance"] and _hit_sort_key(hit) < _hit_sort_key(prev)
        ):
            best_by_label[label] = hit
    merged = list(best_by_label.values()) + unlabeled
    merged.sort(key=_hit_sort_key)
    return merged[:limit]


def nearest_item_at_pointer(card: dict, window: dict, max_distance: float = 120.0) -> dict | None:
    """The AX node or OCR box nearest the pointer's last dwell (or last
    click, or the cursor), within ``max_distance`` screen points and within
    this one window. ``None`` if nothing is close enough — the pointer is a
    hint, not something to force a match onto."""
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
        d = _dist(_ax_center(node), target)
        if d < best_d:
            best_d = d
            best = {"kind": "ax", "item": node, "distance": d}
    return best


def items_in_enclosure(card: dict, window: dict) -> list[dict]:
    """OCR boxes and labelled AX nodes whose centre lies inside the polygon.

    Reading order (top to bottom, then left to right). Empty when the card
    has no enclosure.
    """
    poly = _enclosure_polygon(card)
    if not poly:
        return []
    hits: list[dict] = []
    for box in window.get("ocr") or []:
        cx, cy = _box_center(box)
        if point_in_polygon(cx, cy, poly):
            hits.append({"kind": "ocr", "item": box, "distance": 0.0, "point": {"order": 0}})
    for node in window.get("ax") or []:
        if not node.get("bounds"):
            continue
        if not str(node.get("title") or node.get("value") or node.get("description") or "").strip():
            continue
        cx, cy = _ax_center(node)
        if point_in_polygon(cx, cy, poly):
            hits.append({"kind": "ax", "item": node, "distance": 0.0, "point": {"order": 0}})
    hits.sort(key=lambda h: (_hit_center(h)[1], _hit_center(h)[0]))
    return hits[:_POINTER_HIT_MAX]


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
    pointed: bool = False


def _candidate_desc(window: dict) -> dict:
    return {
        "window_id": window.get("window_id"),
        "app": window.get("app"),
        "title": window.get("title"),
    }


def _as_hits(hits: list[dict] | dict | None) -> list[dict]:
    if hits is None:
        return []
    if isinstance(hits, dict):
        return [hits]
    return [h for h in hits if isinstance(h, dict)]


def _hit_text(hit: dict) -> str:
    item = hit.get("item") or {}
    if hit.get("kind") == "ocr":
        return str(item.get("text", ""))
    return str(item.get("title") or item.get("value") or item.get("description") or item.get("role") or "")


def _ocr_excerpt(
    window: dict,
    locator: dict | None,
    limit: int = _MAX_OCR_EXCERPT_CHARS,
    hits: list[dict] | dict | None = None,
) -> str:
    boxes = rank_ocr_for_locator(window, locator)
    hit_list = _as_hits(hits)
    if hit_list:
        # Pointer-visited OCR first (sweep order), then the rest in the
        # existing locator-ranked order. No hits -> identical to before.
        front: list[dict] = []
        seen: set[int] = set()
        for hit in hit_list:
            if hit.get("kind") != "ocr":
                continue
            item = hit.get("item")
            if not isinstance(item, dict) or id(item) in seen:
                continue
            seen.add(id(item))
            front.append(item)
        boxes = front + [b for b in boxes if id(b) not in seen]
    text = " ".join(str(b.get("text", "")) for b in boxes).strip()
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _precise_line(hit: dict) -> str:
    item = hit["item"]
    if hit["kind"] == "ocr":
        return f"  at the pointer: \"{item.get('text', '')}\""
    label = item.get("title") or item.get("value") or item.get("description") or item.get("role")
    return f"  at the pointer ({item.get('role')}): \"{label}\""


def _join_box_text(boxes: list[dict], limit: int) -> str:
    text = " ".join(str(b.get("text", "")) for b in boxes).strip()
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _append_text_lines(
    lines: list[str],
    window: dict,
    locator: dict | None,
    hits: list[dict] | None,
    *,
    enclosure_only: bool,
) -> None:
    """No hits: the old single ``text:`` line, unchanged.

    Hits: pointed text and the rest of the page are labelled separately, so
    a summary row the pointer never touched cannot read as the target.
    An enclosure drops the page text entirely — only the interior is shown.
    """
    hit_list = hits or []
    if not hit_list and not enclosure_only:
        excerpt = _ocr_excerpt(window, locator, hits=None)
        if excerpt:
            lines.append(f"  text: \"{excerpt}\"")
        return
    boxes = rank_ocr_for_locator(window, locator)
    front: list[dict] = []
    seen: set[int] = set()
    for hit in hit_list:
        if hit.get("kind") != "ocr":
            continue
        item = hit.get("item")
        if not isinstance(item, dict) or id(item) in seen:
            continue
        seen.add(id(item))
        front.append(item)
    pointed = _join_box_text(front, _MAX_OCR_EXCERPT_CHARS)
    if pointed:
        lines.append(f"  text (pointed at): \"{pointed}\"")
    if enclosure_only:
        return
    rest = [b for b in boxes if id(b) not in seen]
    page = _join_box_text(rest, _MAX_OCR_EXCERPT_CHARS)
    if page:
        lines.append(f"  text (page, not pointed at): \"{page}\"")


def _append_controls(lines: list[str], window: dict, locator: dict | None, polygon) -> None:
    ax_ranked = rank_ax_for_locator(window, locator)
    labeled = [n for n in ax_ranked if n.get("title") or n.get("value") or n.get("description")]
    if polygon:
        kept = []
        for n in labeled:
            if not n.get("bounds"):
                continue
            cx, cy = _ax_center(n)
            if point_in_polygon(cx, cy, polygon):
                kept.append(n)
        labeled = kept
    if not labeled:
        return
    ax_bits = "; ".join(
        f"{n.get('role')}: {n.get('title') or n.get('value') or n.get('description')}"
        for n in labeled[:8]
    )
    lines.append(f"  controls: {ax_bits}")


def _append_trail_bbox(lines: list[str], card: dict | None) -> None:
    bbox = (card or {}).get("pointer", {}).get("trail_bbox") if isinstance(card, dict) else None
    if not isinstance(bbox, dict):
        return
    try:
        lines.append(
            "  pointer trail bounds: "
            f"x={float(bbox.get('x', 0)):.0f} y={float(bbox.get('y', 0)):.0f} "
            f"w={float(bbox.get('w', 0)):.0f} h={float(bbox.get('h', 0)):.0f}"
        )
    except (TypeError, ValueError):
        return


def _format_window_text(
    window: dict,
    locator: dict | None,
    hits: list[dict] | dict | None = None,
    card: dict | None = None,
    enclosure_items: list[dict] | None = None,
) -> str:
    lines = [f"[{window.get('window_id')}] {window.get('app')} — \"{window.get('title')}\""]
    if enclosure_items is not None:
        shown_enc = enclosure_items[:_POINTER_HIT_MAX]
        lines.append("  the user circled this region:")
        if shown_enc:
            quoted = " | ".join(f'"{_hit_text(h)}"' for h in shown_enc)
            lines.append(f"  {quoted}")
            precise = _precise_hit(shown_enc, card or {})
            if precise is not None:
                lines.append(_precise_line(precise))
        _append_text_lines(lines, window, locator, shown_enc, enclosure_only=True)
        _append_controls(lines, window, locator, _enclosure_polygon(card or {}))
        _append_trail_bbox(lines, card)
        return "\n".join(lines)
    shown = _as_hits(hits)[:_POINTER_HIT_MAX]
    if len(shown) == 1:
        lines.append(_precise_line(shown[0]))
    elif len(shown) > 1:
        # The sweep is the evidence. The precise line is still the one rest.
        precise = _precise_hit(shown, card or {})
        if precise is not None:
            lines.append(_precise_line(precise))
        quoted = " | ".join(f'"{_hit_text(h)}"' for h in shown)
        lines.append(
            f"  at the pointer ({len(shown)} items the user's pointer moved over, "
            f"in the order they were swept): {quoted}"
        )
    _append_text_lines(lines, window, locator, shown or None, enclosure_only=False)
    _append_controls(lines, window, locator, None)
    if shown:
        _append_trail_bbox(lines, card)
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


def _resolve_windows(
    card: dict,
    windows: list[dict],
    locator: dict | None,
    hits: list[dict] | dict | None = None,
    enclosure_items: list[dict] | None = None,
) -> ResolutionResult:
    """Given the final target window(s), decide text vs pixels vs need_frames.

    ``hits`` (the pointer scope, when there is no locator) is rendered on
    the first target window only.
    """
    window_ids = [w.get("window_id") for w in windows]
    needs_pixels = [w for w in windows if w.get("pixels_needed")]
    text_ok = [w for w in windows if not w.get("pixels_needed")]
    hit_list = _as_hits(hits)
    # Pointing is not a property of the text test any more — the pointer
    # scope is the pointer scope, whether or not the window passed the
    # cheap "was there enough text?" check.
    pointed = bool(hit_list or enclosure_items) and bool(windows)

    frames = _frames_index(card)
    # A pointing turn ships the pixels of the pointed-at window(s) with the
    # request. Text is supporting context here, never a substitute: when the
    # frame is already attached, answer from the pixels, and render every
    # target window's OCR/AX lines as the surrounding evidence.
    with_frames = [w for w in windows if w.get("window_id") in frames]
    if with_frames:
        evidence = "\n\n".join(
            _format_window_text(
                w, locator,
                hit_list if w is windows[0] else None,
                card=card,
                enclosure_items=enclosure_items if w is windows[0] else None,
            )
            for w in windows
        )
        return ResolutionResult(
            kind="pixels",
            window_ids=[w.get("window_id") for w in with_frames],
            evidence=evidence,
            locator=locator,
            pointed=pointed,
        )

    evidence = "\n\n".join(
        _format_window_text(
            w, locator,
            hit_list if w is windows[0] else None,
            card=card,
            enclosure_items=enclosure_items if w is windows[0] else None,
        )
        for w in text_ok
    )

    if not needs_pixels:
        return ResolutionResult(
            kind="text", window_ids=window_ids, evidence=evidence, locator=locator, pointed=pointed,
        )

    missing = [w for w in needs_pixels if w.get("window_id") not in frames]
    if missing:
        return ResolutionResult(
            kind="need_frames",
            window_ids=window_ids,
            evidence=evidence,
            candidates=[_candidate_desc(w) for w in missing],
            locator=locator,
            pointed=pointed,
        )
    return ResolutionResult(
        kind="pixels",
        window_ids=[w.get("window_id") for w in needs_pixels],
        evidence=evidence,
        locator=locator,
        pointed=pointed,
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
    pointer = card.get("pointer") or {}
    has_dwell_or_click = bool(pointer.get("dwells")) or bool(pointer.get("clicks"))

    # Target selection is unchanged: a named window, else a locator's
    # top-ranked window, else the window under the pointer's last dwell
    # when something is actually near it, else the top window — or
    # ambiguous when the top two are too close and nothing disambiguates.
    # A locator always outranks the pointer, so a dwell in the wrong
    # corner cannot pull the answer off an explicit region.
    targets: list[dict] | None = None
    if named:
        targets = named
    elif locator:
        targets = [windows[0]]
    elif _enclosure_polygon(card) and items_in_enclosure(card, windows[0]):
        # A closed loop is the region the user means. Stronger than a trail
        # of dwells, weaker than a locator (handled above) or a named window.
        targets = [windows[0]]
    elif has_dwell_or_click and nearest_item_at_pointer(card, windows[0]) is not None:
        # WITHIN THE TOP-RANKED WINDOW ONLY. Not a scan across every window
        # on the card — a lower-ranked window must not steal the answer just
        # because something in it sits near the pointer.
        targets = [windows[0]]
    else:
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
        targets = [top]

    # The pointer scope still rides along when a window was named — naming
    # picked the window, it does not describe which rows inside it. A
    # locator phrase suppresses this: the words already say where to look.
    hits = None
    enclosure_items = None
    if not locator and targets and _enclosure_polygon(card):
        found_enc = items_in_enclosure(card, targets[0])
        # An empty interior still counts as "we looked at the circle" so the
        # page's own summary is not presented in its place.
        enclosure_items = found_enc
    elif not locator and targets and has_dwell_or_click:
        found = items_at_pointer(card, targets[0])
        if found:
            hits = found
    return _resolve_windows(card, targets, locator, hits=hits, enclosure_items=enclosure_items)


# --------------------------------------------------------------------------
# Deterministic evidence pack for the relevance-arbitration prompt. No
# images, ever — this is exactly the "serialise into the model prompt
# WITHOUT images when text suffices" deliverable.
# --------------------------------------------------------------------------


def build_evidence_summary(card: dict, locator: dict | None = None) -> str:
    windows = card.get("windows") or []
    frames = _frames_index(card)
    lines: list[str] = []
    if frames:
        lines.append(
            "NOTE: a full screenshot of the pointed-at window is attached to "
            "this request, so the on-screen evidence is NOT limited to the "
            "text listed below.",
        )
    for w in windows:
        why = ",".join(w.get("why") or []) or "none"
        cov = w.get("coverage") or {}
        line = (
            f"- [{w.get('window_id')}] {w.get('app')} — \"{w.get('title')}\" "
            f"(why={why}, ocr_chars={cov.get('ocr_chars', 0)}, "
            f"pixels_needed={bool(w.get('pixels_needed'))}"
            f"{', screenshot=attached' if w.get('window_id') in frames else ''})"
        )
        excerpt = _ocr_excerpt(w, locator, limit=400)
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
    exclude_tools: set[str] = field(default_factory=set)


def _format_ambiguous_block(candidates: list[dict]) -> str:
    names = "; ".join(f"{c.get('app')} (\"{c.get('title')}\")" for c in candidates)
    return (
        "[Screen context: ambiguous which on-screen window this refers to — "
        f"candidates: {names}. If the answer genuinely depends on which one, "
        "ask the user to clarify before proceeding; if it doesn't matter, "
        "answer directly.]"
    )


def _wants_screen_action(text: str) -> bool:
    return bool(_ACTION_VERBS.search(text or ""))


def _screen_turn_excludes(text: str) -> set[str]:
    # screen_capture: the card IS the screen read — a fresh capture repeats it.
    # desktop_control: the card already carries the window AX map, so a second
    # big read_ui_tree is pure cost. Kept on action turns, where the user
    # actually asked for a click or a type.
    out = {"screen_capture"}
    if not _wants_screen_action(text):
        out.add("desktop_control")
    return out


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
        "look at the screen is needed. "
        "Do NOT capture the screen yourself: the pixels for these windows are already buffered and are attached on the next pass. Answer from the text above if you can; otherwise say a closer look is needed.]"
    )


_RESOLVED_DIRECTIVE = (
    "The on-screen text above was already read for you this turn (window text plus accessibility labels). "
    "Answer the question from it directly. Do NOT call screen_capture and do NOT re-read the accessibility tree — "
    "the screen has already been read for you. Only say you need a closer look if the answer genuinely is not in the evidence above."
)
_POINTED_DIRECTIVE = (
    'The items listed "at the pointer" are the rows/fields the user was pointing at — treat them as what "this"/"these" refers to. '
    "If they disagree with a page summary or total row, use the pointed items and say which rows you used. "
    'Text labelled "page, not pointed at" is the page\'s own content and is not the target. '
    'If a line says "the user circled this region", that enclosed interior is what they mean.'
)


def _format_resolved_block(evidence: str, image_description: str | None, pointed: bool = False) -> str:
    parts = ["[Screen context — what's on the user's screen, relevant to this request:"]
    if evidence:
        parts.append(evidence)
    if image_description:
        parts.append(f"Visual description (from a screenshot): {image_description}")
    parts.append(_RESOLVED_DIRECTIVE)
    if pointed:
        parts.append(_POINTED_DIRECTIVE)
    parts.append("]")
    return "\n".join(parts)


_POINTER_VISION_PREFIX = "The user is pointing at one specific spot on the screen right now. "
_POINTER_VISION_CROP_NOTE = (
    "The LAST image is a native-resolution close-up crop of exactly that spot. "
)
_POINTER_VISION_VERBATIM = (
    'Read any text at that spot VERBATIM, character-for-character — do NOT '
    'autocorrect, "fix", or guess at unusual spelling. '
)


def _describe_via_vision(
    card: dict,
    window_ids: list[int],
    question: str,
    pointer_hint: bool = False,
) -> str | None:
    """Whole-window frame(s) already attached to the card -> a vision
    description, via the SAME model-agnostic vision path the screen_capture
    tool uses. Never a crop as the sole image; any crop for these windows
    rides along additively.

    ``pointer_hint`` is set by the caller only when the card has a pointer
    target (a dwell/click/cursor) AND the transcript has no locator phrase
    — a locator always outranks the pointer (see handle_screen_context).
    When set, the question sent to the vision model is framed around the
    pointer: the user is pointing at one spot, and (only when a close-up
    crop was actually attached — never claimed otherwise) the LAST image is
    a native-resolution close-up of exactly that spot, to be read verbatim
    rather than autocorrected. This is the fix for a canvas-rendered label
    (e.g. a hand-drawn word in a whiteboard app) that OCR misreads at
    whole-window resolution but a native-resolution crop reads correctly.
    """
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
    crop_added = False
    for crop in card.get("crops") or []:
        if crop.get("data"):
            images.append(crop["data"])
            crop_added = True
    if not images:
        return None
    from .vision import analyze_multi

    context_parts = []
    if descriptions:
        context_parts.append("Full window frame(s): " + "; ".join(descriptions))
    trail_box = None
    pointer = card.get("pointer") if isinstance(card.get("pointer"), dict) else None
    if pointer and isinstance(pointer.get("trail_bbox"), dict):
        trail_box = pointer["trail_bbox"]
    if crop_added:
        if trail_box is not None:
            context_parts.append(
                "The LAST image is a native-resolution crop of the pointer trail's "
                f"bounding box (x={trail_box.get('x')}, y={trail_box.get('y')}, "
                f"w={trail_box.get('w')}, h={trail_box.get('h')}), not a separate window."
            )
        else:
            context_parts.append(
                "The LAST image is a native-resolution close-up crop of exactly "
                "where the user is pointing, not a separate window."
            )
    context = "\n".join(context_parts) if context_parts else None

    asked = question
    if pointer_hint:
        prefix = _POINTER_VISION_PREFIX
        if crop_added:
            if trail_box is not None:
                prefix += (
                    "The LAST image is a native-resolution crop of the region the pointer trail covered "
                    f"(x={trail_box.get('x')}, y={trail_box.get('y')}, "
                    f"w={trail_box.get('w')}, h={trail_box.get('h')}). "
                )
            else:
                prefix += _POINTER_VISION_CROP_NOTE
        prefix += _POINTER_VISION_VERBATIM
        asked = f"{prefix}Now answer this question about it: {question}"
    return analyze_multi(images, asked, context)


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

    excludes = _screen_turn_excludes(text)

    if resolution.kind == "ambiguous":
        block = _format_ambiguous_block(resolution.candidates)
        return ScreenContextOutcome(
            augmented_text=f"{block}\n\n{text}",
            signal=SIGNAL_AMBIGUOUS,
            candidates=resolution.candidates,
            exclude_tools=excludes,
        )

    if resolution.kind == "need_frames":
        block = _format_need_frames_block(resolution)
        return ScreenContextOutcome(
            augmented_text=f"{block}\n\n{text}",
            signal=SIGNAL_NEED_FRAMES,
            candidates=resolution.candidates,
            exclude_tools=excludes,
        )

    if resolution.kind == "pixels":
        # A locator phrase always outranks the pointer — never frame the
        # question around "where you're pointing" when the user named an
        # explicit region instead.
        pointer_hint = _pointer_target(card) is not None and not resolution.locator
        image_description = _describe_via_vision(
            card, resolution.window_ids, text, pointer_hint=pointer_hint,
        )
        block = _format_resolved_block(resolution.evidence, image_description, pointed=resolution.pointed)
        return ScreenContextOutcome(
            augmented_text=f"{block}\n\n{text}",
            signal=SIGNAL_RESOLVED,
            used_images=image_description is not None,
            exclude_tools=excludes,
        )

    # kind == "text"
    block = _format_resolved_block(resolution.evidence, None, pointed=resolution.pointed)
    return ScreenContextOutcome(
        augmented_text=f"{block}\n\n{text}",
        signal=SIGNAL_RESOLVED,
        exclude_tools=excludes,
    )
