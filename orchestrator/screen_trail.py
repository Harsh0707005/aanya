"""Pointer trail: geometry, enclosure, and a legible burn into a PNG.

Pure module. No AppKit. The live overlay lives in ``screen_probe`` and only
calls in here. Every entry point degrades to the input unchanged and does
not raise — a broken trail must never take down a screen capture.

Samples are screen points, top-left origin, the same space as
``screencapture -R`` and the context card. ``t_ms`` on ``points()`` is
relative to the wake instant (negative = the user lined the cursor up
before speaking).

Dwell weight mirrors ``desktop/lib/screen-context.js`` ``analyzePointerPath``:
a run that stays within ``DWELL_RADIUS_PT`` for at least ``DWELL_MIN_MS``
has ``weight = min(1, duration / (4 * dwell_min))``. A fast pass is only
the faint transit weight. The picture uses that: one continuous smoothed
stroke whose WEIGHT is the dwell — a bolder segment where the user
lingered, never a blob or a separate marker.

``AANYA_SCREEN_TRAIL=0`` (or false/no/off) disables the burn. Default is on,
matching ``flash.flash_wanted``.
"""

from __future__ import annotations

import io
import math
import os
from dataclasses import dataclass

# Same numbers as analyzePointerPath in desktop/lib/screen-context.js.
DWELL_RADIUS_PT = 24.0
DWELL_MIN_MS = 400.0
DWELL_SATURATE_MULT = 4.0
TRANSIT_WEIGHT = 0.18

# A loop counts when the path returns near an earlier point, the loop is
# long enough to be a gesture, and the enclosed area is bigger than a
# scribble. Shared with the JS port (ENCLOSE_* in screen-context.js).
ENCLOSE_CLOSE_PT = 40.0
ENCLOSE_MIN_PATH_PT = 100.0
ENCLOSE_MIN_AREA = 1800.0
ENCLOSE_MIN_POINTS = 8
ENCLOSE_MAX_VERTS = 64

# Stroke alpha sits in the 55–70% band so text underneath stays readable.
# Pre-wake is a different HUE of the same solid stroke — never dashes, never
# a dotted colour change; speech is amber.
_DURING_RGB = (232, 148, 42)
_PRE_RGB = (64, 128, 210)
_DURING_ALPHA = 168  # ~66%
_PRE_ALPHA = 150  # ~59%
_INTERIOR_ALPHA = 38


def trail_wanted() -> bool:
    """Default ON. ``AANYA_SCREEN_TRAIL=0/false/no/off`` disables."""
    return os.environ.get("AANYA_SCREEN_TRAIL", "").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


@dataclass
class TrailPoint:
    x: float
    y: float
    t_ms: float
    display_id: int | None = None
    click: bool = False
    weight: float = TRANSIT_WEIGHT


def _finite(value, default=None):
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(n):
        return default
    return n


def _dist(a, b) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _as_xy(p) -> tuple[float, float]:
    if isinstance(p, TrailPoint):
        return p.x, p.y
    if isinstance(p, dict):
        return float(p["x"]), float(p["y"])
    return float(p[0]), float(p[1])


def _shoelace(pts: list[tuple[float, float]]) -> float:
    area = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        area += x1 * y2 - x2 * y1
    return abs(area) / 2.0


def _path_length(pts: list[tuple[float, float]]) -> float:
    total = 0.0
    for i in range(1, len(pts)):
        total += _dist(pts[i], pts[i - 1])
    return total


def _simplify(pts: list[tuple[float, float]], max_n: int = ENCLOSE_MAX_VERTS) -> list[tuple[float, float]]:
    if len(pts) <= max_n:
        return list(pts)
    step = (len(pts) - 1) / float(max_n - 1)
    out = []
    seen = set()
    for i in range(max_n):
        idx = int(round(i * step))
        idx = max(0, min(len(pts) - 1, idx))
        if idx in seen:
            continue
        seen.add(idx)
        out.append(pts[idx])
    if pts[-1] not in out:
        out.append(pts[-1])
    return out


def point_in_polygon(x: float, y: float, polygon) -> bool:
    """True when ``(x, y)`` is inside the ordered polygon, edges included.

    A centre sitting on the stroke still counts — that item is in the
    region the user circled. ``polygon`` items are ``{x, y}``, ``(x, y)``,
    or ``TrailPoint``.
    """
    try:
        pts = [_as_xy(p) for p in (polygon or [])]
    except (TypeError, ValueError, KeyError):
        return False
    if len(pts) < 3:
        return False
    # On-edge (or within 1.5pt) counts as inside.
    for i in range(len(pts)):
        ax, ay = pts[i]
        bx, by = pts[(i + 1) % len(pts)]
        dx, dy = bx - ax, by - ay
        length = math.hypot(dx, dy) or 1.0
        t = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / (length * length)))
        if math.hypot(x - (ax + t * dx), y - (ay + t * dy)) <= 1.5:
            return True
    inside = False
    j = len(pts) - 1
    for i in range(len(pts)):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > y) != (yj > y):
            denom = (yj - yi) or 1e-12
            if x < (xj - xi) * (y - yi) / denom + xi:
                inside = not inside
        j = i
    return inside


