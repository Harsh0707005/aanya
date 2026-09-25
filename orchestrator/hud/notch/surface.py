"""Native macOS notch voice surface — a renderer on the voice event bus.

Owns an NSPanel parked on the hardware notch band. Idle = ordered out, no
timer. Expand/collapse uses a brief ~60 fps NSTimer that invalidates itself
the instant the spring settles. Never becomes key; never steals focus.
"""

from __future__ import annotations

import math
import os
import sys
import time

import objc
from AppKit import (
    NSAppearance,
    NSBezierPath,
    NSColor,
    NSFont,
    NSFontAttributeName,
    NSForegroundColorAttributeName,
    NSMakeRect,
    NSMutableParagraphStyle,
    NSPanel,
    NSTextAlignmentCenter,
    NSTimer,
    NSView,
)
from Foundation import NSMutableAttributedString
from PyObjCTools import AppHelper

from ...voice import events
from . import geometry, shape

# --- AppKit constants (spelled out; see panel.py) ---
_STYLE_BORDERLESS = 0
_STYLE_NONACTIVATING_PANEL = 1 << 7
_LEVEL = 24 + 3  # NSMainMenuWindowLevel + 3 == 27
_BEHAVIOR_CAN_JOIN_ALL_SPACES = 1 << 0
_BEHAVIOR_STATIONARY = 1 << 4
_BEHAVIOR_FULLSCREEN_AUXILIARY = 1 << 8
_BEHAVIOR_IGNORES_CYCLE = 1 << 6

# Colours — pure black fill; warm amber accent only (aanya).
_FILL = (0.0, 0.0, 0.0, 1.0)                 # #000000
_ACCENT = (0xD9 / 255.0, 0xA3 / 255.0, 0x5C / 255.0)  # #d9a35c
_TEXT = (0xF5 / 255.0, 0xF5 / 255.0, 0xF7 / 255.0)    # #f5f5f7
_LIP_ALPHA = 0.05

# Level meter: fixed dB window on the same int16 RMS the voice loop publishes.
# Full scale = 32768. Map -60 dBFS → 0.0 and -12 dBFS → 1.0 (clamped). No
# peak-hold auto-gain — a loud first block used to pin the peak and collapse
# every later speech sample to ~floor height in the compact panel.
_LEVEL_FS = 32768.0
_LEVEL_DB_FLOOR = -60.0
_LEVEL_DB_CEIL = -12.0
_N_BARS = 6
_BAR_MIN_H = 2.0
_BAR_PAD = 2.0


def rms_to_level(rms: float) -> float:
    """Map published utterance RMS (int16 scale) to a [0, 1] meter level."""
    value = max(0.0, float(rms))
    if value <= 0.0:
        return 0.0
    db = 20.0 * math.log10(value / _LEVEL_FS)
    span = _LEVEL_DB_CEIL - _LEVEL_DB_FLOOR
    if span <= 0.0:
        return 0.0
    return max(0.0, min(1.0, (db - _LEVEL_DB_FLOOR) / span))


def level_bar_height(norm: float, content_h: float) -> float:
    """Rendered bar height in points; stays inside the visible content band."""
    max_h = max(4.0, float(content_h) - 2.0 * _BAR_PAD)
    return max(_BAR_MIN_H, min(max_h, float(norm) * max_h))

# Speaking answer text — 2-line cap inside the visible band below the notch.
_ANSWER_FONT_SIZE = 10.5
_ANSWER_MAX_LINES = 2
_ANSWER_BOTTOM_CLEARANCE = 12.0
_ANSWER_SIDE_INSET = 8.0

# Animation
_ANIM_DT = 1.0 / 60.0
_ANIM_MAX_S = 0.40
_ANIM_SETTLE = 0.35          # approx 300 ms feel
_SPRING_STIFFNESS = 180.0
_SPRING_DAMPING = 22.0

_DEBUG = os.environ.get("AANYA_NOTCH_DEBUG", "").strip() in {"1", "true", "yes", "on"}


def _dbg(msg: str) -> None:
    if _DEBUG:
        print(f"[notch {time.monotonic():.3f}] {msg}", file=sys.stderr, flush=True)


