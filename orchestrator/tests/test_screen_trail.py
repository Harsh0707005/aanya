"""Pointer trail geometry and the burn into a PNG. No display, no AppKit."""

from __future__ import annotations

import io
import math

from PIL import Image, ImageDraw

from orchestrator.screen_trail import (
    TrailModel,
    burn_into_png,
    render_trail,
    smooth_polyline,
    stroke_quads,
    stroke_width_pt,
    trail_wanted,
)


def _png(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _open(raw: bytes) -> Image.Image:
    im = Image.open(io.BytesIO(raw))
    im.load()
    return im.convert("RGB")


def _luma(rgb) -> float:
    r, g, b = rgb
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def test_bbox_expands_and_clips():
    model = TrailModel()
    model.add(10, 20, 0)
    model.add(110, 70, 50)
    box = model.bbox(expand_pt=5)
    assert box == {"x": 5.0, "y": 15.0, "w": 110.0, "h": 60.0}
    clipped = model.bbox(expand_pt=5, clip={"x": 0, "y": 0, "w": 40, "h": 40})
    assert clipped["x"] == 5.0
    assert clipped["y"] == 15.0
    assert clipped["w"] == 35.0
    assert clipped["h"] == 25.0
    assert TrailModel().bbox() is None


def test_split_pre_wake_and_during_speech():
    model = TrailModel()
    model.add(0, 0, 1000)
    model.add(1, 0, 2000)
    model.add(2, 0, 3000)
    pre, during = model.split_segments()
    # No wake yet: the whole path is the lineup.
    assert [p.t_ms for p in pre] == [1000, 2000, 3000]
    assert during == []
    model.set_wake(2000)
    pre, during = model.split_segments()
    assert [p.t_ms for p in pre] == [-1000]
    assert [p.t_ms for p in during] == [0, 1000]


def test_enclosure_on_a_loop_and_none_on_an_open_path():
    loop = TrailModel()
    # A square large enough to be a gesture, closed near the start.
    corners = [(0, 0), (200, 0), (200, 200), (0, 200)]
    t = 0
    for i in range(len(corners)):
        a = corners[i]
        b = corners[(i + 1) % len(corners)]
        for step in range(6):
            f = step / 6
            loop.add(a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, t)
            t += 30
    loop.add(4, 4, t)
    poly = loop.detect_enclosure()
    assert poly is not None and len(poly) >= 4
    xs = [p["x"] for p in poly]
    ys = [p["y"] for p in poly]
    assert max(xs) - min(xs) > 100
    assert max(ys) - min(ys) > 100

    open_path = TrailModel()
    for i in range(20):
        open_path.add(i * 15, 0, i * 40)
    assert open_path.detect_enclosure() is None

    # Out and back along the same line encloses nothing.
    back = TrailModel()
    for i in range(15):
        back.add(i * 20, 10, i * 30)
    for i in range(15):
        back.add((14 - i) * 20, 12, 500 + i * 30)
    assert back.detect_enclosure() is None


def test_dwell_is_heavier_than_a_fast_pass():
    fast = TrailModel()
    fast.add(0, 0, 0)
    fast.add(200, 0, 40)
    assert fast.weight_of(fast.points()[0]) < 0.25
    dwell = TrailModel()
    dwell.add(5, 5, 0)
    dwell.add(6, 5, 800)
    assert dwell.weight_of(dwell.points()[0]) >= 0.25


def test_burn_is_byte_identical_when_empty_or_disabled(monkeypatch):
    raw = _png(Image.new("RGB", (30, 20), (240, 240, 240)))
    bounds = {"x": 0, "y": 0, "w": 30, "h": 20}
    assert burn_into_png(raw, TrailModel(), bounds_pt=bounds, width_px=30, height_px=20) == raw
    assert burn_into_png(raw, None, bounds_pt=bounds, width_px=30, height_px=20) == raw
    marked = TrailModel()
    marked.add(8, 8, 0)
    marked.add(20, 8, 100)
    monkeypatch.setenv("AANYA_SCREEN_TRAIL", "off")
    assert trail_wanted() is False
    assert burn_into_png(raw, marked, bounds_pt=bounds, width_px=30, height_px=20) == raw
    monkeypatch.setenv("AANYA_SCREEN_TRAIL", "0")
    assert burn_into_png(raw, marked, bounds_pt=bounds, width_px=30, height_px=20) == raw


def test_burn_keeps_text_under_the_stroke_legible():
    img = Image.new("RGB", (240, 80), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.text((16, 28), "TOTAL HOURS 87h", fill=(0, 0, 0))
    before = list(img.get_flattened_data())
    raw = _png(img)
    trail = TrailModel()
    trail.set_wake(0)
    for x in range(10, 220, 8):
        trail.add(x, 36, x)
    out = _open(burn_into_png(
        raw, trail, bounds_pt={"x": 0, "y": 0, "w": 240, "h": 80}, width_px=240, height_px=80,
    ))
    after = list(out.get_flattened_data())
    text_idx = [i for i, p in enumerate(before) if _luma(p) < 80]
    assert text_idx, "the fixture must actually contain dark text pixels"
    crossed = [i for i in text_idx if before[i] != after[i]]
    assert crossed, "the stroke should cross the text, otherwise this asserts nothing"
    for i in crossed:
        assert _luma(after[i]) < 200
        # Still darker than a stroked white neighbour would be (~190+).
        assert _luma(after[i]) < _luma((255, 255, 255)) - 20


def test_pre_wake_and_speech_use_different_hues():
    img = Image.new("RGB", (200, 40), (255, 255, 255))
    trail = TrailModel()
    trail.add(10, 20, 0)
    trail.add(40, 20, 100)
    trail.set_wake(500)
    trail.add(80, 20, 500)
    trail.add(160, 20, 800)
    burned = render_trail(img, trail, {
        "bounds_pt": {"x": 0, "y": 0, "w": 200, "h": 40},
        "width_px": 200,
        "height_px": 40,
    })

    def counts(x0, x1):
        blue = amber = 0
        for x in range(x0, x1):
            for y in range(burned.height):
                r, g, b = burned.getpixel((x, y))
                if (r, g, b) == (255, 255, 255):
                    continue
                if b > r + 8:
                    blue += 1
                if r > b + 8:
                    amber += 1
        return blue, amber

    pre_blue, pre_amber = counts(0, 55)
    speech_blue, speech_amber = counts(70, 190)
    assert pre_blue > pre_amber and pre_blue > 0
    assert speech_amber > speech_blue and speech_amber > 0


def test_retina_mark_lands_at_twice_the_point():
    img = Image.new("RGB", (100, 80), (255, 255, 255))
    raw = _png(img)
    trail = TrailModel()
    trail.set_wake(0)
    # Two samples: a single isolated sample is a point, and a point is not a
    # stroke — the trail never draws a per-sample dot.
    trail.add(10, 20, 0, display_id=1)
    trail.add(14, 20, 30, display_id=1)
    out = _open(burn_into_png(
        raw, trail,
        bounds_pt={"x": 0, "y": 0, "w": 50, "h": 40},
        width_px=100, height_px=80, scale=2, display_id=1,
    ))
    # width_px / bounds.w = 2, so points 10..14 map to pixels 20..28.
    ink = [x for x in range(100)
           if any(out.getpixel((x, y)) != (255, 255, 255) for y in range(80))]
    assert ink, "the mark is missing entirely"
    assert 18 <= min(ink) <= 20 and 28 <= max(ink) <= 30, (min(ink), max(ink))
    assert out.getpixel((24, 40)) != (255, 255, 255)
    assert out.getpixel((0, 0)) == (255, 255, 255)
    assert out.getpixel((99, 79)) == (255, 255, 255)


def _ink_columns(im, x0, x1, y0, y1):
    """{x: vertical extent of non-white pixels} for every column with ink."""
    out = {}
    for x in range(x0, x1):
        ys = [y for y in range(y0, y1) if im.getpixel((x, y)) != (255, 255, 255)]
        if ys:
            out[x] = max(ys) - min(ys) + 1
    return out


def _flat(points, w, h):
    return render_trail(
        Image.new("RGB", (w, h), (255, 255, 255)),
        points,
        {"bounds_pt": {"x": 0, "y": 0, "w": w, "h": h}, "width_px": w, "height_px": h},
    )


def test_one_smoothed_stroke_not_a_kinked_polyline():
    """The drawn path curves through the samples; it is not a polyline."""
    raw = [(0, 0, 0.18), (100, 0, 0.18), (100, 100, 0.18), (200, 100, 0.18)]
    dens = smooth_polyline(raw)
    assert len(dens) > len(raw) * 3, "the samples must be densified into a path"

    def turn(a, b, c):
        v1 = (b[0] - a[0], b[1] - a[1])
        v2 = (c[0] - b[0], c[1] - b[1])
        n1 = math.hypot(*v1) or 1.0
        n2 = math.hypot(*v2) or 1.0
        cos = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)))
        return math.degrees(math.acos(cos))

    turns = [turn(dens[i - 1], dens[i], dens[i + 1]) for i in range(1, len(dens) - 1)]
    raw_turn = turn(raw[1], raw[2], raw[3])
    assert raw_turn == 90.0, "the fixture must actually contain a hard corner"
    assert max(turns) < 30.0, f"the stroke still kinks: {max(turns):.1f} deg"
    # ...and it still goes through the corner it was given
    assert min(math.hypot(q[0] - 100, q[1]) for q in dens) < 12.0