def _intersect_rect(a: dict, b: dict) -> dict | None:
    x0 = max(a["x"], b["x"])
    y0 = max(a["y"], b["y"])
    x1 = min(a["x"] + a["w"], b["x"] + b["w"])
    y1 = min(a["y"] + a["h"], b["y"] + b["h"])
    if x1 <= x0 or y1 <= y0:
        return None
    return {"x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0}


class TrailModel:
    """Ordered pointer samples for one voice turn."""

    def __init__(self) -> None:
        self._samples: list[TrailPoint] = []
        self.t0: float | None = None

    def add(self, x, y, t_ms, display_id=None, click: bool = False) -> None:
        try:
            fx = _finite(x)
            fy = _finite(y)
            ft = _finite(t_ms)
            if fx is None or fy is None or ft is None:
                return
            did = None
            if display_id is not None and display_id != "":
                try:
                    did = int(display_id)
                except (TypeError, ValueError):
                    did = None
            self._samples.append(TrailPoint(
                x=fx, y=fy, t_ms=ft, display_id=did, click=bool(click),
            ))
            # Match the collector's sample cap so a stuck sampler cannot grow.
            if len(self._samples) > 480:
                del self._samples[: len(self._samples) - 480]
            self._apply_weights()
        except Exception:
            return

    def set_wake(self, t0) -> None:
        try:
            self.t0 = None if t0 is None else _finite(t0)
        except Exception:
            self.t0 = None

    def start_fresh_at_wake(self) -> None:
        """Forget everything sampled before the wake.

        A turn's annotation begins when the user starts speaking. The one
        pre-wake sample nearest the wake survives, re-timed to the wake, so a
        user who parked the cursor on the target and then spoke still gets a
        mark there. Needs ``set_wake`` first.
        """
        try:
            if self.t0 is None or not self._samples:
                return
            t0 = self.t0
            last_pre = None
            keep = []
            for s in self._samples:
                if s.t_ms < t0:
                    last_pre = s
                else:
                    keep.append(s)
            if last_pre is not None:
                keep.insert(0, TrailPoint(
                    x=last_pre.x, y=last_pre.y, t_ms=t0,
                    display_id=last_pre.display_id, click=False,
                ))
            self._samples = keep
            self._apply_weights()
        except Exception:
            return

    def __len__(self) -> int:
        return len(self._samples)

    def points(self, t0=None) -> list[TrailPoint]:
        """Copies with ``t_ms`` relative to the wake instant.

        ``t0`` overrides the stored wake. With no wake at all, timestamps
        are returned unchanged (callers that already stored relative times
        pass ``set_wake(0)``).
        """
        try:
            origin = self.t0 if t0 is None else _finite(t0)
            out = []
            for s in self._samples:
                rel = s.t_ms if origin is None else s.t_ms - origin
                out.append(TrailPoint(
                    x=s.x, y=s.y, t_ms=rel, display_id=s.display_id,
                    click=s.click, weight=s.weight,
                ))
            return out
        except Exception:
            return []

    def bbox(self, expand_pt: float = 0.0, clip: dict | None = None) -> dict | None:
        """Bounding box of the whole trail, expanded, then clipped.

        Returns ``{x, y, w, h}`` in screen points, or None when empty or
        when the clip removes the box entirely.
        """
        try:
            if not self._samples:
                return None
            pad = _finite(expand_pt, 0.0) or 0.0
            min_x = min(s.x for s in self._samples) - pad
            min_y = min(s.y for s in self._samples) - pad
            max_x = max(s.x for s in self._samples) + pad
            max_y = max(s.y for s in self._samples) + pad
            rect = {"x": min_x, "y": min_y, "w": max_x - min_x, "h": max_y - min_y}
            if clip:
                cb = {
                    "x": float(clip["x"]),
                    "y": float(clip["y"]),
                    "w": float(clip["w"]),
                    "h": float(clip["h"]),
                }
                rect = _intersect_rect(rect, cb)
            return rect
        except Exception:
            return None

    def split_segments(self) -> tuple[list[TrailPoint], list[TrailPoint]]:
        """``(pre_wake, during_speech)``.

        Before ``set_wake``, everything sampled so far is the lineup
        (pre-wake). After it, ``t < 0`` is pre-wake and ``t >= 0`` is speech.
        """
        try:
            rel = self.points()
            if self.t0 is None:
                return rel, []
            pre = [p for p in rel if p.t_ms < 0]
            during = [p for p in rel if p.t_ms >= 0]
            return pre, during
        except Exception:
            return [], []

    def weight_of(self, point) -> float:
        try:
            if isinstance(point, TrailPoint):
                return float(point.weight)
            x, y = _as_xy(point)
            best = None
            best_d = None
            for s in self._samples:
                d = math.hypot(s.x - x, s.y - y)
                if best is None or d < best_d:
                    best = s
                    best_d = d
            if best is None:
                return TRANSIT_WEIGHT
            return float(best.weight)
        except Exception:
            return TRANSIT_WEIGHT

    def detect_enclosure(self) -> list[dict] | None:
        """Ordered polygon of the enclosed interior, or None.

        The path has to come back near an earlier point (a closed gesture)
        and enclose a meaningful area. An open sweep returns None. The
        polygon is the loop itself, thinned to ``ENCLOSE_MAX_VERTS``, in
        path order — not a convex hull, so a concave lasso keeps its shape.
        """
        try:
            raw = [(s.x, s.y) for s in self._samples]
            if len(raw) < ENCLOSE_MIN_POINTS:
                return None
            best = None
            n = len(raw)
            for j in range(n):
                for i in range(j):
                    if (j - i + 1) < ENCLOSE_MIN_POINTS:
                        continue
                    if _dist(raw[i], raw[j]) > ENCLOSE_CLOSE_PT:
                        continue
                    loop = raw[i:j + 1]
                    if _path_length(loop) < ENCLOSE_MIN_PATH_PT:
                        continue
                    area = _shoelace(loop)
                    if area < ENCLOSE_MIN_AREA:
                        continue
                    if best is None or area > best[0]:
                        best = (area, loop)
            if best is None:
                return None
            simple = _simplify(best[1])
            return [{"x": x, "y": y} for x, y in simple]
        except Exception:
            return None

    def _apply_weights(self) -> None:
        """Stamp dwell weight onto samples that sit in a dwell run."""
        samples = self._samples
        for s in samples:
            s.weight = TRANSIT_WEIGHT
        i = 0
        n = len(samples)
        while i < n:
            j = i
            sx = samples[i].x
            sy = samples[i].y
            count = 1
            while j + 1 < n:
                nxt = samples[j + 1]
                cx = sx / count
                cy = sy / count
                if math.hypot(nxt.x - cx, nxt.y - cy) > DWELL_RADIUS_PT:
                    break
                j += 1
                sx += nxt.x
                sy += nxt.y
                count += 1
            dur = samples[j].t_ms - samples[i].t_ms
            if dur >= DWELL_MIN_MS and count >= 2:
                weight = min(1.0, dur / (DWELL_SATURATE_MULT * DWELL_MIN_MS))
                for k in range(i, j + 1):
                    samples[k].weight = weight
                i = j + 1
            else:
                i += 1


def _bounds_dict(bounds) -> dict | None:
    if bounds is None:
        return None
    try:
        if isinstance(bounds, dict):
            x = float(bounds.get("x", 0) or 0)
            y = float(bounds.get("y", 0) or 0)
            w = float(bounds.get("w", 0) or 0)
            h = float(bounds.get("h", 0) or 0)
        else:
            x, y, w, h = (float(v) for v in bounds)
        if w == 0 and h == 0:
            return {"x": x, "y": y, "w": 0.0, "h": 0.0}
        return {"x": x, "y": y, "w": w, "h": h}
    except (TypeError, ValueError):
        return None


def point_to_pixel(x: float, y: float, bounds: dict, width_px: float) -> tuple[float, float]:
    """Screen point -> image pixel using ``width_px / bounds.w`` on both axes.

    That is the ratio the OCR path uses (``png_width / bounds.width``), so a
    Retina capture (scale 2) lands the mark at twice the point.
    """
    bw = float(bounds.get("w") or 0) or 1.0
    ratio = float(width_px) / bw
    return (
        (float(x) - float(bounds.get("x", 0))) * ratio,
        (float(y) - float(bounds.get("y", 0))) * ratio,
    )


def _mapping_from(mapping) -> dict:
    if callable(mapping):
        return {"fn": mapping}
    if not isinstance(mapping, dict):
        return {}
    return mapping


def _pixel_of(x, y, mapping: dict, bounds, width_px) -> tuple[float, float]:
    fn = mapping.get("fn") if isinstance(mapping, dict) else None
    if fn is not None:
        px, py = fn(x, y)
        return float(px), float(py)
    return point_to_pixel(x, y, bounds, width_px)


def _on_display(point: TrailPoint, display_id) -> bool:
    if display_id is None or point.display_id is None:
        return True
    try:
        return int(point.display_id) == int(display_id)
    except (TypeError, ValueError):
        return True


# ── The pen stroke ───────────────────────────────────────────────
# ONE continuous, smoothed path. Dwell is expressed as stroke WEIGHT
# along that single path — never as a blob, a halo, or a marker of its
# own, and never as a colour that alternates point by point.
STROKE_MIN_PT = 1.8
STROKE_MAX_PT = 5.0
SMOOTH_STEP_PT = 2.2
SMOOTH_MAX_PER_SPAN = 24
SMOOTH_WEIGHT_RADIUS = 2
SMOOTH_MIN_STEP_PT = 1.2
SMOOTH_CLUSTER_PT = 4.0
CAP_STEPS = 5
_MAX_SUPERSAMPLE_PX = 4_000_000


def _clamp01(v: float) -> float:
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


def stroke_t(weight) -> float:
    """Normalise a sample weight: 0 = fast transit, 1 = saturated dwell."""
    w = _finite(weight, TRANSIT_WEIGHT)
    if w is None:
        w = TRANSIT_WEIGHT
    span = 1.0 - TRANSIT_WEIGHT
    if span <= 0:
        return 0.0
    return _clamp01((w - TRANSIT_WEIGHT) / span)


def stroke_width_pt(weight) -> float:
    """Stroke width in points for a sample: transit thin, dwell bold."""
    return STROKE_MIN_PT + (STROKE_MAX_PT - STROKE_MIN_PT) * stroke_t(weight)


def smooth_weights(weights, radius: int = SMOOTH_WEIGHT_RADIUS) -> list[float]:
    """Moving average so the transit↔dwell width change eases in and out."""
    try:
        vals = [float(w) for w in weights]
    except (TypeError, ValueError):
        return [TRANSIT_WEIGHT for _ in weights]
    n = len(vals)
    if n == 0 or radius <= 0:
        return vals
    out = []
    for i in range(n):
        lo = max(0, i - radius)
        hi = min(n - 1, i + radius)
        out.append(sum(vals[lo:hi + 1]) / float(hi - lo + 1))
    return out


def _collapse_holds(raw, radius: float = SMOOTH_CLUSTER_PT):
    """Fold a held cursor's jitter into one point.

    A hand resting on a mouse never holds still: it jitters by a pixel or two
    for a second. Splined literally, that reads as a zigzag of beads. Any run
    of samples that all stay within ``radius`` of the run's centroid IS a hold,
    so it becomes that centroid — one point, carrying the biggest weight the
    hold reached. The stroke then gets heavier exactly where the user
    lingered, instead of wiggling. A genuine transit moves farther than
    ``radius`` per step, so it is untouched.
    """
    out = []
    i = 0
    n = len(raw)
    while i < n:
        j = i
        sx = sy = 0.0
        while j < n:
            nx = (sx + raw[j][0]) / (j - i + 1)
            ny = (sy + raw[j][1]) / (j - i + 1)
            if j > i and math.hypot(raw[j][0] - nx, raw[j][1] - ny) > radius:
                break
            # every point so far must stay inside the growing cluster
            if any(math.hypot(q[0] - nx, q[1] - ny) > radius for q in raw[i:j + 1]):
                break
            sx += raw[j][0]
            sy += raw[j][1]
            j += 1
        span = raw[i:j]
        cx = sum(q[0] for q in span) / len(span)
        cy = sum(q[1] for q in span) / len(span)
        out.append((cx, cy, max(q[2] for q in span), span[0][3]))
        i = j
    return out


def _catmull(p0, p1, p2, p3, t: float) -> tuple[float, float]:
    """Catmull-Rom point between p1 and p2 (uniform, tension 0.5)."""
    t2 = t * t
    t3 = t2 * t
    x = 0.5 * ((2 * p1[0]) + (-p0[0] + p2[0]) * t
               + (2 * p0[0] - 5 * p1[0] + 4 * p2[0] - p3[0]) * t2
               + (-p0[0] + 3 * p1[0] - 3 * p2[0] + p3[0]) * t3)
    y = 0.5 * ((2 * p1[1]) + (-p0[1] + p2[1]) * t
               + (2 * p0[1] - 5 * p1[1] + 4 * p2[1] - p3[1]) * t2
               + (-p0[1] + 3 * p1[1] - 3 * p2[1] + p3[1]) * t3)
    return x, y


def _unit(dx: float, dy: float) -> tuple[float, float]:
    length = math.hypot(dx, dy) or 1.0
    return dx / length, dy / length


def _arc(center, normal, tangent, r: float, steps: int) -> list[tuple[float, float]]:
    """Interior points of a round cap: +normal → -normal, through +tangent."""
    out = []
    steps = max(2, int(steps))
    for k in range(1, steps):
        a = math.pi * k / float(steps)
        ca, sa = math.cos(a), math.sin(a)
        out.append((
            center[0] + r * (ca * normal[0] + sa * tangent[0]),
            center[1] + r * (ca * normal[1] + sa * tangent[1]),
        ))
    return out


def smooth_polyline(points, *, step_pt: float = SMOOTH_STEP_PT,
                    max_per_span: int = SMOOTH_MAX_PER_SPAN):
    """One dense, smoothed polyline through the samples.

    ``points`` items are ``(x, y, weight)`` or ``(x, y, weight, payload)``.
    Returns ``(x, y, weight, payload)`` tuples. A Catmull-Rom spline runs
    through the samples, so the corner between two samples becomes a curve —
    the result reads as one drawn stroke, not a polyline that kinks at every
    sample. Weights are smoothed and interpolated along the way, so a dwell
    reads as the stroke getting heavier where the user lingered. Never raises;
    on any failure the input points are returned unchanged.
    """
    try:
        raw = []
        for p in points:
            x = _finite(p[0])
            y = _finite(p[1])
            if x is None or y is None:
                continue
            w = _finite(p[2], TRANSIT_WEIGHT)
            raw.append((x, y, TRANSIT_WEIGHT if w is None else w,
                        p[3] if len(p) > 3 else None))
        dedup = []
        for q in raw:
            if dedup and _dist((q[0], q[1]), (dedup[-1][0], dedup[-1][1])) < SMOOTH_MIN_STEP_PT:
                continue  # idle jitter: a still cursor must not wiggle the pen
            dedup.append(q)
        if len(dedup) < 2:
            return [(q[0], q[1], q[2], q[3]) for q in dedup]
        dedup = _collapse_holds(dedup)
        if len(dedup) < 2:
            return [(q[0], q[1], q[2], q[3]) for q in dedup]
        ws = [q[2] for q in dedup]
        pts = [(q[0], q[1]) for q in dedup]
        pay = [q[3] for q in dedup]
        n = len(pts)
        out = []
        for i in range(n - 1):
            p0 = pts[i - 1] if i > 0 else pts[0]
            p1 = pts[i]
            p2 = pts[i + 1]
            p3 = pts[i + 2] if i + 2 < n else pts[n - 1]
            span = _dist(p1, p2)
            steps = max(1, min(int(max_per_span), int(math.ceil(span / max(step_pt, 0.5)))) )
            for s in range(steps):
                t = s / float(steps)
                x, y = _catmull(p0, p1, p2, p3, t)
                out.append((x, y, ws[i] + (ws[i + 1] - ws[i]) * t, pay[i]))
        out.append((pts[-1][0], pts[-1][1], ws[-1], pay[-1]))
        # Ease the width in DENSE space (~SMOOTH_STEP_PT per step), not in
        # sample space. Samples can be tens of points apart, so averaging
        # there would drag a short hold's weight down over a long stretch of
        # transit — a 1.4s hold has to stay bold.
        eased = smooth_weights([q[2] for q in out])
        return [(out[i][0], out[i][1], eased[i], out[i][3]) for i in range(len(out))]
    except Exception:
        try:
            return [
                (float(p[0]), float(p[1]), float(p[2]), p[3] if len(p) > 3 else None)
                for p in points
            ]
        except Exception:
            return []


def group_runs(densified, key_of):
    """Split a densified polyline into consecutive runs of equal key.

    Every run after the first starts at the previous run's last point, so a
    key change (colour, weight) never leaves a gap in the stroke. Runs with
    fewer than two points are dropped — there is nothing to draw.
    """
    runs = []
    for q in densified:
        try:
            k = key_of(q)
        except Exception:
            k = None
        if runs and runs[-1][0] == k:
            runs[-1][1].append(q)
        elif runs:
            runs.append((k, [runs[-1][1][-1], q]))
        else:
            runs.append((k, [q]))
    return [(k, pts) for k, pts in runs if len(pts) >= 2]


def _limit_half_widths(pts, half_w, margin: float = 0.7) -> list[float]:
    """Thin the stroke through a hairpin so its pieces cannot fold."""
    out = [max(0.2, float(v)) for v in half_w]
    n = len(pts)
    if n < 3:
        return out
    for i in range(1, n - 1):
        ax, ay = pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]
        bx, by = pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]
        la = math.hypot(ax, ay)
        lb = math.hypot(bx, by)
        if la < 1e-6 or lb < 1e-6:
            continue
        cos_t = max(-1.0, min(1.0, (ax * bx + ay * by) / (la * lb)))
        theta = math.acos(cos_t)
        if theta <= 1e-3:
            continue
        limit = margin * min(la, lb) / theta
        if out[i] > limit:
            out[i] = max(0.2, limit)
    return out


