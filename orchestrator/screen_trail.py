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
the faint transit weight. The picture uses that: dwell = bold halo, transit
= thin stroke.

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
# Pre-wake is a different hue AND a dashed stroke; speech is solid.
_DURING_RGB = (232, 148, 42)
_PRE_RGB = (64, 128, 210)
_DURING_ALPHA = 168  # ~66%
_PRE_ALPHA = 150  # ~59%
_HALO_ALPHA_DWELL = 150
_HALO_ALPHA_TRANSIT = 100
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


def render_trail(base_rgb_image, trail: TrailModel, mapping, *, display_id=None):
    """Draw ``trail`` into a copy of a PIL RGB (or RGBA) image.

    The stroke is a translucent layer composited over the page — never an
    opaque fill. Pre-wake is dashed and blue; speech is solid and amber.
    Dwell samples get a brighter, larger halo. An enclosure gets a closed
    loop plus a faint interior tint. Returns the original image object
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
        overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        drew = False

        def to_px(p: TrailPoint):
            if not _on_display(p, did):
                return None
            return _pixel_of(p.x, p.y, spec, bounds, width_px)

        enclosure = trail.detect_enclosure()
        if enclosure:
            poly = []
            for item in enclosure:
                # Enclosure vertices have no display id; map them all.
                px, py = _pixel_of(item["x"], item["y"], spec, bounds, width_px)
                poly.append((px, py))
            if len(poly) >= 3:
                draw.polygon(poly, fill=(*_DURING_RGB, _INTERIOR_ALPHA))
                closed = poly + [poly[0]]
                draw.line(closed, fill=(*_DURING_RGB, _DURING_ALPHA), width=_stroke_px(width_px, bounds, bold=True))
                drew = True

        pre, during = trail.split_segments()
        if _paint_run(draw, pre, to_px, _PRE_RGB, _PRE_ALPHA, dashed=True, width_px=width_px, bounds=bounds):
            drew = True
        if _paint_run(draw, during, to_px, _DURING_RGB, _DURING_ALPHA, dashed=False, width_px=width_px, bounds=bounds):
            drew = True
        if not drew:
            return base_rgb_image
        return Image.alpha_composite(base, overlay).convert(base_rgb_image.mode if base_rgb_image.mode in ("RGB", "RGBA") else "RGB")
    except Exception:
        return base_rgb_image


def _stroke_px(width_px, bounds, bold: bool) -> int:
    bw = float(bounds.get("w") or 0) or 1.0
    ratio = max(1.0, float(width_px) / bw)
    base = 4.5 if bold else 2.2
    return max(2, int(round(base * min(ratio, 3.0))))


def _halo_radius(width_px, bounds, bold: bool) -> int:
    bw = float(bounds.get("w") or 0) or 1.0
    ratio = max(1.0, float(width_px) / bw)
    base = 8.0 if bold else 3.5
    return max(2, int(round(base * min(ratio, 3.0))))


def _paint_run(draw, points, to_px, rgb, alpha, *, dashed: bool, width_px, bounds) -> bool:
    mapped = []
    for p in points:
        xy = to_px(p)
        if xy is None:
            if mapped:
                mapped.append(None)
            continue
        mapped.append((xy, p))
    # Split on display gaps so a line doesn't streak across a missing point.
    runs: list[list] = []
    cur: list = []
    for item in mapped:
        if item is None:
            if len(cur) >= 1:
                runs.append(cur)
            cur = []
        else:
            cur.append(item)
    if cur:
        runs.append(cur)
    drew = False
    for run in runs:
        halos_first = []
        stroke_pts = []
        for (xy, p) in run:
            bold = p.weight >= 0.25
            r = _halo_radius(width_px, bounds, bold)
            halo_a = _HALO_ALPHA_DWELL if bold else _HALO_ALPHA_TRANSIT
            # Dwell halo is brighter (higher alpha, larger) but still translucent.
            halos_first.append((xy, r, (*rgb, halo_a if bold else max(70, halo_a))))
            stroke_pts.append(xy)
        for (x, y), r, fill in halos_first:
            draw.ellipse((x - r, y - r, x + r, y + r), fill=fill)
            drew = True
        width = _stroke_px(width_px, bounds, any(p.weight >= 0.25 for _, p in run))
        fill = (*rgb, alpha)
        if len(stroke_pts) == 1:
            continue
        if dashed:
            for i in range(len(stroke_pts) - 1):
                _dashed_line(draw, stroke_pts[i], stroke_pts[i + 1], fill, max(2, width - 1))
                drew = True
        else:
            draw.line(stroke_pts, fill=fill, width=width)
            drew = True
    return drew


def _dashed_line(draw, a, b, fill, width) -> None:
    """Dash in pixel space so a long segment is visibly broken, not one solid stroke."""
    x0, y0 = a
    x1, y1 = b
    dist = math.hypot(x1 - x0, y1 - y0)
    if dist < 1:
        return
    dash, gap = 14.0, 10.0
    t = 0.0
    while t < dist:
        t1 = min(dist, t + dash)
        draw.line(
            [
                (x0 + (x1 - x0) * t / dist, y0 + (y1 - y0) * t / dist),
                (x0 + (x1 - x0) * t1 / dist, y0 + (y1 - y0) * t1 / dist),
            ],
            fill=fill,
            width=width,
        )
        t += dash + gap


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
