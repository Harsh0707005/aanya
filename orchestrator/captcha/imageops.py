"""Pure, network-free image operations for CAPTCHA solving: grid<->viewport
math, numbered-overlay drawing, frame dedup/stillness detection, and Class-2
motion analysis (background subtraction -> connected components -> track
linking -> per-track features -> rule-based pick).

Deliberately kept free of any vision/network call so this whole module is
unit-testable offline (see orchestrator/tools/tests/test_captcha.py) — vision
prompts live in vision_prompts.py, and the actual `vision.analyze()` calls
live in solve.py.
"""
from __future__ import annotations

import io
from dataclasses import dataclass, field

import numpy as np
from PIL import Image, ImageDraw, ImageFont

_TRACK_COLORS = [
    (230, 25, 75), (60, 180, 75), (0, 130, 200),
    (245, 130, 48), (145, 30, 180), (70, 200, 200),
]

_FONT_CANDIDATES = (
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "Arial Bold.ttf",
    "Arial.ttf",
    "DejaVuSans-Bold.ttf",
)


# ---------------------------------------------------------------------------
# Grid <-> viewport mapping
# ---------------------------------------------------------------------------


def index_to_cell(index: int, rows: int, cols: int) -> tuple[int, int]:
    """1-based cell index (reading order: left-to-right, then top-to-bottom)
    -> 0-based (row, col)."""
    if index < 1 or index > rows * cols:
        raise ValueError(f"index {index} out of range for a {rows}x{cols} grid")
    i0 = index - 1
    return i0 // cols, i0 % cols


def cell_to_viewport(
    row: int,
    col: int,
    rows: int,
    cols: int,
    iframe_rect: dict,
    canvas_rect: dict,
) -> tuple[float, float]:
    """Center of grid cell (row, col), in PAGE VIEWPORT coordinates, given
    the challenge iframe's rect (host-page-relative, from detect.py) and the
    canvas's rect (relative to the iframe's OWN document, read via CDP inside
    the challenge frame). The clickable area is the full canvas divided
    evenly into `rows` x `cols` cells — verified live: clicking the computed
    center of (row=1, col=1) on a 4x4 grid landed the selection mark at image
    fractions (0.375, 0.375), exactly that cell's center."""
    cell_w = canvas_rect["width"] / cols
    cell_h = canvas_rect["height"] / rows
    local_x = canvas_rect["x"] + (col + 0.5) * cell_w
    local_y = canvas_rect["y"] + (row + 0.5) * cell_h
    return iframe_rect["x"] + local_x, iframe_rect["y"] + local_y


def cell_click_point(
    row: int,
    col: int,
    rows: int,
    cols: int,
    iframe_rect: dict,
    canvas_rect: dict,
    bias: float = 0.22,
) -> tuple[float, float]:
    """Like `cell_to_viewport`, but offset from the cell's exact center by
    `cell_offset_fraction` so the click lands clearly INSIDE the cell rather
    than risking a seam (see `cell_offset_fraction`'s docstring for why).
    This is the point solve.py actually clicks for grid-selection challenges;
    `cell_to_viewport` itself is left returning the exact center since it's
    also the more natural function to reason about/test in isolation."""
    cx, cy = cell_to_viewport(row, col, rows, cols, iframe_rect, canvas_rect)
    dx, dy = cell_offset_fraction(row, col, bias=bias)
    cell_w = canvas_rect["width"] / cols
    cell_h = canvas_rect["height"] / rows
    return cx + dx * cell_w, cy + dy * cell_h


