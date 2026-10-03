"""Pointer trail geometry and the burn into a PNG. No display, no AppKit."""

from __future__ import annotations

import io

from PIL import Image, ImageDraw

from orchestrator.screen_trail import (
    TrailModel,
    burn_into_png,
    render_trail,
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
    trail.add(10, 20, 0, display_id=1)
    out = _open(burn_into_png(
        raw, trail,
        bounds_pt={"x": 0, "y": 0, "w": 50, "h": 40},
        width_px=100, height_px=80, scale=2, display_id=1,
    ))
    # width_px / bounds.w = 2, so the point (10, 20) is pixel (20, 40).
    assert out.getpixel((20, 40)) != (255, 255, 255)
    assert out.getpixel((0, 0)) == (255, 255, 255)
    assert out.getpixel((99, 79)) == (255, 255, 255)
