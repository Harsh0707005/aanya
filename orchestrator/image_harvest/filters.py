"""Furniture / non-content image exclusion for the harvest pipeline.

Drops logos, icons, sprites, placeholders, tracking pixels, and tiny images
BEFORE they are uploaded — at extraction time (metadata) and again after
decode (dimensions). Configurable via ``IMAGE_HARVEST_*`` env vars; never
silently swallows drops (callers record the reason in run stats).

People-photo signals (avatar, headshot, portrait, staff, …) are explicitly
preserved so human imagery is not filtered out by overlapping filename tokens.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import unquote, urlparse

from .extract import ImageCandidate

# Source kinds that are furniture by construction (favicons / touch icons).
_DEFAULT_EXCLUDE_KINDS = frozenset(
    {
        "favicon",
        "apple-touch-icon",
        "mask-icon",
        "shortcut-icon",
    }
)

# Filename / URL path tokens that mark UI chrome — NOT people photos.
_FURNITURE_FILENAME_RE = re.compile(
    r"(?:"
    r"\blogo\b|brandmark|wordmark|"
    r"\bfavicon\b|apple[-_]?touch|"
    r"\bsprite(?:s|sheet)?\b|[-_]sprite\b|"
    r"\bicon[-_]?(?:set|btn|button)?\b|"
    r"social[-_]?(?:btn|button|share|icon)|"
    r"share[-_]?(?:btn|button|icon|widget)|"
    r"\btracking\b|\bpixel\b|\bbeacon\b|"
    r"\bspacer\b|\bblank\b|\bplaceholder\b|\bloading\b|"
    r"\btransparent\b|\bspinner\b|\bloader\b|"
    r"1x1|pixel\.gif|clear\.gif"
    r")",
    re.IGNORECASE,
)

# Alt / title / aria text that screams UI chrome rather than content.
_FURNITURE_TEXT_RE = re.compile(
    r"(?:"
    r"\blogo\b|brandmark|wordmark|"
    r"\bfavicon\b|"
    r"share (?:on|via|to)|follow us on|"
    r"\bspacer\b|\bplaceholder\b|\bloading\b"
    r")",
    re.IGNORECASE,
)

# Escape hatch: people-photo vocabulary that must NOT be caught as furniture.
_PEOPLE_SAFE_RE = re.compile(
    r"(?:"
    r"\bavatar\b|\bheadshot\b|\bportrait\b|\bstaff\b|"
    r"\bpeople\b|\bperson\b|\bface\b|\bphoto\b|"
    r"\bprofile[-_]?pic\b|\bteam[-_]?member\b|"
    r"\bauthor\b|\bbyline\b|\bcelebrity\b"
    r")",
    re.IGNORECASE,
)

_EXTREME_ASPECT = 8.0  # sprite-sheet heuristic (w/h or h/w)
_DEFAULT_MIN_DIM = 96
_DEFAULT_MIN_AREA = 96 * 96


@dataclass(frozen=True)
class DropDecision:
    reason: str  # short stable token for stats keys
    detail: str = ""


def _env_bool(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def filtering_enabled() -> bool:
    """Master switch — ``IMAGE_HARVEST_FILTER_FURNITURE=0`` disables all drops."""
    return _env_bool("IMAGE_HARVEST_FILTER_FURNITURE", True)


def exclude_kinds() -> frozenset[str]:
    raw = (os.environ.get("IMAGE_HARVEST_EXCLUDE_KINDS") or "").strip()
    if not raw:
        return _DEFAULT_EXCLUDE_KINDS
    if raw.lower() in ("none", "-", "off", "0"):
        return frozenset()
    return frozenset(k.strip().lower() for k in raw.split(",") if k.strip())


def min_dimension() -> int:
    raw = os.environ.get("IMAGE_HARVEST_MIN_DIM")
    if raw is None or raw.strip() == "":
        return _DEFAULT_MIN_DIM
    try:
        return max(0, int(raw))
    except ValueError:
        return _DEFAULT_MIN_DIM


def min_area() -> int:
    raw = os.environ.get("IMAGE_HARVEST_MIN_AREA")
    if raw is None or raw.strip() == "":
        return _DEFAULT_MIN_AREA
    try:
        return max(0, int(raw))
    except ValueError:
        return _DEFAULT_MIN_AREA


def exclude_filename_pattern() -> Optional[re.Pattern[str]]:
    raw = (os.environ.get("IMAGE_HARVEST_EXCLUDE_FILENAME_PATTERN") or "").strip()
    if not raw:
        return _FURNITURE_FILENAME_RE
    if raw.lower() in ("none", "-", "off", "0"):
        return None
    try:
        return re.compile(raw, re.IGNORECASE)
    except re.error:
        return _FURNITURE_FILENAME_RE


def _filename_of(url: str) -> str:
    try:
        path = unquote(urlparse(url).path or "")
        return path.rsplit("/", 1)[-1] if path else ""
    except Exception:
        return ""


def _haystack(cand: ImageCandidate) -> str:
    bits = [
        cand.image_url or "",
        _filename_of(cand.image_url or ""),
        cand.alt or "",
        cand.title or "",
        cand.aria_label or "",
        cand.matched_attr or "",
    ]
    return " ".join(bits)


def _is_people_safe(text: str) -> bool:
    return bool(text and _PEOPLE_SAFE_RE.search(text))


def drop_reason_metadata(cand: ImageCandidate) -> Optional[DropDecision]:
    """Pre-download filter from source_kind / URL / alt / declared size."""
    if not filtering_enabled():
        return None

    kind = (cand.source_kind or "").strip().lower()
    if kind in exclude_kinds():
        return DropDecision("excluded_kind", kind)

    text = _haystack(cand)
    if _is_people_safe(text):
        # Still drop true tiny declared sizes even for people-safe names —
        # a 1×1 "avatar.gif" tracking pixel is junk.
        pass
    else:
        fname_re = exclude_filename_pattern()
        if fname_re is not None and fname_re.search(text):
            return DropDecision("furniture_filename", _filename_of(cand.image_url or ""))
        soft = " ".join(
            filter(
                None,
                [cand.alt or "", cand.title or "", cand.aria_label or ""],
            )
        )
        if soft and _FURNITURE_TEXT_RE.search(soft) and not _is_people_safe(soft):
            return DropDecision("furniture_text", soft[:80])

    w, h = cand.width_attr, cand.height_attr
    if w is not None and h is not None:
        if w <= 1 and h <= 1:
            return DropDecision("tiny_attr", f"{w}x{h}")
        if w > 0 and h > 0:
            aspect = max(w, h) / max(1, min(w, h))
            if aspect >= _EXTREME_ASPECT and not _is_people_safe(text):
                return DropDecision("sprite_aspect_attr", f"{w}x{h}")
            shorter = min(w, h)
            if shorter < min_dimension() and (w * h) < min_area():
                # Attribute sizes are advisory — only drop when BOTH gates fail
                # AND there is no people-safe signal. Post-decode is decisive.
                if not _is_people_safe(text) and shorter <= 16:
                    return DropDecision("tiny_attr", f"{w}x{h}")

    return None


def drop_reason_decoded(
    *,
    width: Optional[int],
    height: Optional[int],
    filename: str = "",
    alt: str = "",
    title: str = "",
    source_kind: str = "",
) -> Optional[DropDecision]:
    """Post-decode filter — decisive on real pixel dimensions."""
    if not filtering_enabled():
        return None

    kind = (source_kind or "").strip().lower()
    if kind in exclude_kinds():
        return DropDecision("excluded_kind", kind)

    text = " ".join(filter(None, [filename, alt, title]))
    people = _is_people_safe(text)

    if width is not None and height is not None and width > 0 and height > 0:
        if width <= 1 and height <= 1:
            return DropDecision("tiny_decoded", f"{width}x{height}")
        shorter = min(width, height)
        area = width * height
        if shorter < min_dimension() or area < min_area():
            return DropDecision("below_min_dim", f"{width}x{height}")
        aspect = max(width, height) / max(1, shorter)
        if aspect >= _EXTREME_ASPECT and not people:
            return DropDecision("sprite_aspect", f"{width}x{height}")

    if not people:
        fname_re = exclude_filename_pattern()
        if fname_re is not None and filename and fname_re.search(filename):
            return DropDecision("furniture_filename", filename)

    return None


def filter_candidates(
    candidates: list[ImageCandidate],
) -> tuple[list[ImageCandidate], dict[str, int]]:
    """Drop furniture from an extraction result. Returns (kept, drop_counts)."""
    kept: list[ImageCandidate] = []
    drops: dict[str, int] = {}
    for cand in candidates:
        decision = drop_reason_metadata(cand)
        if decision is None:
            kept.append(cand)
        else:
            drops[decision.reason] = drops.get(decision.reason, 0) + 1
    return kept, drops


def record_drop(stats: dict, reason: str) -> None:
    """Increment ``stats['dropped'][reason]`` (creates the nested dict)."""
    bucket = stats.setdefault("dropped", {})
    if not isinstance(bucket, dict):
        stats["dropped"] = {reason: 1}
        return
    bucket[reason] = int(bucket.get(reason, 0) or 0) + 1
    stats["dropped_total"] = int(stats.get("dropped_total", 0) or 0) + 1
