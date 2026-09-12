"""Hermetic unit tests for the CAPTCHA-solving pure functions — no network,
no browser, no CDP, no vision API. Only orchestrator/captcha/imageops.py's
pure image/CV functions are exercised here, against synthetic in-memory
frames and the checked-in real hCaptcha canvas fixture (tests/fixtures/
captcha/real_hcaptcha_grid_4x4.png).
"""
from __future__ import annotations

import asyncio
import io
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tests.fixtures.captcha.synth_frames import (  # noqa: E402
    generate_animated_frames,
    generate_highest_jump_frames,
    load_real_hcaptcha_grid_png,
)

from orchestrator.captcha import imageops  # noqa: E402


# --------------------------------------------------------------- grid math


def test_index_to_cell_reading_order():
    assert imageops.index_to_cell(1, 4, 4) == (0, 0)
    assert imageops.index_to_cell(4, 4, 4) == (0, 3)
    assert imageops.index_to_cell(5, 4, 4) == (1, 0)
    assert imageops.index_to_cell(16, 4, 4) == (3, 3)


def test_index_to_cell_out_of_range():
    with pytest.raises(ValueError):
        imageops.index_to_cell(0, 4, 4)
    with pytest.raises(ValueError):
        imageops.index_to_cell(17, 4, 4)


def test_index_to_cell_non_square_grid():
    assert imageops.index_to_cell(1, 2, 3) == (0, 0)
    assert imageops.index_to_cell(3, 2, 3) == (0, 2)
    assert imageops.index_to_cell(4, 2, 3) == (1, 0)
    assert imageops.index_to_cell(6, 2, 3) == (1, 2)


def test_cell_to_viewport_center_of_first_cell():
    # 500x470 canvas (matching the real verified challenge dims), 4x4 grid,
    # canvas at frame-relative (10,10), iframe at (100,200).
    iframe_rect = {"x": 100.0, "y": 200.0, "width": 700.0, "height": 600.0}
    canvas_rect = {"x": 10.0, "y": 10.0, "width": 500.0, "height": 470.0}
    vx, vy = imageops.cell_to_viewport(0, 0, 4, 4, iframe_rect, canvas_rect)
    assert vx == pytest.approx(100 + 10 + 62.5)
    assert vy == pytest.approx(200 + 10 + 58.75)


def test_cell_to_viewport_matches_verified_click():
    """Reproduces the exact geometry verified live against the real
    hCaptcha demo: clicking the computed center of (row=1,col=1) on a 4x4
    500x470 canvas landed the selection mark at image fractions
    (0.32-0.43, 0.32-0.43) — i.e. centered on (0.375, 0.375), that cell's
    true center."""
    iframe_rect = {"x": 0.0, "y": 0.0, "width": 700.0, "height": 600.0}
    canvas_rect = {"x": 0.0, "y": 0.0, "width": 500.0, "height": 470.0}
    vx, vy = imageops.cell_to_viewport(1, 1, 4, 4, iframe_rect, canvas_rect)
    assert vx / canvas_rect["width"] == pytest.approx(0.375)
    assert vy / canvas_rect["height"] == pytest.approx(0.375)


# --------------------------------------------------------------- grid overlay


# --------------------------------------------------------------- seam-avoidance click offsets
#
# Regression tests for a real bug caught by live testing, not assumed: a
# click at the exact geometric CENTER of a 4x4 hCaptcha grid (the seam where
# four cells' borders meet) registered ZERO selections, while a click at
# 75%/75% of the same canvas — clearly inside a single cell — registered
# correctly. `cell_click_point` offsets every click away from a cell's exact
# center so it lands clearly inside the cell instead.


def test_cell_offset_fraction_alternates_by_parity():
    assert imageops.cell_offset_fraction(0, 0) == pytest.approx((0.22, 0.22))
    assert imageops.cell_offset_fraction(0, 1) == pytest.approx((-0.22, 0.22))
    assert imageops.cell_offset_fraction(1, 0) == pytest.approx((0.22, -0.22))
    assert imageops.cell_offset_fraction(1, 1) == pytest.approx((-0.22, -0.22))


def test_cell_offset_fraction_custom_bias():
    assert imageops.cell_offset_fraction(0, 0, bias=0.3) == pytest.approx((0.3, 0.3))


def test_cell_click_point_lands_inside_cell_not_on_seam():
    """For every cell of a 4x4 grid, the click point must (a) differ from the
    exact center (the seam-prone point) and (b) still land strictly inside
    that cell's own bounds — never spilling into a neighboring cell."""
    iframe_rect = {"x": 100.0, "y": 200.0, "width": 700.0, "height": 600.0}
    canvas_rect = {"x": 10.0, "y": 10.0, "width": 500.0, "height": 470.0}
    cell_w = canvas_rect["width"] / 4
    cell_h = canvas_rect["height"] / 4
    for row in range(4):
        for col in range(4):
            center = imageops.cell_to_viewport(row, col, 4, 4, iframe_rect, canvas_rect)
            point = imageops.cell_click_point(row, col, 4, 4, iframe_rect, canvas_rect)
            assert point != pytest.approx(center)
            x0 = iframe_rect["x"] + canvas_rect["x"] + col * cell_w
            y0 = iframe_rect["y"] + canvas_rect["y"] + row * cell_h
            assert x0 < point[0] < x0 + cell_w
            assert y0 < point[1] < y0 + cell_h


def test_cell_click_point_never_lands_on_exact_canvas_center():
    """Reproduces the exact live failure: for an even-dimension (4x4) grid,
    the canvas's own geometric center sits on a seam between four cells and
    must never be the point clicked for any individual cell."""
    iframe_rect = {"x": 0.0, "y": 0.0, "width": 500.0, "height": 470.0}
    canvas_rect = {"x": 0.0, "y": 0.0, "width": 500.0, "height": 470.0}
    canvas_center = (canvas_rect["width"] / 2, canvas_rect["height"] / 2)
    for row in range(4):
        for col in range(4):
            point = imageops.cell_click_point(row, col, 4, 4, iframe_rect, canvas_rect)
            assert point != pytest.approx(canvas_center)


def test_retry_click_offset_cycles_directions():
    assert imageops.retry_click_offset(1) == (10.0, 10.0)
    assert imageops.retry_click_offset(2) == (-10.0, 10.0)
    assert imageops.retry_click_offset(3) == (10.0, -10.0)
    assert imageops.retry_click_offset(4) == (-10.0, -10.0)
    # cycles back around
    assert imageops.retry_click_offset(5) == imageops.retry_click_offset(1)


def test_retry_click_offset_custom_magnitude():
    assert imageops.retry_click_offset(1, base_px=5.0) == (5.0, 5.0)