def _disc_poly(center, r: float, steps: int) -> list[tuple[float, float]]:
    """A round cap. Two per stroke — never one per sample."""
    steps = max(4, int(steps) * 2)
    out = []
    for k in range(steps):
        a = 2.0 * math.pi * k / float(steps)
        out.append((center[0] + r * math.cos(a), center[1] + r * math.sin(a)))
    return out


def stroke_quads(pts, half_w, cap_steps: int = CAP_STEPS):
    """A stroke as convex pieces: one quad per sub-segment, plus two caps.

    Convex pieces cannot self-intersect, so a tight hand-drawn corner cannot
    punch a hole in the line (an offset outline can). Filling every piece at
    ONE alpha — an L mask for the burn, a single compound path for the live
    overlay — gives one smooth line with no seams and no per-sample disc.
    Only the two true ends carry a round cap.
    """
    n = len(pts)
    if n < 2:
        return []
    if isinstance(half_w, (int, float)):
        half_w = [float(half_w)] * n
    if len(half_w) != n:
        return []
    hw = _limit_half_widths(pts, half_w)
    normals = []
    for i in range(n):
        if i == 0:
            dx, dy = pts[1][0] - pts[0][0], pts[1][1] - pts[0][1]
        elif i == n - 1:
            dx, dy = pts[-1][0] - pts[-2][0], pts[-1][1] - pts[-2][1]
        else:
            dx, dy = pts[i + 1][0] - pts[i - 1][0], pts[i + 1][1] - pts[i - 1][1]
        nx, ny = _unit(dx, dy)
        normals.append((-ny, nx))
    out = []
    for i in range(n - 1):
        ax, ay = pts[i]
        bx, by = pts[i + 1]
        nx, ny = normals[i]
        mx, my = normals[i + 1]
        ha, hb = hw[i], hw[i + 1]
        out.append([
            (ax + nx * ha, ay + ny * ha),
            (bx + mx * hb, by + my * hb),
            (bx - mx * hb, by - my * hb),
            (ax - nx * ha, ay - ny * ha),
        ])
    out.append(_disc_poly(pts[0], hw[0], cap_steps))
    out.append(_disc_poly(pts[-1], hw[-1], cap_steps))
    return out