def cell_offset_fraction(row: int, col: int, bias: float = 0.22) -> tuple[float, float]:
    """Deterministic small offset (as a fraction of the cell's OWN width/
    height) from a grid cell's exact center, biased away from the shared
    edges/seams between adjacent cells. Verified live against a real
    animated hCaptcha challenge: a click at the exact geometric center of a
    4x4 canvas (the seam where four cells' borders meet) registered NO
    selection at all, while a click at 75%/75% of the same canvas — clearly
    inside a single cell — did. `cell_to_viewport` already computes true
    per-cell centers rather than the canvas's own center, so this is
    defense-in-depth (grid dimensions come from a vision model and can be
    slightly off) rather than a fix for that exact failure, but costs
    nothing and can only move a click further from a seam, never closer.
    The bias direction alternates by cell parity (row+col) purely so
    adjacent cells don't all bias toward the same screen corner — any
    consistent off-center direction fixes the underlying seam risk equally
    well."""
    dx = bias if (col % 2 == 0) else -bias
    dy = bias if (row % 2 == 0) else -bias
    return dx, dy


def retry_click_offset(attempt: int, base_px: float = 10.0) -> tuple[float, float]:
    """Small deterministic pixel offset applied on a click RETRY (attempt 2,
    3, ...) so a repeated click doesn't land on the exact same spot that
    already failed to register with hCaptcha — cycles through the four
    diagonal directions. `attempt` is 1-based; attempt 1 (the initial click,
    no retry yet) is expected to pass `attempt=1` and get (0, 0) from the
    caller simply not applying this offset at all, but calling it directly
    for attempt=1 is harmless (returns the first direction) since callers
    only apply the OFFSET returned here on attempt > 1."""
    directions = [(1, 1), (-1, 1), (1, -1), (-1, -1)]
    dx, dy = directions[(attempt - 1) % len(directions)]
    return dx * base_px, dy * base_px


@dataclass
class CellGeometry:
    rows: int
    cols: int
    cell_w: float
    cell_h: float

    def center(self, index: int) -> tuple[float, float]:
        row, col = index_to_cell(index, self.rows, self.cols)
        return (col + 0.5) * self.cell_w, (row + 0.5) * self.cell_h


# ---------------------------------------------------------------------------
# Upscale + numbered overlay
# ---------------------------------------------------------------------------


def upscale(img: Image.Image, factor: float = 2.5) -> Image.Image:
    if factor <= 1.0:
        return img
    w, h = img.size
    return img.resize((max(1, int(w * factor)), max(1, int(h * factor))), Image.LANCZOS)