# --------------------------------------------------------------- pixel-to-viewport scale
#
# Regression test for a real bug found while diagnosing WHY clicks never
# registered on a real animated challenge even after the humanized mouse
# path landed: `canvas.toDataURL()` captures the canvas's own DEVICE-PIXEL
# bitmap (observed live: 1000x940 for a 500x470 CSS-rendered canvas — a 2x
# scale-up), but motion-analysis centroids computed from that image were
# being added directly to `canvas_rect`'s CSS/viewport coordinates with no
# scale correction — silently clicking roughly 2x further from the canvas's
# top-left corner than intended.


def _png_bytes(size) -> bytes:
    im = Image.new("RGB", size, (10, 10, 10))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_pixel_to_viewport_scale_matches_observed_live_ratio():
    from orchestrator.captcha.solve import _pixel_to_viewport_scale

    frame = _png_bytes((1000, 940))
    canvas_rect = {"x": 10.0, "y": 10.0, "width": 500.0, "height": 470.0}
    scale_x, scale_y = _pixel_to_viewport_scale(frame, canvas_rect)
    assert scale_x == pytest.approx(2.0)
    assert scale_y == pytest.approx(2.0)


def test_pixel_to_viewport_scale_1x_is_noop():
    from orchestrator.captcha.solve import _pixel_to_viewport_scale

    frame = _png_bytes((500, 470))
    canvas_rect = {"x": 0.0, "y": 0.0, "width": 500.0, "height": 470.0}
    assert _pixel_to_viewport_scale(frame, canvas_rect) == pytest.approx((1.0, 1.0))


def test_pixel_to_viewport_scale_degrades_to_noop_on_bad_input():
    from orchestrator.captcha.solve import _pixel_to_viewport_scale

    frame = _png_bytes((100, 100))
    assert _pixel_to_viewport_scale(frame, {"width": 0, "height": 0}) == (1.0, 1.0)
    assert _pixel_to_viewport_scale(frame, {}) == (1.0, 1.0)
    assert _pixel_to_viewport_scale(b"not a png", {"width": 100, "height": 100}) == (1.0, 1.0)


# --------------------------------------------------------------- submit-label interpretation
#
# Regression tests for a real bug caught by a live experiment: `.button-
# submit`'s own text is a LIVE SELECTION COUNTER, not just a submit trigger —
# "Skip" means zero selections have registered (the correct read is "my
# clicks didn't land", never "click Refresh because the challenge failed");
# "Next"/"Verify" mean at least one selection registered.


def test_interpret_submit_label_skip_means_none_registered():
    from orchestrator.captcha.solve import interpret_submit_label

    assert interpret_submit_label("Skip") == "none_registered"
    assert interpret_submit_label("skip") == "none_registered"
    assert interpret_submit_label("  Skip  ") == "none_registered"


def test_interpret_submit_label_next_and_verify_mean_registered():
    from orchestrator.captcha.solve import interpret_submit_label

    assert interpret_submit_label("Next") == "registered"
    assert interpret_submit_label("NEXT") == "registered"
    assert interpret_submit_label("Verify") == "registered"
    assert interpret_submit_label("verify") == "registered"


def test_interpret_submit_label_unrecognized_or_empty_is_unknown():
    from orchestrator.captcha.solve import interpret_submit_label

    assert interpret_submit_label(None) == "unknown"
    assert interpret_submit_label("") == "unknown"
    assert interpret_submit_label("   ") == "unknown"
    assert interpret_submit_label("Some other locale text") == "unknown"


# --------------------------------------------------------------- overlay geometry


def test_overlay_grid_numbers_geometry():
    img = Image.new("RGB", (400, 400), (255, 255, 255))
    annotated, geom = imageops.overlay_grid_numbers(img, rows=4, cols=4)
    assert annotated.size == (400, 400)
    assert geom.rows == 4 and geom.cols == 4
    assert geom.cell_w == pytest.approx(100.0)
    assert geom.cell_h == pytest.approx(100.0)
    # cell index 6 is 0-based (row=1, col=1) -> second row, second column
    cx, cy = geom.center(6)
    assert cx == pytest.approx(150.0)
    assert cy == pytest.approx(150.0)


def test_overlay_grid_numbers_non_square():
    img = Image.new("RGB", (600, 200), (255, 255, 255))
    annotated, geom = imageops.overlay_grid_numbers(img, rows=2, cols=3)
    assert annotated.size == (600, 200)
    assert geom.cell_w == pytest.approx(200.0)
    assert geom.cell_h == pytest.approx(100.0)


def test_overlay_grid_numbers_rejects_bad_dims():
    img = Image.new("RGB", (10, 10))
    with pytest.raises(ValueError):
        imageops.overlay_grid_numbers(img, rows=0, cols=4)


def test_upscale_factor():
    img = Image.new("RGB", (100, 80))
    up = imageops.upscale(img, 2.5)
    assert up.size == (250, 200)
    same = imageops.upscale(img, 1.0)
    assert same.size == (100, 80)


def test_overlay_on_real_fixture_does_not_crash():
    """Sanity check against the REAL captured hCaptcha canvas (1000x940
    RGBA), not just a blank synthetic image."""
    png = load_real_hcaptcha_grid_png()
    img = Image.open(io.BytesIO(png))
    assert img.size == (1000, 940)
    up = imageops.upscale(img, 1.5)
    annotated, geom = imageops.overlay_grid_numbers(up, rows=4, cols=4)
    assert annotated.size == up.size
    assert geom.rows == 4 and geom.cols == 4


# --------------------------------------------------------------- dedupe / stillness