def render_trail(base_rgb_image, trail: TrailModel, mapping, *, display_id=None):
    """Draw ``trail`` into a copy of a PIL RGB (or RGBA) image.

    ONE continuous smoothed stroke through the samples, composited as a
    translucent layer over the page — never an opaque fill. Dwell is stroke
    WEIGHT along that path; there is no per-sample circle, halo or marker.
    Pre-wake and speech keep different hues, changing once at the wake instant
    so the colour never alternates point by point. An enclosure gets its
    closed loop plus a faint interior tint. Returns the original image object
    unchanged when there is nothing to draw.
    """
    try:
        if trail is None or len(trail) == 0 or not trail_wanted():
            return base_rgb_image
        from PIL import Image, ImageDraw

        spec = _mapping_from(mapping)
        bounds = _bounds_dict(spec.get("bounds_pt") or spec.get("bounds"))
        width_px = spec.get("width_px") or getattr(base_rgb_image, "width", None)
        if bounds is None or not width_px:
            return base_rgb_image
        did = display_id if display_id is not None else spec.get("display_id")

        base = base_rgb_image.convert("RGBA")
        w0, h0 = base.size
        # Supersample the stroke and average down: an anti-aliased pen line.
        ss = 2 if (w0 * h0) <= _MAX_SUPERSAMPLE_PX else 1
        size = (w0 * ss, h0 * ss)
        masks = {0: Image.new("L", size, 0), 1: Image.new("L", size, 0)}
        draws = {0: ImageDraw.Draw(masks[0]), 1: ImageDraw.Draw(masks[1])}
        drew = False

        bw_pt = float(bounds.get("w") or 0) or 1.0
        ratio = min(3.0, max(1.0, float(width_px) / bw_pt))

        def map_xy(x, y):
            px, py = _pixel_of(x, y, spec, bounds, width_px)
            return px * ss, py * ss

        def to_px(p: TrailPoint):
            if not _on_display(p, did):
                return None
            return map_xy(p.x, p.y)

        enclosure = trail.detect_enclosure()
        if enclosure:
            # Enclosure vertices have no display id; map them all.
            poly = [map_xy(item["x"], item["y"]) for item in enclosure]
            if len(poly) >= 3:
                draws[1].polygon(poly, fill=_INTERIOR_ALPHA)
                for quad in stroke_quads(
                    poly + [poly[0]], stroke_width_pt(1.0) * ratio * ss / 2.0
                ):
                    draws[1].polygon(quad, fill=_DURING_ALPHA)
                drew = True

        origin = trail.t0
        runs: list[list] = []
        cur: list = []
        for p in trail.points():
            xy = to_px(p)
            if xy is None:
                # A gap (another display) must not streak across.
                if cur:
                    runs.append(cur)
                cur = []
                continue
            phase = 0 if (origin is not None and p.t_ms < 0) else 1
            cur.append((xy, p.weight, phase))
        if cur:
            runs.append(cur)

        for run in runs:
            if _paint_path(draws, run, ratio=ratio, ss=ss):
                drew = True
            elif len(run) == 1:
                # The cursor stayed put (a hover, then speech): a stroke needs two
                # points, so mark the spot itself with a dot and a ring.
                (cx, cy), _w, ph = run[0]
                r = max(4.0, stroke_width_pt(1.0) * ratio * ss)
                d = draws[ph]
                d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=_DURING_ALPHA)
                d.ellipse([cx - 3 * r, cy - 3 * r, cx + 3 * r, cy + 3 * r], outline=_DURING_ALPHA,
                          width=max(2, int(r * 0.5)))
                drew = True

        if not drew:
            return base_rgb_image
        overlay = Image.new("RGBA", (w0, h0), (0, 0, 0, 0))
        for phase in (0, 1):
            mask = masks[phase]
            if mask.getbbox() is None:
                continue
            if ss != 1:
                mask = mask.resize((w0, h0), Image.BOX)
            rgb = _PRE_RGB if phase == 0 else _DURING_RGB
            layer = Image.new("RGBA", (w0, h0), (rgb[0], rgb[1], rgb[2], 0))
            layer.putalpha(mask)
            overlay = Image.alpha_composite(overlay, layer)
        out = Image.alpha_composite(base, overlay)
        mode = base_rgb_image.mode if base_rgb_image.mode in ("RGB", "RGBA") else "RGB"
        return out.convert(mode)
    except Exception:
        return base_rgb_image