def test_transit_stroke_width_is_uniform_along_the_run():
    """A fast pass is one line of one width — no per-sample lumps."""
    t = TrailModel()
    t.set_wake(0)
    for i in range(16):  # 30pt apart, 60ms apart: too fast to dwell
        t.add(20 + i * 30, 45, i * 60)
    out = _flat(t, 560, 120)
    cols = _ink_columns(out, 40, 420, 20, 90)
    assert sorted(cols) == list(range(40, 420)), "the stroke must be unbroken"
    widths = set(cols.values())
    assert len(widths) == 1, f"width varies along a transit run: {sorted(widths)}"
    assert 1 <= widths.pop() <= 4


def test_dwell_is_a_bolder_stroke_never_a_blob():
    """Dwell is weight along the one path — not blobs and not dashes."""
    t = TrailModel()
    t.set_wake(0)
    for i in range(14):  # fast transit out to x = 410
        t.add(20 + i * 30, 50, i * 60)
    base = 13 * 60
    for k in range(8):  # lingering travel: 6pt per 200ms, ~1.4s
        t.add(410 + 6 * (k + 1), 50, base + 200 * (k + 1))
    out = _flat(t, 560, 140)
    cols = _ink_columns(out, 0, 560, 20, 110)
    xs = sorted(cols)
    assert xs == list(range(xs[0], xs[-1] + 1)), "the stroke must be unbroken"

    transit = {cols[x] for x in range(80, 300)}
    dwell = {cols[x] for x in range(430, 445)}
    assert len(transit) == 1, f"a transit run must not vary: {sorted(transit)}"
    assert len(dwell) == 1, f"the dwell segment is lumpy: {sorted(dwell)}"
    w_transit = transit.pop()
    w_dwell = dwell.pop()
    assert w_dwell > w_transit, "the dwell must read as a heavier stroke"
    # A bold SEGMENT, not a blob: the heavy stretch spans many columns.
    heavy = [x for x in xs if cols[x] >= w_dwell - 1]
    assert len(heavy) >= 10, f"the dwell is a blob, not a segment: {heavy}"
    # A bolder stroke, not a chain of beads: no isolated spike anywhere.
    for x in xs:
        left = cols.get(x - 1, 0)
        right = cols.get(x + 1, 0)
        if left and right:
            assert cols[x] <= max(left, right) + 1, f"lump at x={x}"
    # ...and nothing wider than the boldest stroke we ever ask for.
    assert max(cols.values()) <= int(math.ceil(stroke_width_pt(1.0))) + 2