def _solid_frame(color, size=(50, 50)) -> bytes:
    im = Image.new("RGB", size, color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_is_static_true_for_identical_frames():
    frames = [_solid_frame((10, 10, 10)) for _ in range(6)]
    assert imageops.is_static(frames) is True


def test_is_static_false_for_changing_frames():
    frames = [_solid_frame((i * 40 % 255, 10, 10)) for i in range(6)]
    assert imageops.is_static(frames) is False


def test_dedupe_frames_collapses_repeats():
    frames = [_solid_frame((10, 10, 10))] * 3 + [_solid_frame((200, 10, 10))] * 3
    kept = imageops.dedupe_frames(frames)
    assert len(kept) == 2


def test_dedupe_frames_empty():
    assert imageops.dedupe_frames([]) == []


def test_is_static_real_demo_burst_shape():
    """Mirrors the actual measured demo result: 0/10 frames differed in a
    1.2s burst on the real, static hCaptcha challenge."""
    frames = [_solid_frame((77, 88, 99)) for _ in range(10)]
    assert imageops.is_static(frames) is True


# --------------------------------------------------------------- motion analysis


def test_motion_analysis_picks_fastest_mover():
    frames = generate_animated_frames(n_frames=20)
    result = imageops.motion_analysis(frames)
    assert len(result.tracks) >= 2
    chosen, info = imageops.pick_mover(result, "fastest")
    assert chosen is not None
    speeds = {row["id"]: row["mean_speed"] for row in info["tracks"]}
    assert speeds[chosen.id] == max(speeds.values())
    assert speeds[chosen.id] > 10.0  # the fast mover moves ~14px/frame


def test_motion_analysis_picks_highest_jumper():
    frames = generate_highest_jump_frames(n_frames=20)
    result = imageops.motion_analysis(frames)
    assert len(result.tracks) >= 2
    chosen, info = imageops.pick_mover(result, "highest")
    assert chosen is not None
    amps = {row["id"]: row["vertical_amplitude"] for row in info["tracks"]}
    assert amps[chosen.id] == max(amps.values())
    assert amps[chosen.id] > 50.0  # the big-amplitude mover swings ~90px


def test_motion_analysis_static_frames_yield_no_tracks():
    frames = [_solid_frame((5, 5, 5), size=(200, 200)) for _ in range(10)]
    result = imageops.motion_analysis(frames)
    assert result.tracks == []
    chosen, info = imageops.pick_mover(result, "fastest")
    assert chosen is None
    assert info == {"tracks": []}


def test_motion_analysis_too_few_frames():
    frames = [_solid_frame((5, 5, 5)) for _ in range(2)]
    result = imageops.motion_analysis(frames)
    assert result.tracks == []


def test_pick_mover_ambiguous_flag():
    """Two movers with near-identical speed (8 vs 8.3 px/frame, well within
    the 10% margin) should be flagged ambiguous — the signal solve.py uses
    to fall back to a vision tie-break."""
    frames = []
    for i in range(15):
        im = Image.new("RGB", (300, 200), (20, 20, 20))
        draw = ImageDraw.Draw(im)
        draw.ellipse([40 + 8 * i - 10, 90 - 10, 40 + 8 * i + 10, 90 + 10], fill=(220, 60, 60))
        draw.ellipse([40 + 8.3 * i - 10, 140 - 10, 40 + 8.3 * i + 10, 140 + 10], fill=(60, 140, 220))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        frames.append(buf.getvalue())
    result = imageops.motion_analysis(frames)
    assert len(result.tracks) >= 2
    _chosen, info = imageops.pick_mover(result, "fastest")
    assert info.get("ambiguous") is True


def test_pick_mover_different_criterion():
    """Class-2 'different' criterion: pick the direction outlier vs the
    group. Two movers travel horizontally, one travels vertically."""
    frames = []
    for i in range(15):
        im = Image.new("RGB", (300, 300), (20, 20, 20))
        draw = ImageDraw.Draw(im)
        draw.ellipse([40 + 10 * i - 10, 60 - 10, 40 + 10 * i + 10, 60 + 10], fill=(220, 60, 60))
        draw.ellipse([40 + 10 * i - 10, 120 - 10, 40 + 10 * i + 10, 120 + 10], fill=(60, 140, 220))
        draw.ellipse([200 - 10, 40 + 10 * i - 10, 200 + 10, 40 + 10 * i + 10], fill=(60, 200, 90))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        frames.append(buf.getvalue())
    result = imageops.motion_analysis(frames)
    assert len(result.tracks) == 3
    chosen, info = imageops.pick_mover(result, "different")
    assert chosen is not None
    # the vertically-moving track should be the outlier
    assert chosen.net_direction()[1] != pytest.approx(0.0)
    assert abs(chosen.net_direction()[0]) < abs(chosen.net_direction()[1])


def test_build_tiebreak_composite_dimensions():
    frames = generate_animated_frames(n_frames=10)
    result = imageops.motion_analysis(frames)
    composite = imageops.build_tiebreak_composite(frames, result)
    base = Image.open(io.BytesIO(frames[-1]))
    assert composite.size == base.size


def test_track_features():
    from orchestrator.captcha.imageops import Track

    t = Track(id=0, centroids=[(0.0, 0.0), (10.0, 0.0), (20.0, 0.0)], frame_indices=[0, 1, 2])
    assert t.n_frames == 3
    assert t.path_length() == pytest.approx(20.0)
    assert t.mean_speed() == pytest.approx(10.0)
    assert t.vertical_amplitude() == pytest.approx(0.0)
    assert t.net_direction() == pytest.approx((1.0, 0.0))
    assert t.curvature() == pytest.approx(1.0)  # straight line


def test_frame_diff_score_identical_is_zero():
    a = _solid_frame((50, 50, 50))
    assert imageops.frame_diff_score(a, a) == pytest.approx(0.0)


def test_frame_diff_score_different_is_positive():
    a = _solid_frame((0, 0, 0))
    b = _solid_frame((255, 255, 255))
    assert imageops.frame_diff_score(a, b) > 100.0


# --------------------------------------------------------------- vision prompts


def test_vision_prompts_are_strict_json_instructions():
    from orchestrator.captcha import vision_prompts

    p1 = vision_prompts.structure_prompt("select all animals")
    assert "select all animals" in p1
    assert "JSON" in p1

    p2 = vision_prompts.select_prompt("select the birds", 4, 4)
    assert "4x4" in p2
    assert "1 to 16" in p2

    p3 = vision_prompts.tiebreak_prompt(
        "click the fastest", "fastest", [{"label": "A", "mean_speed": 5.0, "vertical_amplitude": 1.0, "path_length": 10.0, "curvature": 1.0}]
    )
    assert "A:" in p3


def test_parse_json_response_plain():
    from orchestrator.captcha.vision_prompts import parse_json_response

    assert parse_json_response('{"cells": [1, 2], "confidence": 0.9}') == {"cells": [1, 2], "confidence": 0.9}


def test_parse_json_response_with_code_fence():
    from orchestrator.captcha.vision_prompts import parse_json_response

    text = '```json\n{"cells": [3], "confidence": 0.8, "misaligned": false}\n```'
    parsed = parse_json_response(text)
    assert parsed == {"cells": [3], "confidence": 0.8, "misaligned": False}


def test_parse_json_response_with_surrounding_prose():
    from orchestrator.captcha.vision_prompts import parse_json_response

    text = 'Sure, here is my answer:\n{"letter": "B", "confidence": 0.6, "reason": "ok"}\nHope that helps!'
    parsed = parse_json_response(text)
    assert parsed == {"letter": "B", "confidence": 0.6, "reason": "ok"}


def test_parse_json_response_garbage():
    from orchestrator.captcha.vision_prompts import parse_json_response

    assert parse_json_response("not json at all") is None
    assert parse_json_response("") is None
    assert parse_json_response(None) is None  # type: ignore[arg-type]


# --------------------------------------------------------------- tool registration


def test_captcha_solve_registered():
    from orchestrator.tools.registry import all_schemas, families, parallel_safe

    schemas = {s["name"]: s for s in all_schemas()}
    assert "captcha_solve" in schemas
    assert parallel_safe("captcha_solve") is False
    assert families().get("captcha_solve") == "browser"
    props = schemas["captcha_solve"]["parameters"]["properties"]
    assert "action" in props and "url_substr" in props


def test_captcha_tool_unknown_action():
    from orchestrator.tools.captcha import _captcha

    out = _captcha(action="bogus")
    assert out.startswith("error: unknown action")


# --------------------------------------------------------------- detect._extract_json
#
# Regression tests for a real bug caught by testing this live against the
# actual hCaptcha demo: Playwright MCP's browser_evaluate wraps its return
# value as "### Result\n{...}" followed by a "### Ran Playwright code"
# section that ECHOES THE SOURCE JS (itself full of braces), then
# "### Open tabs" / "### Page". A naive find("{")/rfind("}") swallowed that
# entire trailing appendix as part of the "JSON", and json.loads then failed
# on it — confirmed to reproduce on the pre-fix code before being fixed with
# a balanced-brace scan.


def test_extract_json_ignores_trailing_playwright_appendix():
    from orchestrator.captcha.detect import _extract_json

    text = (
        '### Result\n{\n  "vendor": "hcaptcha",\n  "checkbox_rect": {"x": 33, "y": 249}\n}\n'
        "### Ran Playwright code\n```js\n"
        "await page.evaluate('() => ({ x: 1, y: { z: 2 } })');\n"
        "```\n### Open tabs\n- 0: (current) [Demo](https://example.com)\n"
    )
    parsed = _extract_json(text)
    assert parsed == {"vendor": "hcaptcha", "checkbox_rect": {"x": 33, "y": 249}}


def test_extract_json_handles_nested_and_string_braces():
    from orchestrator.captcha.detect import _extract_json

    text = '### Result\n{"a": {"b": 1}, "note": "contains a brace } inside a string"}\n### trailer {not json'
    parsed = _extract_json(text)
    assert parsed == {"a": {"b": 1}, "note": "contains a brace } inside a string"}


def test_extract_json_no_object_returns_none():
    from orchestrator.captcha.detect import _extract_json

    assert _extract_json("no braces here at all") is None
    assert _extract_json("") is None
    assert _extract_json(None) is None  # type: ignore[arg-type]


def test_extract_json_unbalanced_returns_none():
    from orchestrator.captcha.detect import _extract_json

    assert _extract_json('{"a": 1') is None


# --------------------------------------------------------------- candidate ranking (rank_movers)
#
# `imageops.rank_movers` backs `solve._solve_animated`'s registration-
# verified candidate search: when the best-ranked position's click never
# registers, the next-ranked track's position is tried instead. These tests
# check the ITERATION ORDER it produces is correct and agrees with
# `pick_mover`'s own top pick.


def test_rank_movers_orders_fastest_descending():
    frames = generate_animated_frames(n_frames=20)
    result = imageops.motion_analysis(frames)
    ranked = imageops.rank_movers(result, "fastest")
    assert len(ranked) == len(result.tracks)
    speeds = [t.mean_speed() for t in ranked]
    assert speeds == sorted(speeds, reverse=True)


def test_rank_movers_orders_highest_descending():
    frames = generate_highest_jump_frames(n_frames=20)
    result = imageops.motion_analysis(frames)
    ranked = imageops.rank_movers(result, "highest")
    amps = [t.vertical_amplitude() for t in ranked]
    assert amps == sorted(amps, reverse=True)


def test_rank_movers_top_pick_matches_pick_mover():
    for gen, criterion in (
        (generate_animated_frames, "fastest"),
        (generate_highest_jump_frames, "highest"),
    ):
        frames = gen(n_frames=20)
        result = imageops.motion_analysis(frames)
        chosen, _info = imageops.pick_mover(result, criterion)
        ranked = imageops.rank_movers(result, criterion)
        assert ranked[0].id == chosen.id


def test_rank_movers_different_criterion_orders_by_direction_outlier():
    frames = []
    for i in range(15):
        im = Image.new("RGB", (300, 300), (20, 20, 20))
        draw = ImageDraw.Draw(im)
        draw.ellipse([40 + 10 * i - 10, 60 - 10, 40 + 10 * i + 10, 60 + 10], fill=(220, 60, 60))
        draw.ellipse([40 + 10 * i - 10, 120 - 10, 40 + 10 * i + 10, 120 + 10], fill=(60, 140, 220))
        draw.ellipse([200 - 10, 40 + 10 * i - 10, 200 + 10, 40 + 10 * i + 10], fill=(60, 200, 90))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        frames.append(buf.getvalue())
    result = imageops.motion_analysis(frames)
    chosen, _info = imageops.pick_mover(result, "different")
    ranked = imageops.rank_movers(result, "different")
    assert len(ranked) == 3
    assert ranked[0].id == chosen.id


def test_rank_movers_empty_tracks():
    from orchestrator.captcha.imageops import MotionResult

    assert imageops.rank_movers(MotionResult(tracks=[]), "fastest") == []


# --------------------------------------------------------------- refusal detection (looks_like_refusal)
#
# Regression coverage for the requirement that a vision-provider REFUSAL
# (e.g. "I can't help analyze ... a CAPTCHA image") is reported honestly as
# `vision_refused`, never silently treated the same as a malformed/empty
# reply nor used to fabricate a choice. `looks_like_refusal` is only ever
# consulted by callers AFTER `parse_json_response` has already failed, so a
# legitimate JSON answer (which never matches these phrasings) can't be
# misclassified.


def test_looks_like_refusal_detects_the_reported_phrasing():
    from orchestrator.captcha.vision_prompts import looks_like_refusal

    assert looks_like_refusal("I can't help analyze this — it looks like a CAPTCHA image.") is True


def test_looks_like_refusal_detects_common_phrasings():
    from orchestrator.captcha.vision_prompts import looks_like_refusal

    assert looks_like_refusal("I'm sorry, but I can't assist with that request.") is True
    assert looks_like_refusal("I am not able to help with CAPTCHA-solving.") is True
    assert looks_like_refusal("Sorry, this goes against my guidelines.") is True
    assert looks_like_refusal("I must decline to analyze this image.") is True


def test_looks_like_refusal_case_insensitive():
    from orchestrator.captcha.vision_prompts import looks_like_refusal

    assert looks_like_refusal("I CAN'T HELP with that.") is True


def test_looks_like_refusal_does_not_flag_normal_text():
    from orchestrator.captcha.vision_prompts import looks_like_refusal

    assert looks_like_refusal("not json at all") is False
    assert looks_like_refusal("") is False
    assert looks_like_refusal(None) is False
    assert looks_like_refusal("Sure! Here is a description of the image.") is False
    assert looks_like_refusal('{"cells": [1, 2], "confidence": 0.9}') is False


# --------------------------------------------------------------- solve._solve_static: vision refusal handling
#
# These mock only the network/CDP-facing boundaries (`capture.
# capture_canvas_png`, `vision.analyze`) — everything else runs for real
# (JSON parsing, refusal detection, the actual control flow in
# `_solve_static`) so the ASSERTION is about solve.py's own logic, not a
# fully-scripted fake.


def _png_bytes_rgb(size=(100, 100)) -> bytes:
    im = Image.new("RGB", size, (40, 40, 40))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


async def _fake_capture_canvas_png_ok(conn, cid, fallback_clip=None, fallback_scale=2.0):
    return _png_bytes_rgb(), None


def _run_solve_static(monkeypatch, structure_reply: str, frame_info: dict | None = None):
    from orchestrator.captcha import capture, solve
    from orchestrator import vision as vision_mod

    monkeypatch.setattr(capture, "capture_canvas_png", _fake_capture_canvas_png_ok)
    monkeypatch.setattr(vision_mod, "analyze", lambda *a, **k: structure_reply)

    fi = frame_info or {"canvas_rect": {"x": 0.0, "y": 0.0, "width": 100.0, "height": 100.0}, "prompt_text": "pick animals"}
    return asyncio.run(
        solve._solve_static(
            conn=None,
            challenge_ctx=1,
            frame_info=fi,
            iframe_rect={"x": 0.0, "y": 0.0, "width": 200.0, "height": 200.0},
            instruction_hint=None,
        )
    )


def test_solve_static_reports_vision_refusal_not_fabricated_choice(monkeypatch):
    ok, note = _run_solve_static(
        monkeypatch, "I can't help analyze this — it looks like a CAPTCHA image."
    )
    assert ok is False
    assert note.startswith("needs_human: vision_refused:")


def test_solve_static_distinguishes_unparseable_garbage_from_refusal(monkeypatch):
    ok, note = _run_solve_static(monkeypatch, "asdkjhasdkjh not json and not a refusal either")
    assert ok is False
    assert note.startswith("needs_human:")
    assert "vision_refused" not in note
    assert "could not parse" in note


def test_solve_static_normal_json_reply_is_unaffected(monkeypatch):
    """Non-regression: a well-formed structure reply that legitimately
    reports no grid (kind=text) still gets the pre-existing 'unsupported
    captcha kind' outcome, not a refusal/parse-failure misclassification."""
    ok, note = _run_solve_static(
        monkeypatch,
        '{"kind": "text", "rows": 1, "cols": 1, "prompt": "type the characters", "confidence": 0.9, "reason": "no grid"}',
    )
    assert ok is False
    assert note.startswith("needs_human: unsupported captcha kind")
    assert "vision_refused" not in note


# --------------------------------------------------------------- solve._solve_animated: registration-verified candidate search
#
# Reproduces the live failure this was built to fix: a click on the
# CV/vision-chosen track's position can land on background (never
# registers), and the fix is to try the NEXT-ranked track's position rather
# than only ever retrying the same spot. `cdp.click_humanlike` and
# `detect.read_challenge_frame` are mocked (no real CDP connection); the CV
# motion pipeline and candidate ranking run for real against synthetic
# frames.


def test_solve_animated_tries_next_candidate_when_first_never_registers(monkeypatch):
    from orchestrator.captcha import capture, cdp, detect, solve

    frames = generate_animated_frames(width=400, height=300, n_frames=20)
    canvas_rect = {"x": 0.0, "y": 0.0, "width": 400.0, "height": 300.0}
    iframe_rect = {"x": 0.0, "y": 0.0, "width": 400.0, "height": 300.0}
    frame_info = {"canvas_rect": canvas_rect, "prompt_text": "click the one that moves fastest"}

    async def fake_burst_frames(conn, cid, duration_ms=2000, interval_ms=90):
        return frames, None

    async def fake_capture_canvas_png_no_data(conn, cid, fallback_clip=None, fallback_scale=2.0):
        # No fresh recapture available in this test (returned WITHOUT an
        # error, so `_capture_with_ctx_retry` doesn't try to re-resolve a
        # context against a fake `conn`) — candidates fall back to their
        # original burst centroids, which is fine for this check.
        return None, None

    clicked_points: list[tuple[float, float]] = []

    async def fake_click_humanlike(conn, x, y, **kwargs):
        clicked_points.append((round(x, 1), round(y, 1)))

    call_state = {"n": 0}

    async def fake_read_challenge_frame(conn, ctx):
        call_state["n"] += 1
        # Candidate 1 gets its full 1-initial + 2-retry allotment (3 reads),
        # all "Skip" (never registers); candidate 2's first click (the 4th
        # read overall) registers as "Next".
        label = "Next" if call_state["n"] >= 4 else "Skip"
        return {
            "has_canvas": True,
            "canvas_rect": canvas_rect,
            "submit_label": label,
            "submit_rect": {"x": 300.0, "y": 400.0, "width": 80.0, "height": 30.0},
        }

    monkeypatch.setattr(capture, "burst_frames", fake_burst_frames)
    monkeypatch.setattr(capture, "capture_canvas_png", fake_capture_canvas_png_no_data)
    monkeypatch.setattr(cdp, "click_humanlike", fake_click_humanlike)
    monkeypatch.setattr(detect, "read_challenge_frame", fake_read_challenge_frame)

    registered, note = asyncio.run(
        solve._solve_animated(
            conn=None,
            challenge_ctx=1,
            frame_info=frame_info,
            iframe_rect=iframe_rect,
            instruction_hint=None,
        )
    )

    assert registered is True
    assert call_state["n"] == 4
    # At least two genuinely distinct candidate positions were dispatched —
    # proof the search actually moved to a different track, not just
    # re-nudging the same one.
    assert len(set(clicked_points)) >= 2
    assert "candidate 1" in note and "candidate 2" in note
    assert "registered" in note.lower()


def test_solve_animated_gives_up_after_max_candidates_exhausted(monkeypatch):
    """Every candidate fails to register — bounded by `_MAX_ANIMATED_CANDIDATES`,
    never an infinite search, and the failure note names every attempt."""
    from orchestrator.captcha import capture, cdp, detect, solve

    frames = generate_animated_frames(width=400, height=300, n_frames=20)
    canvas_rect = {"x": 0.0, "y": 0.0, "width": 400.0, "height": 300.0}
    iframe_rect = {"x": 0.0, "y": 0.0, "width": 400.0, "height": 300.0}
    frame_info = {"canvas_rect": canvas_rect, "prompt_text": "click the one that moves fastest"}

    async def fake_burst_frames(conn, cid, duration_ms=2000, interval_ms=90):
        return frames, None

    async def fake_capture_canvas_png_no_data(conn, cid, fallback_clip=None, fallback_scale=2.0):
        return None, None

    async def fake_click_humanlike(conn, x, y, **kwargs):
        pass

    async def fake_read_challenge_frame(conn, ctx):
        return {"has_canvas": True, "canvas_rect": canvas_rect, "submit_label": "Skip"}

    refresh_clicks = []

    async def fake_refresh_challenge(conn, frame_info_, iframe_rect_, note):
        refresh_clicks.append(note)
        return False, f"{note}; clicked refresh after exhausting click retries"

    monkeypatch.setattr(capture, "burst_frames", fake_burst_frames)
    monkeypatch.setattr(capture, "capture_canvas_png", fake_capture_canvas_png_no_data)
    monkeypatch.setattr(cdp, "click_humanlike", fake_click_humanlike)
    monkeypatch.setattr(detect, "read_challenge_frame", fake_read_challenge_frame)
    monkeypatch.setattr(solve, "_refresh_challenge", fake_refresh_challenge)

    registered, note = asyncio.run(
        solve._solve_animated(
            conn=None,
            challenge_ctx=1,
            frame_info=frame_info,
            iframe_rect=iframe_rect,
            instruction_hint=None,
        )
    )

    assert registered is False
    n_candidates = frames and len(imageops.motion_analysis(frames).tracks)
    expected_candidates = min(n_candidates, solve._MAX_ANIMATED_CANDIDATES)
    assert len(refresh_clicks) == 1
    for i in range(1, expected_candidates + 1):
        assert f"candidate {i}" in note


# --------------------------------------------------------------- solve.class1_only
#
# Verifies the class1-only entry point correctly SKIPS an animated
# challenge (rather than attempting or solving it) and reports the served
# prompt — the core behavior `--class1-only` in the live test driver relies
# on to bound its reload loop.


def test_class1_only_skips_an_animated_challenge(monkeypatch):
    from orchestrator.captcha import cdp, detect, solve

    class _FakeConn:
        async def close(self):
            pass

    async def fake_open_connection(url_substr, cdp_endpoint):
        return _FakeConn()

    async def fake_detect_host_via_conn(conn):
        return detect.DetectResult(
            present=True,
            vendor="hcaptcha",
            checkbox_rect={"x": 0.0, "y": 0.0, "width": 80.0, "height": 80.0},
            challenge_rect={"x": 0.0, "y": 0.0, "width": 700.0, "height": 600.0},
            challenge_visible=True,
            solved=False,
            token_field="h-captcha-response",
        )

    async def fake_click_checkbox(conn, checkbox_rect):
        pass

    frame_info = {
        "has_canvas": True,
        "canvas_rect": {"x": 0.0, "y": 0.0, "width": 500.0, "height": 470.0},
        "prompt_text": "click the character who jumps the highest",
    }

    async def fake_wait_for_canvas(conn, timeout=None, poll_interval=None):
        return 1, frame_info

    animated_frames = generate_animated_frames(n_frames=5)

    async def fake_capture_with_ctx_retry(conn, ctx, capture_fn):
        return animated_frames, None, ctx

    monkeypatch.setattr(solve, "_open_connection", fake_open_connection)
    monkeypatch.setattr(detect, "detect_host_via_conn", fake_detect_host_via_conn)
    monkeypatch.setattr(solve, "_click_checkbox", fake_click_checkbox)
    monkeypatch.setattr(solve, "_wait_for_canvas", fake_wait_for_canvas)
    monkeypatch.setattr(solve, "_capture_with_ctx_retry", fake_capture_with_ctx_retry)
    # `animated_frames` are genuinely moving synthetic frames, so the real
    # `imageops.is_static` correctly reports False — no need to mock it.

    result = solve.class1_only(url_substr="hcaptcha")
    assert result.startswith("skipped:")
    assert "jumps the highest" in result


# --------------------------------------------------------------- parked/never-visible challenge iframe guard
#
# Reproduces a real live finding (2026-09-12): an animated challenge's
# canvas rendered internally and its prompt text read correctly via CDP
# (`has_canvas=True`), but the host page's own iframe rect for it stayed at
# the documented idle/parked position (`y=-9999`, `challenge_visible=False`
# in `detect.DetectResult`) the entire time — meaning every click computed
# from that rect was guaranteed to land off-screen and could never
# register, no matter how good the candidate search is. Both entry points
# (`class1_only` and `solve`) must catch this FAST via `challenge_visible`
# rather than burning a full click search against dead coordinates.


def test_class1_only_reports_when_challenge_iframe_never_becomes_visible(monkeypatch):
    from orchestrator.captcha import detect, solve

    class _FakeConn:
        async def close(self):
            pass

    async def fake_open_connection(url_substr, cdp_endpoint):
        return _FakeConn()

    async def fake_detect_host_via_conn(conn):
        return detect.DetectResult(
            present=True,
            vendor="hcaptcha",
            checkbox_rect={"x": 33.0, "y": 249.0, "width": 302.0, "height": 76.0},
            challenge_rect={"x": 1.0, "y": -9999.0, "width": 300.0, "height": 150.0},
            challenge_visible=False,  # the real, live-observed condition
            solved=False,
            token_field="h-captcha-response",
        )

    async def fake_click_checkbox(conn, checkbox_rect):
        pass

    frame_info = {
        "has_canvas": True,
        "canvas_rect": {"x": 10.0, "y": 10.0, "width": 500.0, "height": 470.0},
        "prompt_text": "Please click on the character who jumps the highest",
    }

    async def fake_wait_for_canvas(conn, timeout=None, poll_interval=None):
        return 13, frame_info

    monkeypatch.setattr(solve, "_open_connection", fake_open_connection)
    monkeypatch.setattr(detect, "detect_host_via_conn", fake_detect_host_via_conn)
    monkeypatch.setattr(solve, "_click_checkbox", fake_click_checkbox)
    monkeypatch.setattr(solve, "_wait_for_canvas", fake_wait_for_canvas)

    result = solve.class1_only(url_substr="hcaptcha")
    assert result.startswith("needs_human:")
    assert "never became visible on-screen" in result
    assert "-9999" in result or "parked" in result


def test_solve_reports_when_challenge_iframe_never_becomes_visible(monkeypatch):
    from orchestrator.captcha import detect, solve

    class _FakeConn:
        async def close(self):
            pass

    async def fake_open_connection(url_substr, cdp_endpoint):
        return _FakeConn()

    async def fake_detect_host_via_conn(conn):
        return detect.DetectResult(
            present=True,
            vendor="hcaptcha",
            checkbox_rect={"x": 33.0, "y": 249.0, "width": 302.0, "height": 76.0},
            challenge_rect={"x": 1.0, "y": -9999.0, "width": 300.0, "height": 150.0},
            challenge_visible=False,
            solved=False,
            token_field="h-captcha-response",
        )

    async def fake_click_checkbox(conn, checkbox_rect):
        pass

    frame_info = {
        "has_canvas": True,
        "canvas_rect": {"x": 10.0, "y": 10.0, "width": 500.0, "height": 470.0},
        "prompt_text": "Please click on the character who jumps the highest",
    }

    async def fake_wait_for_canvas(conn, timeout=None, poll_interval=None):
        return 13, frame_info

    monkeypatch.setattr(solve, "_open_connection", fake_open_connection)
    monkeypatch.setattr(detect, "detect_host_via_conn", fake_detect_host_via_conn)
    monkeypatch.setattr(solve, "_click_checkbox", fake_click_checkbox)
    monkeypatch.setattr(solve, "_wait_for_canvas", fake_wait_for_canvas)

    # This condition never resolves across retries in this test (detect_host
    # always reports the same parked state), so `solve()` correctly exhausts
    # its attempts rather than looping forever — bound it to 1 attempt and a
    # short budget so the test itself stays fast.
    result = solve.solve(url_substr="hcaptcha", max_attempts=1, wall_clock_budget=10.0)
    assert result.startswith("needs_human:")
    assert "never became visible on-screen" in result


# --------------------------------------------------------------- single-channel fix (2026-09-12)
#
# Regression coverage for the real root cause behind every prior live
# failure: host-page reads (iframe rects, the response token) went through a
# SEPARATE channel (Playwright MCP's `browser_evaluate`, which acts on
# whichever tab MCP considers "active") than the one raw CDP used to click
# and read the challenge frame — so with more than one tab open on the same
# URL, a solve could click on ONE tab while reading rects from a DIFFERENT,
# still-parked one, guaranteeing every computed click landed off-screen.
# The fix makes host-page reads go over the exact SAME `cdp.Conn` a solve's
# clicks already use (`detect.detect_host_via_conn`, `cdp.evaluate_host`),
# resolves that connection's page target deterministically
# (`cdp.find_page_target`), and verifies the connected page's own identity
# before ever clicking it.


def test_find_page_target_picks_first_matching_page_case_insensitively(monkeypatch):
    from orchestrator.captcha import cdp

    targets = [
        {"type": "page", "url": "https://example.com/", "webSocketDebuggerUrl": "ws://a"},
        {"type": "page", "url": "https://ACCOUNTS.HCAPTCHA.com/demo", "id": "X", "webSocketDebuggerUrl": "ws://b"},
        {"type": "iframe", "url": "https://accounts.hcaptcha.com/inner", "webSocketDebuggerUrl": "ws://c"},
    ]
    monkeypatch.setattr(cdp, "_http_json", lambda endpoint, path: targets)

    target = cdp.find_page_target("hcaptcha", "http://127.0.0.1:9222")
    assert target["id"] == "X"
    assert cdp.find_page_ws_url("hcaptcha", "http://127.0.0.1:9222") == "ws://b"


def test_find_page_target_raises_when_nothing_matches(monkeypatch):
    from orchestrator.captcha import cdp

    monkeypatch.setattr(cdp, "_http_json", lambda endpoint, path: [])
    with pytest.raises(cdp.CDPError):
        cdp.find_page_target("hcaptcha", "http://127.0.0.1:9222")


def test_list_page_targets_returns_every_match_not_just_the_first(monkeypatch):
    """This is the exact live shape reported: three separate tabs all
    matching the same URL substring."""
    from orchestrator.captcha import cdp

    targets = [
        {"type": "page", "url": "https://accounts.hcaptcha.com/demo", "webSocketDebuggerUrl": "ws://a"},
        {"type": "page", "url": "https://accounts.hcaptcha.com/demo", "webSocketDebuggerUrl": "ws://b"},
        {"type": "page", "url": "about:blank", "webSocketDebuggerUrl": "ws://c"},
        {"type": "page", "url": "https://accounts.hcaptcha.com/demo", "webSocketDebuggerUrl": "ws://d"},
    ]
    monkeypatch.setattr(cdp, "_http_json", lambda endpoint, path: targets)

    matches = cdp.list_page_targets("hcaptcha", "http://127.0.0.1:9222")
    assert len(matches) == 3


def test_evaluate_host_omits_context_id_targeting_the_main_frame():
    """`evaluate_host` must NOT pass a `contextId` — that's what makes it
    read the page target's own main/host frame rather than a specific
    (possibly cross-origin) child context."""
    from orchestrator.captcha import cdp

    class _FakeConn:
        def __init__(self):
            self.sent = None

        async def send(self, method, params=None, timeout=20.0):
            self.sent = (method, params)
            return {"result": {"value": "https://accounts.hcaptcha.com/demo"}}

    conn = _FakeConn()
    value = asyncio.run(cdp.evaluate_host(conn, "location.href"))
    assert value == "https://accounts.hcaptcha.com/demo"
    method, params = conn.sent
    assert method == "Runtime.evaluate"
    assert "contextId" not in params
    assert params["expression"] == "location.href"


def test_build_detect_result_visible_vs_parked_thresholds():
    from orchestrator.captcha import detect

    visible = detect._build_detect_result(
        {
            "vendor": "hcaptcha",
            "checkbox_rect": {"x": 33, "y": 249, "width": 302, "height": 76},
            "challenge_rect": {"x": 90, "y": 11, "width": 520, "height": 570},
            "token_present": False,
            "token_field": "h-captcha-response",
        }
    )
    assert visible.present is True
    assert visible.challenge_visible is True

    parked = detect._build_detect_result(
        {
            "vendor": "hcaptcha",
            "challenge_rect": {"x": 1, "y": -9999, "width": 300, "height": 150},
            "token_present": False,
        }
    )
    assert parked.present is True
    assert parked.challenge_visible is False

    absent = detect._build_detect_result({"vendor": "none"})
    assert absent.present is False
    assert absent.challenge_visible is False


def test_detect_host_via_conn_reads_over_the_supplied_conn_only(monkeypatch):
    """The heart of the fix: `detect_host_via_conn` must call `cdp.
    evaluate_host` — the SAME-CONN channel — with the caller's own `conn`,
    never anything else, and must produce a result identical in shape to
    the Playwright-MCP path via the shared `_build_detect_result`."""
    from orchestrator.captcha import cdp, detect

    captured = {}

    async def fake_evaluate_host(conn, expression, timeout=20.0):
        captured["conn"] = conn
        captured["expression"] = expression
        return {
            "vendor": "hcaptcha",
            "checkbox_rect": {"x": 33, "y": 249, "width": 302, "height": 76},
            "challenge_rect": {"x": 90, "y": 11, "width": 520, "height": 570},
            "token_present": True,
            "token_field": "h-captcha-response",
        }

    monkeypatch.setattr(cdp, "evaluate_host", fake_evaluate_host)

    sentinel_conn = object()
    result = asyncio.run(detect.detect_host_via_conn(sentinel_conn))

    assert captured["conn"] is sentinel_conn
    assert captured["expression"] == detect._HOST_DETECT_EXPR
    assert "(() =>" in detect._HOST_DETECT_EXPR  # self-invoked, not a bare function literal
    assert result.present is True
    assert result.vendor == "hcaptcha"
    assert result.solved is True
    assert result.challenge_visible is True


def test_detect_host_via_conn_reports_cdp_error_not_a_crash(monkeypatch):
    from orchestrator.captcha import cdp, detect

    async def fake_evaluate_host(conn, expression, timeout=20.0):
        raise cdp.CDPError("connection closed")

    monkeypatch.setattr(cdp, "evaluate_host", fake_evaluate_host)

    result = asyncio.run(detect.detect_host_via_conn(object()))
    assert result.present is False
    assert result.error is not None
    assert "connection closed" in result.error


def test_detect_host_via_conn_reports_non_dict_result():
    from orchestrator.captcha import detect

    async def fake_evaluate_host(conn, expression, timeout=20.0):
        return None

    import orchestrator.captcha.cdp as cdp_mod

    orig = cdp_mod.evaluate_host
    cdp_mod.evaluate_host = fake_evaluate_host
    try:
        result = asyncio.run(detect.detect_host_via_conn(object()))
    finally:
        cdp_mod.evaluate_host = orig
    assert result.error is not None
    assert "no usable data" in result.error


def test_open_connection_resolves_one_target_and_verifies_its_identity(monkeypatch):
    """The full deterministic-target + sanity-check flow: resolve a single
    page target, connect to it, and confirm — over that SAME connection —
    that it is genuinely the page asked for before handing it back."""
    from orchestrator.captcha import cdp, solve

    target = {
        "id": "T1",
        "url": "https://accounts.hcaptcha.com/demo",
        "title": "hCAPTCHA Demo",
        "webSocketDebuggerUrl": "ws://127.0.0.1/T1",
    }
    monkeypatch.setattr(cdp, "find_page_target", lambda url_substr, endpoint: target)
    monkeypatch.setattr(cdp, "list_page_targets", lambda url_substr, endpoint: [target])

    class _FakeConn:
        def __init__(self):
            self.sent: list[str] = []
            self.closed = False

        async def send(self, method, params=None, timeout=20.0):
            self.sent.append(method)
            return {}

        async def close(self):
            self.closed = True

    fake_conn = _FakeConn()
    connect_calls = {}

    async def fake_connect(ws_url, target_id=None, target_url=None, **kwargs):
        connect_calls["ws_url"] = ws_url
        connect_calls["target_id"] = target_id
        return fake_conn

    monkeypatch.setattr(cdp.Conn, "connect", fake_connect)

    async def fake_evaluate_host(conn, expression, timeout=20.0):
        assert conn is fake_conn  # same channel used for both open + verify
        assert expression == "location.href"
        return "https://accounts.hcaptcha.com/demo"

    monkeypatch.setattr(cdp, "evaluate_host", fake_evaluate_host)

    conn = asyncio.run(solve._open_connection("hcaptcha", None))

    assert conn is fake_conn
    assert connect_calls == {"ws_url": "ws://127.0.0.1/T1", "target_id": "T1"}
    assert fake_conn.sent == ["Runtime.enable", "Page.enable"]
    assert fake_conn.closed is False


def test_open_connection_fails_loudly_on_a_document_identity_mismatch(monkeypatch):
    """If the connected page's own `location.href` doesn't match what was
    asked for, `_open_connection` must raise instead of silently handing
    back a connection to the wrong document — this is the explicit
    assertion-style guard the fix adds before any click is ever attempted."""
    from orchestrator.captcha import cdp, solve

    target = {
        "id": "T1",
        "url": "https://accounts.hcaptcha.com/demo",
        "webSocketDebuggerUrl": "ws://127.0.0.1/T1",
    }
    monkeypatch.setattr(cdp, "find_page_target", lambda url_substr, endpoint: target)
    monkeypatch.setattr(cdp, "list_page_targets", lambda url_substr, endpoint: [target])

    class _FakeConn:
        def __init__(self):
            self.closed = False

        async def send(self, method, params=None, timeout=20.0):
            return {}

        async def close(self):
            self.closed = True

    fake_conn = _FakeConn()

    async def fake_connect(ws_url, target_id=None, target_url=None, **kwargs):
        return fake_conn

    monkeypatch.setattr(cdp.Conn, "connect", fake_connect)

    async def fake_evaluate_host(conn, expression, timeout=20.0):
        return "https://example.com/somewhere-completely-different"

    monkeypatch.setattr(cdp, "evaluate_host", fake_evaluate_host)

    with pytest.raises(cdp.CDPError, match="does not match"):
        asyncio.run(solve._open_connection("hcaptcha", None))

    assert fake_conn.closed is True  # never leaked a connection to the wrong page


def test_open_connection_warns_when_more_than_one_tab_matches(monkeypatch):
    """Ambiguity (the exact live condition — three simultaneous demo tabs)
    must be visible in debug output, even though the fix means it no longer
    causes a wrong click: whichever target is picked is used consistently."""
    from orchestrator.captcha import cdp, solve

    target = {"id": "T1", "url": "https://accounts.hcaptcha.com/demo", "title": "A", "webSocketDebuggerUrl": "ws://a"}
    other = {"id": "T2", "url": "https://accounts.hcaptcha.com/demo", "title": "B", "webSocketDebuggerUrl": "ws://b"}
    monkeypatch.setattr(cdp, "find_page_target", lambda url_substr, endpoint: target)
    monkeypatch.setattr(cdp, "list_page_targets", lambda url_substr, endpoint: [target, other])

    class _FakeConn:
        async def send(self, method, params=None, timeout=20.0):
            return {}

        async def close(self):
            pass

    async def fake_connect(ws_url, target_id=None, target_url=None, **kwargs):
        return _FakeConn()

    monkeypatch.setattr(cdp.Conn, "connect", fake_connect)

    async def fake_evaluate_host(conn, expression, timeout=20.0):
        return "https://accounts.hcaptcha.com/demo"

    monkeypatch.setattr(cdp, "evaluate_host", fake_evaluate_host)

    debug_lines: list[str] = []
    monkeypatch.setattr(solve, "_debug", lambda msg, start=None: debug_lines.append(msg))

    asyncio.run(solve._open_connection("hcaptcha", None))

    assert any("WARNING" in line and "2 open tabs" in line and "T1" in line for line in debug_lines)