def _paint_path(draws, run, *, ratio: float, ss: int) -> bool:
    """One continuous smoothed stroke through a display-contiguous run.

    ``run`` is ``[((x, y), weight, phase), ...]`` in image pixels, pre-scale.
    """
    if len(run) < 2:
        return False
    dens = smooth_polyline(
        [(xy[0], xy[1], weight, phase) for (xy, weight, phase) in run]
    )
    if len(dens) < 2:
        return False
    drew = False
    for phase, poly in group_runs(dens, lambda q: q[3]):
        pts = [(q[0], q[1]) for q in poly]
        half = [stroke_width_pt(q[2]) * ratio * ss / 2.0 for q in poly]
        fill = _PRE_ALPHA if phase == 0 else _DURING_ALPHA
        for quad in stroke_quads(pts, half):
            draws[phase].polygon(quad, fill=fill)
            drew = True
    return drew



def burn_into_png(
    png_bytes: bytes,
    trail: TrailModel | None,
    *,
    bounds_pt,
    width_px: int,
    height_px: int,
    scale: float | None = None,
    display_id=None,
) -> bytes:
    """Return PNG bytes with the trail composited in.

    The original bytes are returned unchanged (the same object) when the
    trail is empty, disabled, or nothing falls on this image. The pixel
    mapping is ``width_px / bounds_pt.w`` — the OCR ratio — so scale 2
    puts a point at twice that coordinate.
    """
    try:
        if not isinstance(png_bytes, (bytes, bytearray)) or not png_bytes:
            return png_bytes
        original = bytes(png_bytes) if isinstance(png_bytes, bytearray) else png_bytes
        if not trail_wanted() or trail is None or len(trail) == 0:
            return original
        bounds = _bounds_dict(bounds_pt)
        if bounds is None or not bounds.get("w"):
            return original
        from PIL import Image

        with Image.open(io.BytesIO(original)) as im:
            im.load()
            src = im.convert("RGB")
        # Prefer the real PNG size if the caller's width disagrees, but the
        # ratio the spec requires is width_px / bounds.w. Fall back to the
        # decoded width only when width_px was not given.
        use_w = int(width_px) if width_px else src.width
        if use_w <= 0:
            use_w = src.width
        mapping = {
            "bounds_pt": bounds,
            "width_px": use_w,
            "height_px": int(height_px) if height_px else src.height,
            "scale": scale,
            "display_id": display_id,
        }
        burned = render_trail(src, trail, mapping, display_id=display_id)
        if burned is src:
            return original
        buf = io.BytesIO()
        burned.convert("RGB").save(buf, format="PNG")
        return buf.getvalue()
    except Exception:
        try:
            return bytes(png_bytes)
        except Exception:
            return png_bytes