def _load_font(size: int):
    size = max(10, int(size))
    for path in _FONT_CANDIDATES:
        try:
            return ImageFont.truetype(path, size)
        except Exception:  # noqa: BLE001 — try the next candidate
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _draw_label(draw: "ImageDraw.ImageDraw", text: str, cx: float, cy: float, font) -> None:
    try:
        bbox = draw.textbbox((0, 0), text, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    except Exception:  # noqa: BLE001
        tw, th = len(text) * 8, 12
    x, y = cx - tw / 2, cy - th / 2
    # White outline behind black text so the number reads over any background.
    for dx in (-2, -1, 0, 1, 2):
        for dy in (-2, -1, 0, 1, 2):
            if dx or dy:
                draw.text((x + dx, y + dy), text, font=font, fill=(255, 255, 255))
    draw.text((x, y), text, font=font, fill=(0, 0, 0))


def overlay_grid_numbers(img: Image.Image, rows: int, cols: int) -> tuple[Image.Image, CellGeometry]:
    """Draw red cell borders + big centered index numbers (1..rows*cols,
    reading order) onto a COPY of `img`. Returns (annotated_image, geometry)
    so a chosen index maps straight back to a pixel center on `img` (and from
    there, via cell_to_viewport, to real click coordinates)."""
    if rows < 1 or cols < 1:
        raise ValueError("rows and cols must both be >= 1")
    im = img.convert("RGB").copy()
    w, h = im.size
    cell_w, cell_h = w / cols, h / rows
    geom = CellGeometry(rows=rows, cols=cols, cell_w=cell_w, cell_h=cell_h)
    draw = ImageDraw.Draw(im)
    font = _load_font(int(min(cell_w, cell_h) * 0.35))
    border_width = max(2, int(min(cell_w, cell_h) * 0.02))
    for r in range(rows):
        for c in range(cols):
            x0, y0 = c * cell_w, r * cell_h
            x1, y1 = x0 + cell_w, y0 + cell_h
            draw.rectangle([x0, y0, x1, y1], outline=(255, 0, 0), width=border_width)
            idx = r * cols + c + 1
            _draw_label(draw, str(idx), x0 + cell_w / 2, y0 + cell_h / 2, font)
    return im, geom


# ---------------------------------------------------------------------------
# Frame dedup / stillness
# ---------------------------------------------------------------------------


def _to_array(png_bytes: bytes) -> np.ndarray:
    im = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    return np.asarray(im, dtype=np.int16)


def frame_diff_score(a: bytes, b: bytes) -> float:
    """Mean absolute per-pixel difference between two PNGs (0-255 scale)."""
    arr_a = _to_array(a)
    im_b = Image.open(io.BytesIO(b)).convert("RGB")
    if im_b.size != (arr_a.shape[1], arr_a.shape[0]):
        im_b = im_b.resize((arr_a.shape[1], arr_a.shape[0]))
    arr_b = np.asarray(im_b, dtype=np.int16)
    return float(np.mean(np.abs(arr_a - arr_b)))


def dedupe_frames(frames: list[bytes], threshold: float = 2.0) -> list[bytes]:
    """Keep only frames that differ meaningfully from the last KEPT frame."""
    if not frames:
        return []
    kept = [frames[0]]
    for f in frames[1:]:
        if frame_diff_score(kept[-1], f) >= threshold:
            kept.append(f)
    return kept


def is_static(frames: list[bytes], threshold: float = 2.0) -> bool:
    """True if fewer than 2 distinct frames survive deduping — nothing in
    the burst actually changed, i.e. a static challenge, not an animated one.
    Matches what was measured on the real hCaptcha demo: a 1.2s/10-frame
    burst on its static grid showed 0/10 frames differing."""
    return len(dedupe_frames(frames, threshold=threshold)) < 2


# ---------------------------------------------------------------------------
# Motion analysis (Class 2)
# ---------------------------------------------------------------------------


@dataclass
class Track:
    id: int
    centroids: list[tuple[float, float]] = field(default_factory=list)
    frame_indices: list[int] = field(default_factory=list)

    @property
    def n_frames(self) -> int:
        return len(self.centroids)

    def path_length(self) -> float:
        total = 0.0
        for (x0, y0), (x1, y1) in zip(self.centroids, self.centroids[1:]):
            total += ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
        return total

    def vertical_amplitude(self) -> float:
        ys = [c[1] for c in self.centroids]
        return (max(ys) - min(ys)) if ys else 0.0

    def mean_speed(self) -> float:
        if self.n_frames < 2:
            return 0.0
        return self.path_length() / (self.n_frames - 1)

    def net_direction(self) -> tuple[float, float]:
        if self.n_frames < 2:
            return (0.0, 0.0)
        x0, y0 = self.centroids[0]
        x1, y1 = self.centroids[-1]
        dx, dy = x1 - x0, y1 - y0
        mag = (dx ** 2 + dy ** 2) ** 0.5
        return (dx / mag, dy / mag) if mag > 1e-6 else (0.0, 0.0)

    def curvature(self) -> float:
        """Path length / net displacement — 1.0 for a straight line, larger
        for a wandering path, used as a "moves differently" signal."""
        if self.n_frames < 2:
            return 0.0
        disp = (
            (self.centroids[-1][0] - self.centroids[0][0]) ** 2
            + (self.centroids[-1][1] - self.centroids[0][1]) ** 2
        ) ** 0.5
        length = self.path_length()
        return length / disp if disp > 1e-6 else float(length > 0)


@dataclass
class MotionResult:
    tracks: list[Track] = field(default_factory=list)


def _to_gray(frame_bytes: bytes) -> np.ndarray:
    import cv2

    arr = _to_array(frame_bytes).astype(np.uint8)
    return cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)


