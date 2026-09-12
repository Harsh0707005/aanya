"""Local visual focus analysis for harvested images.

Runs entirely offline (OpenCV Haar cascades when available). Image pixels are
NEVER sent to an external vision/AI API. Text-side person vocabulary only
adjusts the score — it never alone sets ``is_human=True``.

Focus categories are pluggable via ``FOCUS_REGISTRY``. Default focus is
``human`` (``IMAGE_HARVEST_FOCUS``). Preferring a focus never hard-excludes
non-matching images — they still harvest, just with a lower score.
"""

from __future__ import annotations

import io
import os
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Optional

# ── person / portrait vocabulary (text-side soft signal only) ────────

_PERSON_VOCAB_RE = re.compile(
    r"(?:"
    r"\bpersons?\b|\bpeople\b|\bman\b|\bmen\b|\bwoman\b|\bwomen\b|"
    r"\bboy\b|\bgirl\b|\bchild\b|\bchildren\b|\bkid\b|"
    r"\bportrait\b|\bheadshot\b|\bface\b|\bfaces\b|\bcrowd\b|"
    r"\bmodel\b|\bactor\b|\bactress\b|\bsinger\b|\bpolitician\b|"
    r"\bdancer\b|\bathlete\b|\bworker\b|\bsoldier\b|"
    r"\bfamily\b|\bwedding\b|\bcouple\b|\bselfie\b|"
    r"\bswami\b|\bsadhu\b|\bguru\b|\bsaint\b|"
    r"\bceo\b|\bfounder\b|\bminister\b|\bprime[- ]?minister\b|"
    r"\bavata?r\b|\bstaff\b|\bteam\b|\bemployee\b"
    r")",
    re.IGNORECASE,
)

# Soft: "Firstname Lastname" style (two capitalized tokens) — weak nudge only.
_NAME_PAIR_RE = re.compile(r"\b[A-Z][a-z]+(?:\s+[A-Z][a-z\.]+){1,3}\b")


@dataclass
class FaceBox:
    x: int
    y: int
    w: int
    h: int

    def as_dict(self) -> dict:
        # Native ints only — OpenCV returns numpy scalars that break JSONB.
        return {
            "x": int(self.x),
            "y": int(self.y),
            "w": int(self.w),
            "h": int(self.h),
        }


@dataclass
class DetectionResult:
    face_count: int = 0
    face_boxes: list[FaceBox] = field(default_factory=list)
    largest_face_ratio: float = 0.0
    detector: str = "none"
    visual_error: str | None = None


@dataclass
class FocusResult:
    focus: str
    focus_score: float
    focus_hit: bool
    face_count: int
    face_boxes: list[dict]
    largest_face_ratio: float
    is_human: bool
    people_score: float
    detector: str
    visual_error: str | None = None
    text_boost: float = 0.0

    def as_store_kwargs(self) -> dict[str, Any]:
        boxes = []
        for b in self.face_boxes:
            if isinstance(b, dict):
                boxes.append(
                    {
                        "x": int(b.get("x", 0)),
                        "y": int(b.get("y", 0)),
                        "w": int(b.get("w", 0)),
                        "h": int(b.get("h", 0)),
                    }
                )
            else:
                boxes.append(b)  # already FaceBox.as_dict() native ints
        return {
            "focus": self.focus,
            "focus_score": float(self.focus_score),
            "focus_hit": bool(self.focus_hit),
            "face_count": int(self.face_count),
            "face_boxes": boxes,
            "largest_face_ratio": float(self.largest_face_ratio),
            "is_human": bool(self.is_human),
            "people_score": float(self.people_score),
            "detector": self.detector,
            "visual_error": self.visual_error,
        }


# Pluggable detector — tests stub this; other detectors can replace it later.
DetectorFn = Callable[[bytes], DetectionResult]


def _try_import_cv2():
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore

        return cv2, np
    except Exception:
        return None, None