# ── Snip annotation: highlight box + style dispatch ─────────────
BOX_PAD_PT = 18.0
BOX_MIN_W_PT = 110.0
BOX_MIN_H_PT = 70.0
_BOX_FILL_ALPHA = 46
_BOX_LINE_ALPHA = 235


def pointer_rect_pt(trail: TrailModel | None, bounds: dict, display_id=None,
                    pad_pt: float = BOX_PAD_PT) -> dict | None:
    """Screen-point rectangle around the pointer path on ONE display: the
    trail's bounding box padded, grown to a readable minimum around its
    centre, clipped to the display. None when there is no path here."""
    try:
        if trail is None or len(trail) == 0:
            return None
        pts = [p for p in trail.points() if _on_display(p, display_id)]
        if not pts:
            return None
        min_x = min(p.x for p in pts) - pad_pt
        max_x = max(p.x for p in pts) + pad_pt
        min_y = min(p.y for p in pts) - pad_pt
        max_y = max(p.y for p in pts) + pad_pt
        cx, cy = (min_x + max_x) / 2.0, (min_y + max_y) / 2.0
        w = max(max_x - min_x, BOX_MIN_W_PT)
        h = max(max_y - min_y, BOX_MIN_H_PT)
        rect = {"x": cx - w / 2.0, "y": cy - h / 2.0, "w": w, "h": h}
        clip = {"x": float(bounds["x"]), "y": float(bounds["y"]),
                "w": float(bounds["w"]), "h": float(bounds["h"])}
        return _intersect_rect(rect, clip)
    except Exception:
        return None