def _answer_line_height(font_size: float = _ANSWER_FONT_SIZE) -> float:
    """AppKit default line height for the speaking answer font."""
    font = NSFont.systemFontOfSize_weight_(font_size, 0.0)
    try:
        from AppKit import NSLayoutManager

        return float(NSLayoutManager.alloc().init().defaultLineHeightForFont_(font))
    except Exception:
        return float(font.ascender() - font.descender() + font.leading()) or 12.0


def layout_answer_text(
    text: str,
    panel_width: float,
    content_h: float,
    *,
    font_size: float = _ANSWER_FONT_SIZE,
    max_lines: int = _ANSWER_MAX_LINES,
    bottom_clearance: float = _ANSWER_BOTTOM_CLEARANCE,
    bottom_radius: float = shape.BOTTOM_RADIUS,
    side_inset: float = _ANSWER_SIDE_INSET,
) -> dict:
    """Compute speaking-answer layout in view coords (origin = panel bottom-left).

    The text block is vertically centred in the *visible* band
    ``[bottom_pad, content_h]`` (below the hardware notch), capped at
    ``max_lines``, and kept clear of the bottom rounded-corner zone.
    """
    from AppKit import (
        NSLayoutManager,
        NSParagraphStyleAttributeName,
        NSStringDrawingTruncatesLastVisibleLine,
        NSStringDrawingUsesLineFragmentOrigin,
    )

    raw = (text or "").strip()
    bottom_pad = max(float(bottom_clearance), float(bottom_radius))
    avail_w = max(1.0, float(panel_width) - 2.0 * float(side_inset))
    safe_h = max(0.0, float(content_h) - bottom_pad)
    font = NSFont.systemFontOfSize_weight_(font_size, 0.0)
    lh = float(NSLayoutManager.alloc().init().defaultLineHeightForFont_(font)) or 12.0
    # AppKit needs a hair more than N*lineHeight before the Nth line fragment fits.
    max_text_h = min(lh * max_lines + 2.0, safe_h)

    para = NSMutableParagraphStyle.alloc().init()
    para.setAlignment_(NSTextAlignmentCenter)
    para.setLineBreakMode_(0)  # word wrap; TruncatesLastVisibleLine supplies ellipsis
    attrs = {
        NSFontAttributeName: font,
        NSParagraphStyleAttributeName: para,
    }
    opts_full = NSStringDrawingUsesLineFragmentOrigin
    opts_draw = opts_full | NSStringDrawingTruncatesLastVisibleLine

    if not raw:
        return {
            "text_rect": (float(side_inset), bottom_pad, avail_w, 0.0),
            "line_count": 0,
            "unconstrained_lines": 0,
            "truncated": False,
            "font_size": float(font_size),
            "bottom_pad": bottom_pad,
            "content_h": float(content_h),
            "line_height": lh,
            "attrs": attrs,
            "draw_options": opts_draw,
            "display_text": "",
        }

    s = NSMutableAttributedString.alloc().initWithString_attributes_(raw, attrs)
    full = s.boundingRectWithSize_options_context_(
        (avail_w, 10000.0), opts_full, None
    )
    full_h = float(full.size.height)
    unconstrained_lines = max(1, int(round(full_h / lh))) if full_h > 0 else 0

    capped = s.boundingRectWithSize_options_context_(
        (avail_w, max_text_h), opts_draw, None
    )
    draw_h = min(max_text_h, max(lh, float(capped.size.height)))
    line_count = min(max_lines, max(1, int(round(draw_h / lh))))

    # Centre the text block inside the safe visible region.
    safe_mid = bottom_pad + safe_h / 2.0
    text_y = safe_mid - draw_h / 2.0
    if text_y < bottom_pad:
        text_y = bottom_pad
    if text_y + draw_h > float(content_h):
        text_y = float(content_h) - draw_h
    text_y = max(bottom_pad, text_y)

    return {
        "text_rect": (float(side_inset), float(text_y), avail_w, float(draw_h)),
        "line_count": int(line_count),
        "unconstrained_lines": int(unconstrained_lines),
        "truncated": unconstrained_lines > max_lines,
        "font_size": float(font_size),
        "bottom_pad": bottom_pad,
        "content_h": float(content_h),
        "line_height": lh,
        "attrs": attrs,
        "draw_options": opts_draw,
        "display_text": raw,
    }


