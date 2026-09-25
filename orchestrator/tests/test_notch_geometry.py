"""Numeric self-tests for notch geometry + shape (measured MacBook Air M2)."""

from __future__ import annotations

import sys

import pytest

from orchestrator.hud.notch import geometry, shape


def _on_notched_mac() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        from AppKit import NSScreen

        s = NSScreen.mainScreen()
        if s is None:
            return False
        return float(s.safeAreaInsets().top) > 0
    except Exception:
        return False


@pytest.mark.skipif(not _on_notched_mac(), reason="not on a notched Mac")
def test_derived_notch_rect_matches_ground_truth():
    rect = geometry.current_rect()
    assert rect.x0 == 646.0
    assert rect.x1 == 825.0
    assert rect.width == 179.0
    assert rect.band_h == 32.0


def test_measured_constants_and_frames():
    """Pure-python check — no window required."""
    errors = geometry.numeric_self_check()
    assert errors == [], errors


def test_collapsed_frame_appkit_bottom_left():
    rect = geometry.measured_rect()
    frame = rect.collapsed_frame()
    assert frame == (646.0, 924.0, 179.0, 32.0)
    x, y, w, h = frame
    assert y + h == 956.0  # top edge == screen top
    assert w == 179.0


def test_expanded_frame_content_h_62():
    rect = geometry.measured_rect()
    frame = rect.frame_for_content_h(62.0)
    # Per origin=(x0, SCREEN_H - H): 956 - 94 = 862 (not 892).
    assert frame == (646.0, 862.0, 179.0, 94.0)
    assert frame[1] + frame[3] == 956.0


def test_top_edge_and_centre_every_height():
    rect = geometry.measured_rect()
    for h in (32.0, 46.0, 94.0, 70.0):
        x, y, w, height = rect.window_frame(h)
        assert y + height == 956.0
        assert x + w / 2.0 == 735.5


@pytest.mark.skipif(sys.platform != "darwin", reason="AppKit only")
def test_shape_square_top_rounded_bottom():
    """Top corners are square points; bottom uses a positive radius."""
    w, h = 179.0, 94.0
    tl, tr = shape.top_corner_points(w, h)
    assert tl == (0.0, h)
    assert tr == (w, h)
    assert shape.bottom_is_rounded(shape.BOTTOM_RADIUS)
    assert shape.BOTTOM_RADIUS == 14.0

    path = shape.notch_path(w, h, bottom_radius=14.0)
    # Element count: square top has line segments; arcs only at the bottom.
    # Walk elements and ensure the first move/line stay at y=h with x in {0,w}.
    from AppKit import NSBezierPath

    assert isinstance(path, NSBezierPath)
    n = path.elementCount()
    assert n >= 4
    # elementAtIndex_associatedPoints_ — collect points on the top edge.
    top_points = []
    for i in range(n):
        pts = ((0.0, 0.0), (0.0, 0.0), (0.0, 0.0))
        # PyObjC returns (elementType, points)
        try:
            etype, points = path.elementAtIndex_associatedPoints_(i)
        except TypeError:
            etype = path.elementAtIndex_associatedPoints_(i, pts)
            points = pts
        # NSMoveToBezierPathElement=0, NSLineTo=1, NSCurveTo=2, NSClosePath=3
        if etype in (0, 1) and points:
            p = points[0]
            x, y = float(p.x), float(p.y) if hasattr(p, "x") else (float(p[0]), float(p[1]))
            if abs(y - h) < 0.01:
                top_points.append((x, y))
    assert (0.0, h) in top_points or any(abs(p[0]) < 0.01 and abs(p[1] - h) < 0.01 for p in top_points)
    assert (w, h) in top_points or any(abs(p[0] - w) < 0.01 and abs(p[1] - h) < 0.01 for p in top_points)


_SEA_ANSWER = (
    "The sea covers about 71 percent of Earth's surface and holds roughly "
    "97 percent of all the water on the planet."
)