def motion_analysis(
    frames: list[bytes],
    diff_threshold: int = 25,
    min_area: int = 15,
    max_link_distance: float = 60.0,
    min_track_frames: int = 3,
) -> MotionResult:
    """Temporal-median background -> per-frame absdiff+threshold ->
    morphological open/close -> connected components -> greedy
    nearest-centroid linking across frames into tracks.

    This is the PRIMARY decision mechanism for Class 2 (see
    vision_prompts.tiebreak_prompt / solve.py for when vision is used
    instead, only as a tie-break) — exact per-track speed/amplitude/
    curvature numbers are something classical CV measures far more reliably
    than a vision model eyeballing a handful of still frames.
    """
    import cv2

    if len(frames) < 3:
        return MotionResult(tracks=[])

    grays = [_to_gray(f) for f in frames]
    stack = np.stack(grays, axis=0).astype(np.float32)
    background = np.median(stack, axis=0)

    kernel = np.ones((3, 3), np.uint8)
    detections_per_frame: list[list[tuple[float, float]]] = []
    for gray in grays:
        diff = np.abs(gray.astype(np.float32) - background)
        mask = (diff > diff_threshold).astype(np.uint8) * 255
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel, iterations=1)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=2)
        n_labels, _labels, stats, centroids = cv2.connectedComponentsWithStats(mask, connectivity=8)
        dets = []
        for lbl in range(1, n_labels):  # label 0 is the background
            if stats[lbl, cv2.CC_STAT_AREA] >= min_area:
                cx, cy = centroids[lbl]
                dets.append((float(cx), float(cy)))
        detections_per_frame.append(dets)

    tracks: list[Track] = []
    open_tracks: list[Track] = []
    next_id = 0
    for frame_idx, dets in enumerate(detections_per_frame):
        used: set[int] = set()
        for track in open_tracks:
            if not dets:
                break
            last = track.centroids[-1]
            best_j, best_d = None, None
            for j, (x, y) in enumerate(dets):
                if j in used:
                    continue
                d = ((x - last[0]) ** 2 + (y - last[1]) ** 2) ** 0.5
                if d <= max_link_distance and (best_d is None or d < best_d):
                    best_j, best_d = j, d
            if best_j is not None:
                track.centroids.append(dets[best_j])
                track.frame_indices.append(frame_idx)
                used.add(best_j)
        for j, (x, y) in enumerate(dets):
            if j in used:
                continue
            t = Track(id=next_id, centroids=[(x, y)], frame_indices=[frame_idx])
            next_id += 1
            open_tracks.append(t)
            tracks.append(t)

    real_tracks = [t for t in tracks if t.n_frames >= min_track_frames]
    return MotionResult(tracks=real_tracks)


def _is_ambiguous(values: list[float], margin: float = 0.10) -> bool:
    """True if the top-1 and top-2 values are within `margin` (default 10%)
    of each other — the signal solve.py uses to fall back to a vision
    tie-break instead of trusting CV alone."""
    if len(values) < 2:
        return False
    top, second = sorted(values, reverse=True)[:2]
    if top <= 1e-9:
        return True
    return (top - second) / top < margin


def rank_movers(result: MotionResult, criterion: str) -> list["Track"]:
    """Every track in `result`, ordered BEST-to-WORST per `criterion` — the
    same ranking `pick_mover` uses to choose its single best guess:
    `rank_movers(result, criterion)[0]` is exactly `pick_mover`'s own CV
    choice (before any vision tie-break override; see `pick_mover`'s own
    ranking for the equivalent single-pick logic, kept independent here
    rather than refactored to share code, to avoid touching that
    already-tested path).

    Used when a caller wants to try SEVERAL ranked candidate positions in
    order rather than just the single top guess — see
    `solve._solve_animated`'s registration-verified candidate search: a
    live experiment showed clicks can land on background even when CV
    correctly ranked the right track first, if the animation moved the
    target on before the click actually registered. Falling back to the
    next-ranked track's position (rather than only ever retrying the same
    spot) is what that search needs this for.

    Ties are broken by original track order (stable sort), matching
    `pick_mover`'s own `np.argmax`-based tie-breaking (which also always
    keeps the first-encountered maximum) — so `rank_movers(...)[0]` and
    `pick_mover(...)[0]` never disagree on ties either.
    """
    tracks = result.tracks
    if not tracks:
        return []
    if criterion == "different":
        dirs = np.array([t.net_direction() for t in tracks])
        mean_dir = dirs.mean(axis=0)
        dists = [float(np.linalg.norm(np.array(t.net_direction()) - mean_dir)) for t in tracks]
        order = sorted(range(len(tracks)), key=lambda i: dists[i], reverse=True)
    else:
        key_fn = (lambda t: t.vertical_amplitude()) if criterion == "highest" else (lambda t: t.mean_speed())
        values = [key_fn(t) for t in tracks]
        order = sorted(range(len(tracks)), key=lambda i: values[i], reverse=True)
    return [tracks[i] for i in order]