class NotchPanel(NSPanel):
    """Non-activating, non-key floating panel over the notch band."""

    def canBecomeKeyWindow(self):
        return False

    def canBecomeMainWindow(self):
        return False


class NotchView(NSView):
    """Draws the black notch silhouette + current scene."""

    def initWithFrame_owner_(self, frame, owner):
        self = objc.super(NotchView, self).initWithFrame_(frame)
        if self is None:
            return None
        self._owner = owner
        return self

    def isOpaque(self):
        return False

    def drawRect_(self, rect):
        owner = self._owner
        if owner is None:
            return
        bounds = self.bounds()
        w = float(bounds.size.width)
        h = float(bounds.size.height)
        if w <= 0 or h <= 0:
            return

        path = shape.notch_path(w, h, shape.BOTTOM_RADIUS)
        NSColor.colorWithCalibratedRed_green_blue_alpha_(*_FILL).set()
        path.fill()

        # Subtle bottom-only lip highlight — never touches the top edge.
        try:
            lip = NSBezierPath.bezierPath()
            r = min(shape.BOTTOM_RADIUS, w / 2.0, h / 2.0)
            if r > 0 and h > geometry.BAND_H:
                lip.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise_(
                    (w - r, r), r, 10.0, 270.0, True
                )
                lip.lineToPoint_((r, 0.0))
                lip.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise_(
                    (r, r), r, 270.0, 170.0, True
                )
                NSColor.colorWithCalibratedWhite_alpha_(1.0, _LIP_ALPHA).set()
                lip.setLineWidth_(1.0)
                lip.stroke()
        except Exception:
            pass

        phase = owner._phase
        content_top = h - geometry.BAND_H  # y of the band bottom in view coords
        if content_top <= 1.0:
            return  # fully collapsed — nothing visible below the hardware

        if phase == "listening":
            owner._draw_listening(w, content_top)
        elif phase == "capturing":
            owner._draw_level_bars(w, content_top)
        elif phase == "processing":
            owner._draw_thinking(w, content_top)
        elif phase == "speaking":
            owner._draw_speaking(w, content_top, h)
        elif phase in ("muted", "keyboard"):
            owner._draw_quiet_glyph(w, content_top, phase)
        elif phase == "notice":
            owner._draw_notice(w, content_top)