def render_box(base_rgb_image, trail: TrailModel, mapping, *, display_id=None,
               pad_pt: float = BOX_PAD_PT):
    """A translucent amber box (faint fill, firm outline) around where the
    cursor went. Returns the input unchanged when there is nothing to mark."""
    try:
        if trail is None or len(trail) == 0 or not trail_wanted():
            return base_rgb_image
        from PIL import Image, ImageDraw

        spec = _mapping_from(mapping)
        bounds = _bounds_dict(spec.get("bounds_pt") or spec.get("bounds"))
        width_px = spec.get("width_px") or getattr(base_rgb_image, "width", None)
        if bounds is None or not width_px:
            return base_rgb_image
        did = display_id if display_id is not None else spec.get("display_id")
        rect = pointer_rect_pt(trail, bounds, did, pad_pt)
        if not rect:
            return base_rgb_image
        x0, y0 = _pixel_of(rect["x"], rect["y"], spec, bounds, width_px)
        x1, y1 = _pixel_of(rect["x"] + rect["w"], rect["y"] + rect["h"], spec, bounds, width_px)
        ratio = min(3.0, max(1.0, float(width_px) / (float(bounds.get("w") or 0) or 1.0)))
        base = base_rgb_image.convert("RGBA")
        layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        rgb = _DURING_RGB
        draw.rectangle([x0, y0, x1, y1], fill=rgb + (_BOX_FILL_ALPHA,),
                       outline=rgb + (_BOX_LINE_ALPHA,), width=max(2, int(round(2.5 * ratio))))
        out = Image.alpha_composite(base, layer)
        mode = base_rgb_image.mode if base_rgb_image.mode in ("RGB", "RGBA") else "RGB"
        return out.convert(mode)
    except Exception:
        return base_rgb_image


def annotate_image(base_rgb_image, trail: TrailModel | None, mapping, *,
                   annotation: str = "trail", display_id=None):
    """Apply one of the snip annotation styles: ``trail`` (the pen stroke),
    ``box`` (highlight rectangle), ``trail+box`` (box beneath the stroke) or
    ``none``. Unchanged input on any failure."""
    img = base_rgb_image
    if annotation in ("box", "trail+box"):
        img = render_box(img, trail, mapping, display_id=display_id)
    if annotation in ("trail", "trail+box"):
        img = render_trail(img, trail, mapping, display_id=display_id)
    return img
