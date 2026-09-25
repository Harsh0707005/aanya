"""Notch band geometry — measured ground truth for MacBook Air M2 (Mac14,2).

AppKit window frames use BOTTOM-LEFT origin. The window's TOP edge stays pinned
to the screen top and grows DOWNWARD:

    origin = (x0, SCREEN_H - H_window),  size = (NOTCH_W, H_window)

Collapsed H=32 sits entirely behind the physical notch (invisible).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

# Measured on Harsh's MacBook Air M2 (Mac14,2) — do not re-derive.
NOTCH_X0 = 646.0
NOTCH_W = 179.0
BAND_H = 32.0
SCREEN_H = 956.0
NOTCH_X1 = NOTCH_X0 + NOTCH_W  # 825.0
NOTCH_CENTER_X = NOTCH_X0 + NOTCH_W / 2.0  # 735.5

# Named height variants: collapsed = band only; compact/expanded add content.
CONTENT_H_COMPACT = 14.0   # listening / thinking — visible below the band
CONTENT_H_EXPANDED = 62.0  # speaking — room for ~2 lines of answer text
H_COLLAPSED = BAND_H                          # 32
H_COMPACT = BAND_H + CONTENT_H_COMPACT        # 46
H_EXPANDED = BAND_H + CONTENT_H_EXPANDED      # 94


class NotchMode(Enum):
    """Display topology for the notch surface."""

    NOTCHED = "notched"          # (a) built-in display with a hardware notch
    NON_NOTCHED = "non_notched"  # (b) built-in without a notch
    EXTERNAL = "external"        # (c) main/chosen screen is external / notched elsewhere


@dataclass(frozen=True)
class NotchRect:
    """Authoritative notch band in AppKit screen coordinates (bottom-left)."""

    x0: float
    x1: float
    width: float
    band_h: float
    screen_h: float = SCREEN_H

    @property
    def center_x(self) -> float:
        return self.x0 + self.width / 2.0

    def window_frame(self, height: float) -> tuple[float, float, float, float]:
        """AppKit bottom-left frame (x, y, w, h) for total window height.

        TOP edge is always at screen_h. Origin.y = screen_h - height.
        """
        h = float(height)
        return (self.x0, self.screen_h - h, self.width, h)

    def frame_for_content_h(self, content_h: float) -> tuple[float, float, float, float]:
        """Frame when `content_h` points of content sit below the band."""
        return self.window_frame(self.band_h + float(content_h))

    def collapsed_frame(self) -> tuple[float, float, float, float]:
        return self.window_frame(H_COLLAPSED)

    def compact_frame(self) -> tuple[float, float, float, float]:
        return self.window_frame(H_COMPACT)

    def expanded_frame(self) -> tuple[float, float, float, float]:
        return self.window_frame(H_EXPANDED)


def measured_rect() -> NotchRect:
    """Fallback rect from the measured constants (no AppKit required)."""
    return NotchRect(
        x0=NOTCH_X0,
        x1=NOTCH_X1,
        width=NOTCH_W,
        band_h=BAND_H,
        screen_h=SCREEN_H,
    )


def rect_from_aux_areas(aux_left, aux_right, screen_h: float | None = None) -> NotchRect | None:
    """Derive notch rect from NSScreen auxiliaryTopLeft/RightArea.

    x0 = auxLeft.origin.x + auxLeft.size.width
    x1 = auxRight.origin.x
    band_h from either area's height (should match safeAreaInsets.top).
    """
    try:
        lx = float(aux_left.origin.x)
        lw = float(aux_left.size.width)
        lh = float(aux_left.size.height)
        rx = float(aux_right.origin.x)
        rh = float(aux_right.size.height)
    except Exception:
        return None
    x0 = lx + lw
    x1 = rx
    width = x1 - x0
    if width <= 0:
        return None
    band = max(lh, rh)
    if band <= 0:
        return None
    sh = float(screen_h) if screen_h is not None else SCREEN_H
    return NotchRect(x0=x0, x1=x1, width=width, band_h=band, screen_h=sh)


def probe_screen(screen=None) -> dict[str, Any]:
    """Read live NSScreen metrics. Returns a dict; never raises."""
    out: dict[str, Any] = {"ok": False}
    try:
        from AppKit import NSScreen

        s = screen or NSScreen.mainScreen()
        if s is None:
            out["error"] = "no mainScreen"
            return out
        frame = s.frame()
        out["frame"] = {
            "x": float(frame.origin.x),
            "y": float(frame.origin.y),
            "w": float(frame.size.width),
            "h": float(frame.size.height),
        }
        out["backingScaleFactor"] = float(s.backingScaleFactor())
        try:
            insets = s.safeAreaInsets()
            out["safeAreaInsets"] = {
                "top": float(insets.top),
                "left": float(insets.left),
                "bottom": float(insets.bottom),
                "right": float(insets.right),
            }
        except Exception as exc:
            out["safeAreaInsets"] = None
            out["safeAreaInsets_error"] = str(exc)
        try:
            al = s.auxiliaryTopLeftArea()
            ar = s.auxiliaryTopRightArea()
            out["auxiliaryTopLeftArea"] = {
                "x": float(al.origin.x),
                "y": float(al.origin.y),
                "w": float(al.size.width),
                "h": float(al.size.height),
            }
            out["auxiliaryTopRightArea"] = {
                "x": float(ar.origin.x),
                "y": float(ar.origin.y),
                "w": float(ar.size.width),
                "h": float(ar.size.height),
            }
        except Exception as exc:
            out["auxiliaryTopLeftArea"] = None
            out["auxiliaryTopRightArea"] = None
            out["aux_error"] = str(exc)
        out["ok"] = True
    except Exception as exc:
        out["error"] = str(exc)
    return out


def detect_mode(screen=None) -> tuple[NotchMode, str]:
    """Classify the display. Only NOTCHED is implemented by the surface."""
    try:
        from AppKit import NSScreen
    except ImportError:
        return NotchMode.NON_NOTCHED, "AppKit unavailable"

    try:
        main = screen or NSScreen.mainScreen()
        screens = list(NSScreen.screens() or [])
    except Exception as exc:
        return NotchMode.NON_NOTCHED, f"NSScreen probe failed: {exc}"

    def _top(s) -> float:
        try:
            return float(s.safeAreaInsets().top)
        except Exception:
            return 0.0

    def _has_usable_aux(s) -> bool:
        try:
            al = s.auxiliaryTopLeftArea()
            ar = s.auxiliaryTopRightArea()
            rect = rect_from_aux_areas(al, ar, float(s.frame().size.height))
            return rect is not None and rect.width > 0 and rect.band_h > 0
        except Exception:
            return False

    if main is None:
        return NotchMode.NON_NOTCHED, "no main screen"

    main_top = _top(main)
    any_notched = any(_top(s) > 0 for s in screens)

    # Built-in notched: safeAreaInsets.top > 0 and usable aux pair.
    if main_top > 0 and _has_usable_aux(main):
        return NotchMode.NOTCHED, ""

    # External: main has no notch but another screen does, OR main isn't the
    # built-in (heuristic: main has top==0 while another has top>0).
    if main_top == 0 and any_notched:
        return (
            NotchMode.EXTERNAL,
            "mode (c) not implemented in this build — main screen has no notch "
            "but another display does",
        )

    # Main screen lacks insets; treat as non-notched built-in (or unknown).
    if main_top == 0:
        return (
            NotchMode.NON_NOTCHED,
            "mode (b) not implemented in this build — safeAreaInsets.top == 0 "
            "on the main display",
        )

    # top > 0 but aux pair unusable — still report as notched-ish failure.
    return (
        NotchMode.EXTERNAL,
        "mode (c) not implemented in this build — notch insets present but "
        "auxiliary areas unavailable",
    )


def current_rect(screen=None) -> NotchRect:
    """Live rect from aux areas, falling back to measured constants."""
    try:
        from AppKit import NSScreen

        s = screen or NSScreen.mainScreen()
        if s is not None:
            al = s.auxiliaryTopLeftArea()
            ar = s.auxiliaryTopRightArea()
            sh = float(s.frame().size.height)
            derived = rect_from_aux_areas(al, ar, sh)
            if derived is not None:
                return derived
    except Exception:
        pass
    return measured_rect()


def diagnostics(screen=None) -> dict[str, Any]:
    """All geometry numbers for --status and the numeric self-test."""
    mode, reason = detect_mode(screen)
    rect = current_rect(screen)
    probe = probe_screen(screen)
    collapsed = rect.collapsed_frame()
    compact = rect.compact_frame()
    expanded = rect.expanded_frame()
    return {
        "mode": mode.value,
        "mode_reason": reason,
        "measured_constants": {
            "NOTCH_X0": NOTCH_X0,
            "NOTCH_X1": NOTCH_X1,
            "NOTCH_W": NOTCH_W,
            "BAND_H": BAND_H,
            "SCREEN_H": SCREEN_H,
            "NOTCH_CENTER_X": NOTCH_CENTER_X,
            "H_COLLAPSED": H_COLLAPSED,
            "H_COMPACT": H_COMPACT,
            "H_EXPANDED": H_EXPANDED,
            "CONTENT_H_COMPACT": CONTENT_H_COMPACT,
            "CONTENT_H_EXPANDED": CONTENT_H_EXPANDED,
        },
        "rect": {
            "x0": rect.x0,
            "x1": rect.x1,
            "width": rect.width,
            "band_h": rect.band_h,
            "screen_h": rect.screen_h,
            "center_x": rect.center_x,
        },
        "frames": {
            "collapsed": {"x": collapsed[0], "y": collapsed[1], "w": collapsed[2], "h": collapsed[3]},
            "compact": {"x": compact[0], "y": compact[1], "w": compact[2], "h": compact[3]},
            "expanded": {"x": expanded[0], "y": expanded[1], "w": expanded[2], "h": expanded[3]},
        },
        "probe": probe,
    }


def numeric_self_check(rect: NotchRect | None = None) -> list[str]:
    """Pure-Python assertions usable without a window. Returns error strings."""
    r = rect or measured_rect()
    errors: list[str] = []
    if r.x0 != 646.0:
        errors.append(f"x0={r.x0} != 646.0")
    if r.x1 != 825.0:
        errors.append(f"x1={r.x1} != 825.0")
    if r.width != 179.0:
        errors.append(f"width={r.width} != 179.0")
    if r.band_h != 32.0:
        errors.append(f"band_h={r.band_h} != 32.0")
    if r.center_x != 735.5:
        errors.append(f"center_x={r.center_x} != 735.5")

    collapsed = r.collapsed_frame()
    if collapsed != (646.0, 924.0, 179.0, 32.0):
        errors.append(f"collapsed frame {collapsed} != (646.0, 924.0, 179.0, 32.0)")
    # TOP edge at screen top
    for name, frame in (
        ("collapsed", collapsed),
        ("compact", r.compact_frame()),
        ("expanded", r.frame_for_content_h(62.0)),
    ):
        x, y, w, h = frame
        top = y + h
        if top != r.screen_h:
            errors.append(f"{name} top={top} != screen_h={r.screen_h}")
        if w != r.width:
            errors.append(f"{name} width={w} != {r.width}")
        cx = x + w / 2.0
        if cx != r.center_x:
            errors.append(f"{name} center_x={cx} != {r.center_x}")

    expanded = r.frame_for_content_h(62.0)
    # 956 - 94 = 862 (the brief '892' in the task brief is inconsistent with
    # origin=(x0, SCREEN_H - H) and top-edge==SCREEN_H).
    if expanded != (646.0, 862.0, 179.0, 94.0):
        errors.append(f"expanded(content_h=62) {expanded} != (646.0, 862.0, 179.0, 94.0)")
    return errors
