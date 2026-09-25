"""Notch silhouette path — square top (flush to screen), rounded bottom only.

Borrowed from Boring Notch's shape idea (top small / bottom large radii), but
because our width exactly equals the hardware notch we keep the TOP corners
SQUARE so there is never a seam or gap against the physical cutout.
"""

from __future__ import annotations

BOTTOM_RADIUS = 14.0


def notch_path(width: float, height: float, bottom_radius: float = BOTTOM_RADIUS):
    """Return an ``NSBezierPath`` for a notch-shaped panel.

    Coordinate space is the view's own bounds (origin bottom-left):
      * top edge at y=height (flush, square corners)
      * bottom edge at y=0 with rounded corners of ``bottom_radius``
    """
    from AppKit import NSBezierPath

    w = float(width)
    h = float(height)
    r = min(float(bottom_radius), w / 2.0, h / 2.0)
    if r < 0:
        r = 0.0

    path = NSBezierPath.bezierPath()
    # Start at top-left (square), across the top, down the right side, round
    # the bottom-right, across the bottom, round the bottom-left, close.
    path.moveToPoint_((0.0, h))
    path.lineToPoint_((w, h))          # top edge — square corners
    path.lineToPoint_((w, r))          # right side down to bottom radius
    # Bottom-right quarter-circle into the bottom edge (clockwise from right).
    path.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise_(
        (w - r, r), r, 0.0, 270.0, True
    )
    path.lineToPoint_((r, 0.0))        # bottom edge
    # Bottom-left quarter-circle up the left side.
    path.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise_(
        (r, r), r, 270.0, 180.0, True
    )
    path.lineToPoint_((0.0, h))        # left side back to top
    path.closePath()
    return path


def top_corner_points(width: float, height: float) -> tuple[tuple[float, float], tuple[float, float]]:
    """Pure-python top-left / top-right corner points (no arcs at the top)."""
    return ((0.0, float(height)), (float(width), float(height)))


def bottom_is_rounded(bottom_radius: float = BOTTOM_RADIUS) -> bool:
    return float(bottom_radius) > 0.0