def detect_faces_haar(data: bytes) -> DetectionResult:
    """OpenCV Haar cascade detector (frontal + profile + eyes + fullbody).

    Lazy-imports cv2. Degrades to ``detector='unavailable'`` when OpenCV is
    not installed — never raises into the harvest run.
    """
    cv2, np = _try_import_cv2()
    if cv2 is None or np is None:
        return DetectionResult(detector="unavailable", visual_error="opencv not installed")

    try:
        arr = np.frombuffer(data, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            return DetectionResult(detector="haar", visual_error="decode_failed")
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        h0, w0 = gray.shape[:2]
        if h0 < 16 or w0 < 16:
            return DetectionResult(detector="haar")

        # Downscale long edge to ~640 for speed; scale boxes back up.
        long_edge = max(w0, h0)
        scale = 1.0
        if long_edge > 640:
            scale = 640.0 / long_edge
            gray = cv2.resize(
                gray,
                (max(1, int(w0 * scale)), max(1, int(h0 * scale))),
                interpolation=cv2.INTER_AREA,
            )

        cascade_dir = getattr(cv2.data, "haarcascades", None) or ""
        names = (
            "haarcascade_frontalface_default.xml",
            "haarcascade_frontalface_alt2.xml",
            "haarcascade_profileface.xml",
            "haarcascade_eye.xml",
            "haarcascade_fullbody.xml",
        )
        boxes: list[FaceBox] = []
        seen: set[tuple[int, int, int, int]] = set()
        used = False
        for name in names:
            path = os.path.join(cascade_dir, name) if cascade_dir else name
            if not os.path.isfile(path):
                continue
            casc = cv2.CascadeClassifier(path)
            if casc.empty():
                continue
            used = True
            # Eyes and fullbody are supporting signals — lower minNeighbors.
            is_face = "face" in name
            min_n = 4 if is_face else 3
            min_size = (24, 24) if is_face else (20, 40)
            found = casc.detectMultiScale(
                gray, scaleFactor=1.1, minNeighbors=min_n, minSize=min_size
            )
            for (x, y, w, h) in found:
                # Always cast through float division so numpy int32/float32
                # from detectMultiScale never land in FaceBox / JSONB.
                x, y, w, h = (
                    int(x / scale),
                    int(y / scale),
                    int(w / scale),
                    int(h / scale),
                )
                key = (x // 4, y // 4, w // 4, h // 4)
                if key in seen:
                    continue
                # Only count face cascades toward face_count / boxes; eyes
                # and fullbody just reinforce that a person is present by
                # bumping largest_face_ratio via a synthetic soft box if
                # no faces were found yet (handled below).
                if is_face:
                    seen.add(key)
                    boxes.append(FaceBox(x=x, y=y, w=w, h=h))
                elif not boxes and "fullbody" in name:
                    # Soft body hit when no face — treat as weak face-ish.
                    seen.add(key)
                    boxes.append(FaceBox(x=x, y=y, w=w, h=max(1, h // 3)))

        if not used:
            return DetectionResult(
                detector="haar",
                visual_error="haar cascades not found on disk",
            )

        area_img = float(max(1, w0 * h0))
        largest = 0.0
        for b in boxes:
            largest = max(largest, (b.w * b.h) / area_img)

        return DetectionResult(
            face_count=len(boxes),
            face_boxes=boxes,
            largest_face_ratio=float(largest),
            detector="haar",
        )
    except Exception as exc:
        return DetectionResult(detector="haar", visual_error=str(exc)[:200])


_detector: DetectorFn = detect_faces_haar


def set_detector(fn: DetectorFn | None) -> DetectorFn:
    """Replace the active detector (tests). Pass None to restore Haar default."""
    global _detector
    prev = _detector
    _detector = fn if fn is not None else detect_faces_haar
    return prev


def get_detector() -> DetectorFn:
    return _detector


def text_person_boost(
    *,
    alt: str = "",
    title: str = "",
    figcaption: str = "",
    caption: str = "",
    nearby_text: str = "",
    filename: str = "",
) -> float:
    """0..0.25 soft boost from local text metadata. Never sets is_human alone."""
    blob = " ".join(
        filter(None, [alt, title, figcaption, caption, nearby_text, filename])
    )
    if not blob:
        return 0.0
    hits = len(_PERSON_VOCAB_RE.findall(blob))
    name_hits = len(_NAME_PAIR_RE.findall(blob))
    score = min(0.25, 0.06 * hits + 0.04 * min(2, name_hits))
    return float(score)


def score_human(
    detection: DetectionResult,
    *,
    text_boost: float = 0.0,
) -> tuple[float, bool]:
    """Return (people_score 0..1, is_human).

    ``is_human`` requires at least one visual face detection — text alone
    cannot flip it.
    """
    is_human = detection.face_count > 0 and detection.detector not in (
        "unavailable",
        "none",
    )
    if detection.visual_error and detection.face_count == 0:
        # Detector failed / unavailable — score from text only (capped), never is_human.
        return min(0.35, float(text_boost)), False

    base = 0.0
    if detection.face_count > 0:
        base = 0.45 + min(0.35, 0.12 * detection.face_count)
        base += min(0.20, detection.largest_face_ratio * 0.8)
    score = min(1.0, base + float(text_boost or 0.0))
    if not is_human:
        score = min(score, 0.35)
    return float(score), bool(is_human)


# ── focus category registry ──────────────────────────────────────────


@dataclass
class FocusCategory:
    name: str
    score: Callable[..., FocusResult]
    description: str = ""


def _score_human_focus(
    data: bytes,
    *,
    meta: dict | None = None,
    detection: DetectionResult | None = None,
) -> FocusResult:
    meta = meta or {}
    det = detection if detection is not None else _detector(data)
    boost = text_person_boost(
        alt=meta.get("alt") or "",
        title=meta.get("title") or "",
        figcaption=meta.get("figcaption") or "",
        caption=meta.get("caption") or "",
        nearby_text=meta.get("nearby_text") or "",
        filename=meta.get("filename") or "",
    )
    people_score, is_human = score_human(det, text_boost=boost)
    hit = is_human or people_score >= 0.55
    return FocusResult(
        focus="human",
        focus_score=people_score,
        focus_hit=hit,
        face_count=det.face_count,
        face_boxes=[b.as_dict() for b in det.face_boxes],
        largest_face_ratio=det.largest_face_ratio,
        is_human=is_human,
        people_score=people_score,
        detector=det.detector,
        visual_error=det.visual_error,
        text_boost=boost,
    )


def _keyword_scaffold(
    name: str,
    patterns: tuple[str, ...],
) -> Callable[..., FocusResult]:
    """Minimal keyword-only focus — scaffold for furniture/aesthetics/logos."""
    cre = re.compile("|".join(patterns), re.IGNORECASE) if patterns else None

    def _score(
        data: bytes,
        *,
        meta: dict | None = None,
        detection: DetectionResult | None = None,
    ) -> FocusResult:
        meta = meta or {}
        blob = " ".join(
            filter(
                None,
                [
                    meta.get("alt") or "",
                    meta.get("title") or "",
                    meta.get("filename") or "",
                    meta.get("nearby_text") or "",
                ],
            )
        )
        hits = len(cre.findall(blob)) if cre and blob else 0
        score = min(1.0, 0.2 * hits)
        det = detection or DetectionResult(detector="none")
        return FocusResult(
            focus=name,
            focus_score=score,
            focus_hit=score >= 0.4,
            face_count=det.face_count,
            face_boxes=[b.as_dict() for b in det.face_boxes],
            largest_face_ratio=det.largest_face_ratio,
            is_human=False,
            people_score=0.0,
            detector=det.detector or "keyword",
            visual_error=det.visual_error,
        )

    return _score


FOCUS_REGISTRY: dict[str, FocusCategory] = {
    "human": FocusCategory(
        name="human",
        score=_score_human_focus,
        description="Prefer faces / people (OpenCV Haar + text soft boost)",
    ),
    "furniture": FocusCategory(
        name="furniture",
        score=_keyword_scaffold(
            "furniture",
            (r"\blogo\b", r"\bicon\b", r"\bsprite\b", r"\bfavicon\b", r"\bui\b"),
        ),
        description="Scaffold: UI chrome / logos (keyword only)",
    ),
    "aesthetics": FocusCategory(
        name="aesthetics",
        score=_keyword_scaffold(
            "aesthetics",
            (r"\bart\b", r"\bpainting\b", r"\blandscape\b", r"\babstract\b", r"\bdesign\b"),
        ),
        description="Scaffold: aesthetic / art imagery (keyword only)",
    ),
    "logos": FocusCategory(
        name="logos",
        score=_keyword_scaffold(
            "logos",
            (r"\blogo\b", r"brandmark", r"wordmark", r"\bbrand\b"),
        ),
        description="Scaffold: brand logos (keyword only)",
    ),
}


def current_focus() -> str:
    raw = (os.environ.get("IMAGE_HARVEST_FOCUS") or "human").strip().lower()
    if raw not in FOCUS_REGISTRY:
        return "human"
    return raw


def focus_hit_threshold() -> float:
    raw = os.environ.get("IMAGE_HARVEST_FOCUS_HIT_THRESHOLD")
    if raw is None or raw.strip() == "":
        return 0.55
    try:
        return float(raw)
    except ValueError:
        return 0.55


def analyze_image(
    data: bytes,
    *,
    focus: str | None = None,
    meta: dict | None = None,
    detector: DetectorFn | None = None,
) -> FocusResult:
    """Run focus analysis on image bytes. Never raises."""
    name = (focus or current_focus()).strip().lower()
    cat = FOCUS_REGISTRY.get(name) or FOCUS_REGISTRY["human"]
    det_fn = detector or _detector
    try:
        detection = det_fn(data)
    except Exception as exc:
        detection = DetectionResult(detector="error", visual_error=str(exc)[:200])
    try:
        result = cat.score(data, meta=meta or {}, detection=detection)
    except Exception as exc:
        return FocusResult(
            focus=name,
            focus_score=0.0,
            focus_hit=False,
            face_count=0,
            face_boxes=[],
            largest_face_ratio=0.0,
            is_human=False,
            people_score=0.0,
            detector=detection.detector,
            visual_error=str(exc)[:200],
        )
    # Recompute focus_hit against configurable threshold for human.
    if result.focus == "human":
        result.focus_hit = result.is_human or result.people_score >= focus_hit_threshold()
    return result
