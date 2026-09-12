"""Deterministic synthetic animated-CAPTCHA frame generators for testing
Class 2 (temporal/motion) solving, plus a loader for the real captured
hCaptcha canvas fixture used for Class 1 tests.

No matplotlib, no network — pure PIL, fully in-memory (frame generation) or
from a checked-in PNG (the real fixture). Used by BOTH
orchestrator/tools/tests/test_captcha.py (unit tests of the CV/tie-break
pipeline) and scripts/captcha_test_demo.py's --class2-synthetic mode — a
real hCaptcha animated challenge was never observed on the demo target
during development (it consistently served a static 4x4 grid — see
docs/captcha.md), so this synthetic fixture is what honestly exercises the
motion-tracking pipeline end to end.
"""
from __future__ import annotations

import io
import math
from pathlib import Path

from PIL import Image, ImageDraw

_HERE = Path(__file__).resolve().parent
REAL_HCAPTCHA_GRID_PNG = _HERE / "real_hcaptcha_grid_4x4.png"


def generate_animated_frames(
    width: int = 400,
    height: int = 300,
    n_frames: int = 20,
) -> list[bytes]:
    """Three circles moving in straight lines at different speeds, one much
    faster than the other two — the "click the one who moves fastest" shape.
    Fully deterministic (no randomness), so tests are reproducible.

    Returns a list of PNG bytes, one per frame.
    """
    # (start_x, start_y, vx, vy, radius, color)
    movers = [
        (40.0, 60.0, 14.0, 2.0, 14, (220, 60, 60)),   # fast, mostly horizontal
        (40.0, 150.0, 3.0, 1.0, 14, (60, 140, 220)),  # slow
        (40.0, 230.0, 4.0, 0.5, 14, (60, 200, 90)),   # slow-ish
    ]
    frames: list[bytes] = []
    for i in range(n_frames):
        im = Image.new("RGB", (width, height), (30, 30, 35))
        draw = ImageDraw.Draw(im)
        for sx, sy, vx, vy, r, color in movers:
            x = sx + vx * i
            y = sy + vy * i
            draw.ellipse([x - r, y - r, x + r, y + r], fill=color)
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        frames.append(buf.getvalue())
    return frames


def generate_highest_jump_frames(
    width: int = 400,
    height: int = 300,
    n_frames: int = 20,
) -> list[bytes]:
    """Three circles bobbing vertically (sine wave) at fixed x, one with a
    much larger amplitude — the "click the one who jumps highest" shape."""
    # (cx, base_y, amplitude, frequency, color)
    movers = [
        (80.0, 150.0, 90.0, 0.35, (220, 60, 60)),
        (200.0, 150.0, 15.0, 0.35, (60, 140, 220)),
        (320.0, 150.0, 20.0, 0.20, (60, 200, 90)),
    ]
    frames: list[bytes] = []
    for i in range(n_frames):
        im = Image.new("RGB", (width, height), (30, 30, 35))
        draw = ImageDraw.Draw(im)
        for cx, base_y, amp, freq, color in movers:
            y = base_y - abs(amp * math.sin(freq * i))
            r = 14
            draw.ellipse([cx - r, y - r, cx + r, y + r], fill=color)
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        frames.append(buf.getvalue())
    return frames


def load_real_hcaptcha_grid_png() -> bytes:
    return REAL_HCAPTCHA_GRID_PNG.read_bytes()