class NotchSurface:
    """Owns the panel + view; all methods assume the AppKit main thread."""

    def __init__(self, rect: geometry.NotchRect | None = None):
        self._rect = rect or geometry.current_rect()
        self._phase = "idle"
        self._height = float(geometry.H_COLLAPSED)
        self._target_h = float(geometry.H_COLLAPSED)
        self._vel = 0.0
        self._anim_timer = None
        self._anim_started = 0.0
        self._level_timer = None
        self._think_timer = None
        self._listen_timer = None
        self._notice_token = 0
        self._tool_name = ""
        self._answer = ""
        self._transcript = ""
        self._notice = ""
        self._bars = [0.0] * _N_BARS
        self._think_t0 = 0.0
        self._listen_t0 = 0.0
        self._ordered_out = True
        self._build()

    # ---------- construction ----------

    def _build(self):
        x, y, w, h = self._rect.collapsed_frame()
        panel = NotchPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(x, y, w, h),
            _STYLE_BORDERLESS | _STYLE_NONACTIVATING_PANEL,
            2,  # NSBackingStoreBuffered
            False,
        )
        panel.setFloatingPanel_(True)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(NSColor.clearColor())
        panel.setTitleVisibility_(1)  # NSWindowTitleHidden
        panel.setTitlebarAppearsTransparent_(True)
        panel.setMovable_(False)
        panel.setHasShadow_(False)
        panel.setReleasedWhenClosed_(False)
        panel.setLevel_(_LEVEL)
        panel.setCollectionBehavior_(
            _BEHAVIOR_FULLSCREEN_AUXILIARY
            | _BEHAVIOR_STATIONARY
            | _BEHAVIOR_CAN_JOIN_ALL_SPACES
            | _BEHAVIOR_IGNORES_CYCLE
        )
        panel.setIgnoresMouseEvents_(True)
        panel.setHidesOnDeactivate_(False)
        try:
            from AppKit import NSAppearanceNameDarkAqua

            panel.setAppearance_(NSAppearance.appearanceNamed_(NSAppearanceNameDarkAqua))
        except Exception:
            try:
                panel.setAppearance_(NSAppearance.appearanceNamed_("NSAppearanceNameDarkAqua"))
            except Exception:
                pass

        view = NotchView.alloc().initWithFrame_owner_(NSMakeRect(0, 0, w, h), self)
        view.setWantsLayer_(True)
        panel.setContentView_(view)

        self._panel = panel
        self._view = view
        # Start fully out — idle must be free.
        panel.orderOut_(None)

    # ---------- geometry ----------

    def _apply_height(self, height: float) -> None:
        height = max(geometry.H_COLLAPSED, float(height))
        self._height = height
        x, y, w, h = self._rect.window_frame(height)
        self._panel.setFrame_display_(NSMakeRect(x, y, w, h), True)
        self._view.setFrame_(NSMakeRect(0, 0, w, h))
        self._view.setNeedsDisplay_(True)

    def _set_target_height(self, height: float) -> None:
        self._target_h = max(geometry.H_COLLAPSED, float(height))
        if abs(self._height - self._target_h) < 0.25 and abs(self._vel) < 0.5:
            self._apply_height(self._target_h)
            self._stop_anim()
            if self._target_h <= geometry.H_COLLAPSED + 0.5 and self._phase in (
                "idle",
                "notice_done",
            ):
                self._collapse_out()
            return
        self._start_anim()

    def _start_anim(self) -> None:
        if self._ordered_out:
            self._ordered_out = False
            self._panel.orderFrontRegardless()
        if self._anim_timer is not None:
            return
        self._anim_started = time.monotonic()
        self._anim_timer = NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
            _ANIM_DT, True, lambda _t: self._anim_tick()
        )

    def _stop_anim(self) -> None:
        t = self._anim_timer
        self._anim_timer = None
        if t is not None:
            try:
                t.invalidate()
            except Exception:
                pass

    def _anim_tick(self) -> None:
        # Damped spring toward target; hard-stop after _ANIM_MAX_S.
        dt = _ANIM_DT
        elapsed = time.monotonic() - self._anim_started
        force = _SPRING_STIFFNESS * (self._target_h - self._height)
        self._vel += (force - _SPRING_DAMPING * self._vel) * dt
        self._height += self._vel * dt
        settled = (
            abs(self._target_h - self._height) < 0.3 and abs(self._vel) < 1.0
        ) or elapsed >= _ANIM_MAX_S
        if settled:
            self._height = self._target_h
            self._vel = 0.0
            self._apply_height(self._height)
            self._stop_anim()
            if self._height <= geometry.H_COLLAPSED + 0.5 and self._phase in (
                "idle",
                "notice_done",
            ):
                self._collapse_out()
            return
        self._apply_height(self._height)

    def _collapse_out(self) -> None:
        """Fully idle: height 32, then orderOut. No timer left running."""
        self._stop_anim()
        self._stop_level_timer()
        self._stop_think_timer()
        self._stop_listen_timer()
        self._apply_height(geometry.H_COLLAPSED)
        self._panel.orderOut_(None)
        self._ordered_out = True
        _dbg(
            f"collapsed orderOut height={self._height} "
            f"frame={self._frame_tuple()}"
        )

    def _frame_tuple(self):
        f = self._panel.frame()
        return (
            float(f.origin.x),
            float(f.origin.y),
            float(f.size.width),
            float(f.size.height),
        )

    def _ensure_front(self) -> None:
        if self._ordered_out:
            self._ordered_out = False
            self._panel.orderFrontRegardless()

    # ---------- timers (must die when leaving their state) ----------

    def _stop_level_timer(self) -> None:
        t = self._level_timer
        self._level_timer = None
        if t is not None:
            try:
                t.invalidate()
            except Exception:
                pass

    def _stop_think_timer(self) -> None:
        t = self._think_timer
        self._think_timer = None
        if t is not None:
            try:
                t.invalidate()
            except Exception:
                pass

    def _stop_listen_timer(self) -> None:
        t = self._listen_timer
        self._listen_timer = None
        if t is not None:
            try:
                t.invalidate()
            except Exception:
                pass

    def _start_level_timer(self) -> None:
        if self._level_timer is not None:
            return
        self._level_timer = NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
            _ANIM_DT, True, lambda _t: self._level_decay_tick()
        )

    def _level_decay_tick(self) -> None:
        if self._phase != "capturing":
            self._stop_level_timer()
            return
        # Smooth decay between ~33 Hz level events.
        changed = False
        for i, v in enumerate(self._bars):
            nv = v * 0.88
            if nv < 0.01:
                nv = 0.0
            if nv != v:
                self._bars[i] = nv
                changed = True
        if changed:
            self._view.setNeedsDisplay_(True)

    def _start_listen_timer(self) -> None:
        if self._listen_timer is not None:
            return
        self._listen_t0 = time.monotonic()
        # ~12 fps is enough for a slow breath; dies the instant phase changes.
        self._listen_timer = NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
            1.0 / 12.0, True, lambda _t: self._listen_tick()
        )

    def _listen_tick(self) -> None:
        if self._phase != "listening":
            self._stop_listen_timer()
            return
        self._view.setNeedsDisplay_(True)

    def _start_think_timer(self) -> None:
        if self._think_timer is not None:
            return
        self._think_t0 = time.monotonic()
        self._think_timer = NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
            1.0 / 30.0, True, lambda _t: self._think_tick()
        )

    def _think_tick(self) -> None:
        if self._phase != "processing":
            self._stop_think_timer()
            return
        self._view.setNeedsDisplay_(True)

    # ---------- event rendering ----------

    def render(self, payload) -> None:
        kind, data = payload
        try:
            if kind == "state":
                self._render_state(str(data.get("phase") or ""))
            elif kind == "level":
                self._push_level(float(data.get("rms") or 0.0))
            elif kind == "transcript":
                self._transcript = str(data.get("text") or "")
                self._view.setNeedsDisplay_(True)
            elif kind == "tool":
                self._tool_name = str(data.get("name") or "").replace("_", " ")
                if self._phase == "processing":
                    self._view.setNeedsDisplay_(True)
            elif kind == "answer":
                self._answer = str(data.get("text") or "")
                # Speaking state usually arrives via state event; keep text ready.
                self._view.setNeedsDisplay_(True)
            elif kind == "notice":
                self._on_notice(str(data.get("text") or ""))
            elif kind == "task":
                # Lifecycle noise — never wedge the state machine.
                detail = str(data.get("title") or data.get("detail") or "")
                if detail and self._phase == "processing":
                    self._tool_name = detail[:40]
                    self._view.setNeedsDisplay_(True)
        except Exception as exc:
            print(f"[notch] render error ({kind}): {exc}", file=sys.stderr, flush=True)

    def _render_state(self, phase: str) -> None:
        if not phase:
            return
        prev = self._phase
        self._phase = phase
        _dbg(
            f"state {prev} -> {phase} height={self._height:.1f} "
            f"frame={self._frame_tuple()}"
        )

        if phase == "idle":
            self._tool_name = ""
            self._stop_level_timer()
            self._stop_think_timer()
            self._stop_listen_timer()
            self._bars = [0.0] * _N_BARS
            self._set_target_height(geometry.H_COLLAPSED)
            # If already at collapsed, order out immediately.
            if abs(self._height - geometry.H_COLLAPSED) < 0.5:
                self._collapse_out()
            return

        if phase == "listening":
            self._stop_think_timer()
            self._stop_level_timer()
            self._bars = [0.0] * _N_BARS
            self._ensure_front()
            self._set_target_height(geometry.H_COMPACT)
            self._start_listen_timer()
            self._view.setNeedsDisplay_(True)
            return

        if phase == "capturing":
            self._stop_think_timer()
            self._stop_listen_timer()
            self._ensure_front()
            self._set_target_height(geometry.H_COMPACT)
            self._start_level_timer()
            self._view.setNeedsDisplay_(True)
            return

        if phase == "processing":
            self._stop_level_timer()
            self._stop_listen_timer()
            self._bars = [0.0] * _N_BARS
            self._ensure_front()
            self._set_target_height(geometry.H_COMPACT)
            self._start_think_timer()
            self._view.setNeedsDisplay_(True)
            return

        if phase == "speaking":
            self._stop_level_timer()
            self._stop_think_timer()
            self._stop_listen_timer()
            self._ensure_front()
            self._set_target_height(geometry.H_EXPANDED)
            self._view.setNeedsDisplay_(True)
            return

        if phase in ("muted", "keyboard"):
            self._stop_level_timer()
            self._stop_think_timer()
            self._stop_listen_timer()
            self._ensure_front()
            self._set_target_height(geometry.H_COMPACT)
            self._view.setNeedsDisplay_(True)
            return

        # Unknown phase — ignore without wedging.
        self._phase = prev

    def _on_notice(self, text: str) -> None:
        self._notice = text
        self._notice_token += 1
        token = self._notice_token
        prev = self._phase
        self._phase = "notice"
        self._stop_level_timer()
        self._stop_think_timer()
        self._stop_listen_timer()
        self._ensure_front()
        self._set_target_height(geometry.H_COMPACT)
        self._view.setNeedsDisplay_(True)
        _dbg(f"notice {text!r}")

        def _later():
            if token != self._notice_token:
                return
            # Collapse back without wedging — restore idle if nothing else won.
            if self._phase == "notice":
                self._phase = "notice_done"
                self._set_target_height(geometry.H_COLLAPSED)

        # Brief transient (~1.6 s), then collapse. Use callAfter via a one-shot
        # timer that invalidates itself.
        NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
            1.6, False, lambda _t: _later()
        )
        # Keep prev around for debug only.
        del prev

    def _push_level(self, rms: float) -> None:
        if self._phase != "capturing":
            return
        # Shift left, append right — small live meter (~33 Hz level events).
        self._bars = self._bars[1:] + [rms_to_level(rms)]
        self._view.setNeedsDisplay_(True)

    # ---------- drawing helpers (called from NotchView.drawRect_) ----------

    def _draw_level_bars(self, width: float, content_h: float) -> None:
        n = len(self._bars)
        gap = 3.0
        bar_w = 3.0
        total = n * bar_w + (n - 1) * gap
        x0 = (width - total) / 2.0
        mid_y = content_h / 2.0
        max_h = max(4.0, content_h - 2.0 * _BAR_PAD)
        for i, level in enumerate(self._bars):
            h = level_bar_height(level, content_h)
            x = x0 + i * (bar_w + gap)
            y = mid_y - h / 2.0
            # Keep bars inside the visible content band (never into the notch).
            if y < 0.0:
                y = 0.0
            if y + h > content_h:
                y = max(0.0, content_h - h)
            NSColor.colorWithCalibratedRed_green_blue_alpha_(*_ACCENT, 0.95).set()
            NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                NSMakeRect(x, y, bar_w, min(h, max_h)), 1.2, 1.2
            ).fill()

    def _draw_listening(self, width: float, content_h: float) -> None:
        """Calm ready/attentive affordance — single amber pill, slow breath.

        Distinct at a glance from capturing (6-bar meter) and thinking (3 dots).
        """
        t = time.monotonic() - self._listen_t0
        # ~2.8 s period; opacity stays in a restrained mid-range.
        alpha = 0.30 + 0.45 * (0.5 + 0.5 * math.sin(t * (2.0 * math.pi / 2.8)))
        pill_w, pill_h = 11.0, 4.0
        x = (width - pill_w) / 2.0
        y = content_h / 2.0 - pill_h / 2.0
        NSColor.colorWithCalibratedRed_green_blue_alpha_(*_ACCENT, alpha).set()
        NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            NSMakeRect(x, y, pill_w, pill_h), 2.0, 2.0
        ).fill()

    def _draw_thinking(self, width: float, content_h: float) -> None:
        t = time.monotonic() - self._think_t0
        cy = content_h / 2.0 + (2.0 if self._tool_name else 0.0)
        spacing = 8.0
        r = 2.2
        cx = width / 2.0
        for i in range(3):
            # Slow opacity cycle, phase-offset per dot.
            phase = t * 2.2 + i * 0.85
            alpha = 0.25 + 0.70 * (0.5 + 0.5 * math.sin(phase))
            NSColor.colorWithCalibratedRed_green_blue_alpha_(*_ACCENT, alpha).set()
            x = cx + (i - 1) * spacing
            NSBezierPath.bezierPathWithOvalInRect_(
                NSMakeRect(x - r, cy - r, 2 * r, 2 * r)
            ).fill()
        if self._tool_name:
            label = f"working — {self._tool_name}"[:42]
            self._draw_centered_text(
                label,
                NSMakeRect(4, 1, width - 8, 10),
                8.0,
                (*_ACCENT, 0.55),
            )

    def _draw_speaking(self, width: float, content_h: float, full_h: float) -> None:
        del full_h  # layout uses content_h (visible band below the notch)
        text = (self._answer or self._transcript or "").strip()
        if not text:
            return
        layout = layout_answer_text(text, width, content_h)
        x, y, w, h = layout["text_rect"]
        if h <= 0:
            return
        color = NSColor.colorWithCalibratedRed_green_blue_alpha_(*_TEXT, 0.96)
        attrs = dict(layout["attrs"])
        attrs[NSForegroundColorAttributeName] = color
        s = NSMutableAttributedString.alloc().initWithString_attributes_(
            layout["display_text"], attrs
        )
        s.drawWithRect_options_context_(
            NSMakeRect(x, y, w, h),
            layout["draw_options"],
            None,
        )

    def _draw_quiet_glyph(self, width: float, content_h: float, phase: str) -> None:
        glyph = "🔇" if phase == "muted" else "⌨"
        # Avoid emoji colour noise — draw a simple dim amber mark instead.
        label = "muted" if phase == "muted" else "type"
        self._draw_centered_text(
            label,
            NSMakeRect(4, 1, width - 8, content_h - 2),
            9.0,
            (*_ACCENT, 0.45),
        )
        del glyph

    def _draw_notice(self, width: float, content_h: float) -> None:
        self._draw_centered_text(
            (self._notice or "")[:40],
            NSMakeRect(4, 1, width - 8, content_h - 2),
            9.0,
            (*_TEXT, 0.85),
        )

    def _draw_centered_text(
        self,
        text: str,
        rect,
        size: float,
        rgba,
        max_lines: int = 1,
    ) -> None:
        if not text:
            return
        para = NSMutableParagraphStyle.alloc().init()
        para.setAlignment_(NSTextAlignmentCenter)
        para.setLineBreakMode_(4)  # NSLineBreakByTruncatingTail
        if max_lines > 1:
            para.setLineBreakMode_(0)  # word wrap; we still clip via rect
        font = NSFont.systemFontOfSize_weight_(size, 0.0)
        color = NSColor.colorWithCalibratedRed_green_blue_alpha_(*rgba)
        attrs = {
            NSFontAttributeName: font,
            NSForegroundColorAttributeName: color,
            "NSParagraphStyle": para,
        }
        # Prefer the AppKit attribute constant when available.
        try:
            from AppKit import NSParagraphStyleAttributeName

            attrs = {
                NSFontAttributeName: font,
                NSForegroundColorAttributeName: color,
                NSParagraphStyleAttributeName: para,
            }
        except Exception:
            pass
        s = NSMutableAttributedString.alloc().initWithString_attributes_(text, attrs)
        # Draw into rect; AppKit clips.
        s.drawInRect_(rect)


def create_surface(rect: geometry.NotchRect | None = None) -> NotchSurface:
    return NotchSurface(rect=rect)


def install(surface: NotchSurface) -> None:
    """Subscribe to the voice bus; marshall every update onto the main thread."""

    def on_event(kind: str, data: dict) -> None:
        try:
            AppHelper.callAfter(surface.render, (kind, data))
        except Exception as exc:
            print(f"[notch] dropped event {kind}: {exc}", file=sys.stderr, flush=True)

    events.subscribe(on_event)