@pytest.mark.skipif(sys.platform != "darwin", reason="AppKit only")
def test_answer_text_two_line_cap_and_bottom_clearance():
    """Real layout routine: long answer is <=2 lines and clear of the corner."""
    from orchestrator.hud.notch import surface as surface_mod

    layout = surface_mod.layout_answer_text(
        _SEA_ANSWER,
        panel_width=geometry.NOTCH_W,
        content_h=geometry.CONTENT_H_EXPANDED,
    )
    assert layout["line_count"] <= 2, layout
    assert layout["unconstrained_lines"] > 2, layout  # would overflow without cap
    assert layout["truncated"] is True
    x, y, w, h = layout["text_rect"]
    # Bottom of drawn text (view y) must clear ~12 pt and the corner radius zone.
    assert y >= 12.0 - 0.51, (y, layout)
    assert y >= shape.BOTTOM_RADIUS - 0.51, (y, layout)
    assert y + h <= geometry.CONTENT_H_EXPANDED + 0.51, layout
    # Vertically centred in the safe visible band (not the full 94 pt window).
    bottom_pad = layout["bottom_pad"]
    safe_mid = bottom_pad + (geometry.CONTENT_H_EXPANDED - bottom_pad) / 2.0
    text_mid = y + h / 2.0
    assert abs(text_mid - safe_mid) < 1.0, (text_mid, safe_mid, layout)


@pytest.mark.skipif(sys.platform != "darwin", reason="AppKit only")
def test_answer_long_word_truncates_within_width():
    """Unbroken URL / long token must not overflow the answer width."""
    from orchestrator.hud.notch import surface as surface_mod

    long_word = "https://" + ("x" * 200) + ".example/path"
    layout = surface_mod.layout_answer_text(
        long_word,
        panel_width=geometry.NOTCH_W,
        content_h=geometry.CONTENT_H_EXPANDED,
    )
    assert layout["line_count"] <= 2, layout
    x, y, w, h = layout["text_rect"]
    assert y >= 12.0 - 0.51
    assert y >= shape.BOTTOM_RADIUS - 0.51
    # Constrained draw width equals the inset content width.
    assert w <= geometry.NOTCH_W - 2 * surface_mod._ANSWER_SIDE_INSET + 0.01
    # Bounding the capped draw must not exceed the text rect width.
    from AppKit import NSStringDrawingUsesLineFragmentOrigin, NSStringDrawingTruncatesLastVisibleLine
    from Foundation import NSMutableAttributedString

    s = NSMutableAttributedString.alloc().initWithString_attributes_(
        layout["display_text"], layout["attrs"]
    )
    br = s.boundingRectWithSize_options_context_(
        (w, h),
        NSStringDrawingUsesLineFragmentOrigin | NSStringDrawingTruncatesLastVisibleLine,
        None,
    )
    assert float(br.size.width) <= w + 1.0, (float(br.size.width), w)
    assert float(br.size.height) <= h + 1.0, (float(br.size.height), h)


def test_rms_to_level_db_mapping_and_bar_spread():
    """Fixed dB meter: silence→0, ceiling→1, monotonic, speech heights spread."""
    from orchestrator.hud.notch import surface as surface_mod

    assert surface_mod.rms_to_level(0.0) == 0.0
    # Top of the mapped window: 20*log10(rms/FS) == _LEVEL_DB_CEIL
    ceil_rms = surface_mod._LEVEL_FS * (10.0 ** (surface_mod._LEVEL_DB_CEIL / 20.0))
    assert abs(surface_mod.rms_to_level(ceil_rms) - 1.0) < 1e-9
    assert surface_mod.rms_to_level(ceil_rms * 2.0) == 1.0
    assert surface_mod.rms_to_level(1.0) >= 0.0

    samples = [0.0, 50.0, 200.0, 500.0, 1200.0, 3000.0, 6000.0, ceil_rms, 20000.0]
    levels = [surface_mod.rms_to_level(v) for v in samples]
    assert all(0.0 <= lv <= 1.0 for lv in levels)
    # Strictly monotonic across increasing positive samples (silence stays 0).
    assert levels[0] == 0.0
    assert all(a <= b for a, b in zip(levels, levels[1:]))

    speech = [200.0, 500.0, 1200.0, 3000.0, 6000.0]
    content_h = geometry.CONTENT_H_COMPACT  # compact capturing band
    max_h = max(4.0, content_h - 2.0 * surface_mod._BAR_PAD)
    heights = [surface_mod.level_bar_height(surface_mod.rms_to_level(v), content_h) for v in speech]
    assert all(surface_mod._BAR_MIN_H <= h <= max_h + 1e-9 for h in heights)
    spread = max(heights) - min(heights)
    # Must be a real meter, not six near-floor dots (old peak-hold collapse).
    assert spread >= 0.35 * max_h, (heights, spread, max_h)
    assert all(a < b for a, b in zip(heights, heights[1:])), heights