def pick_mover(result: MotionResult, criterion: str) -> tuple["Track | None", dict]:
    """Rule-based pick per the parsed instruction. `criterion` is one of
    'fastest' (max mean speed), 'highest' (max vertical amplitude), or
    'different' (direction outlier vs the group). Returns
    (chosen_track_or_None, debug_info); debug_info always carries per-track
    numbers for solve.py to log or feed into a tie-break prompt, plus an
    `ambiguous` flag."""
    tracks = result.tracks
    info: dict = {"tracks": []}
    if not tracks:
        return None, info

    rows = [
        {
            "id": t.id,
            "n_frames": t.n_frames,
            "path_length": t.path_length(),
            "mean_speed": t.mean_speed(),
            "vertical_amplitude": t.vertical_amplitude(),
            "curvature": t.curvature(),
            "direction": t.net_direction(),
            "last_centroid": t.centroids[-1],
        }
        for t in tracks
    ]
    info["tracks"] = rows

    if criterion == "different":
        dirs = np.array([r["direction"] for r in rows])
        mean_dir = dirs.mean(axis=0)
        dists = np.linalg.norm(dirs - mean_dir, axis=1)
        best_idx = int(np.argmax(dists))
        info["ambiguous"] = _is_ambiguous([float(d) for d in dists])
        chosen = tracks[best_idx]
        info["chosen_id"] = chosen.id
        return chosen, info

    key = "vertical_amplitude" if criterion == "highest" else "mean_speed"
    values = [r[key] for r in rows]
    best_idx = int(np.argmax(values))
    info["ambiguous"] = _is_ambiguous(values)
    chosen = tracks[best_idx]
    info["chosen_id"] = chosen.id
    return chosen, info


def build_tiebreak_composite(
    frames: list[bytes],
    result: MotionResult,
    labels: dict[int, str] | None = None,
) -> Image.Image:
    """Composite = last frame + each track's trail as a colored polyline + a
    tight bbox + a big letter label. Fed to vision ONLY as a tie-break when
    the CV pick is ambiguous — never as the primary Class-2 mechanism (a raw
    contact sheet of stills is known-weak, ~55-65% per docs/captcha.md)."""
    base = Image.open(io.BytesIO(frames[-1])).convert("RGB")
    im = base.copy()
    draw = ImageDraw.Draw(im)
    labels = labels or {}
    font = _load_font(max(16, im.size[1] // 20))
    for i, track in enumerate(result.tracks):
        color = _TRACK_COLORS[i % len(_TRACK_COLORS)]
        pts = list(track.centroids)
        if len(pts) >= 2:
            draw.line(pts, fill=color, width=3)
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        pad = 12
        bbox = [min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad]
        draw.rectangle(bbox, outline=color, width=3)
        label = labels.get(track.id, chr(ord("A") + i))
        lx, ly = bbox[0], max(0, bbox[1] - font.size - 4)
        draw.rectangle([lx, ly, lx + font.size, ly + font.size], fill=color)
        draw.text((lx + 3, ly), label, font=font, fill=(255, 255, 255))
    return im
