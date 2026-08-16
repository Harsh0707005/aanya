"""One-off dev utility: renders aanya's PWA icons as plain PNGs, no image
library required (Pillow isn't a project dependency and this repo avoids
adding one just to draw a few flat-color squares).

Mark: a minimal three-bar "waveform" glyph in aanya's existing amber accent
(see CLAUDE.md's HUD notes — #EDB561 is already her established color) on a
near-black rounded square, echoing the same live-waveform visual language as
the on-screen HUD instead of inventing a new mark.

Not imported at runtime — run manually (`python client/generate_icons.py`)
whenever the icons need regenerating; the output PNGs are committed.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

BG = (11, 13, 16)  # #0b0d10 — matches the app's own --bg
BAR = (237, 181, 97)  # #EDB561 — aanya's established amber accent

OUT_DIR = Path(__file__).resolve().parent / "icons"


def _rounded_rect_mask(size: int, radius: int) -> list[list[bool]]:
    r2 = radius * radius
    mask = [[True] * size for _ in range(size)]
    for y in range(radius):
        for x in range(radius):
            dx, dy = radius - x - 1, radius - y - 1
            inside = dx * dx + dy * dy <= r2
            for (px, py) in (
                (x, y),
                (size - 1 - x, y),
                (x, size - 1 - y),
                (size - 1 - x, size - 1 - y),
            ):
                mask[py][px] = inside
    return mask


def _bars(size: int, *, maskable: bool) -> list[list[bool]]:
    """Three vertical bars, short/tall/short, centered — a waveform glyph."""
    on = [[False] * size for _ in range(size)]
    # Maskable icons need extra padding (the OS may crop to a circle), so the
    # glyph sits in a smaller safe zone for that variant.
    pad = size * (0.34 if maskable else 0.24)
    usable = size - 2 * pad
    bar_w = usable / 5.0
    gap = bar_w * 0.6
    heights = [0.45, 0.9, 0.6]  # fraction of usable height, per bar
    total_w = bar_w * 3 + gap * 2
    start_x = (size - total_w) / 2
    cy = size / 2
    for i, h_frac in enumerate(heights):
        bar_h = usable * h_frac
        x0 = start_x + i * (bar_w + gap)
        x1 = x0 + bar_w
        y0 = cy - bar_h / 2
        y1 = cy + bar_h / 2
        for y in range(size):
            if y0 <= y < y1:
                for x in range(size):
                    if x0 <= x < x1:
                        on[y][x] = True
    return on


def _render(size: int, *, maskable: bool = False) -> bytes:
    radius = 0 if maskable else int(size * 0.22)
    mask = _rounded_rect_mask(size, radius) if radius else [[True] * size for _ in range(size)]
    bars = _bars(size, maskable=maskable)
    rows = []
    for y in range(size):
        row = bytearray([0])  # filter type 0 (none)
        for x in range(size):
            if not mask[y][x]:
                row += bytes((0, 0, 0, 0))
                continue
            if bars[y][x]:
                row += bytes((*BAR, 255))
            else:
                row += bytes((*BG, 255))
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(raw, 9)
    return sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for size in (16, 32, 180, 192, 512):
        (OUT_DIR / f"icon-{size}.png").write_bytes(_render(size))
    (OUT_DIR / "maskable-512.png").write_bytes(_render(512, maskable=True))
    print(f"wrote icons to {OUT_DIR}")


if __name__ == "__main__":
    main()