def test_stroke_is_continuous_across_widely_spaced_samples():
    """Samples 90pt apart still draw one line, not a dotted line."""
    t = TrailModel()
    t.set_wake(0)
    for i in range(7):
        t.add(30 + i * 90, 45, i * 120)
    out = _flat(t, 620, 120)
    cols = _ink_columns(out, 0, 620, 20, 90)
    xs = sorted(cols)
    assert xs[0] <= 33 and xs[-1] >= 567
    assert xs == list(range(xs[0], xs[-1] + 1)), "there is a gap between samples"


def test_pre_wake_stroke_is_solid_blue_not_dashed():
    """Pre-wake keeps its hue but is one solid stroke, never dashes."""
    t = TrailModel()
    for i in range(8):
        t.add(20 + i * 30, 30, i * 100)
    t.set_wake(1200)  # everything sampled so far is the lineup
    out = _flat(t, 300, 60)
    cols = _ink_columns(out, 0, 300, 10, 50)
    xs = sorted(cols)
    assert xs == list(range(xs[0], xs[-1] + 1)), "the pre-wake stroke is dashed"
    px = out.getpixel((xs[len(xs) // 2], 30))
    assert px[2] > px[0] + 8, f"pre-wake must stay the blue hue: {px}"


def test_no_per_sample_circles_in_the_geometry():
    """The stroke is convex pieces: one quad per step plus two end caps."""
    pts = [(0, 0), (10, 0), (20, 0)]
    quads = stroke_quads(pts, 2.0, cap_steps=5)
    assert len(quads) == (len(pts) - 1) + 2
    for quad in quads[:-2]:
        assert len(quad) == 4
    # the two caps are the only round pieces, and they sit at the two ends
    for cap, end in ((quads[-2], (0, 0)), (quads[-1], (20, 0))):
        assert len(cap) >= 8
        cx = sum(p[0] for p in cap) / len(cap)
        cy = sum(p[1] for p in cap) / len(cap)
        assert abs(cx - end[0]) < 1e-6 and abs(cy - end[1]) < 1e-6
