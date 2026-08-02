"""The floating on-screen HUD — a Siri/Spotlight-style panel that appears when
the wake word fires, shows a live waveform while you talk, then the answer.

Why AppKit directly from Python (PyObjC) rather than a Swift app or an
Electron/Tauri shell: it stays in the SAME process and language as the voice
loop, so there's no IPC, no second toolchain, and no build step — while still
being genuinely native (real vibrancy, real window levels, floats over
fullscreen apps). The rest of aanya's device integration is already macOS-native
(screencapture, afplay, osascript), so this is consistent rather than a new
dependency class.

Everything here is a RENDERER. It subscribes to voice.events and owns no state
the voice loop needs — pull the HUD out and the terminal experience is
untouched.

Two AppKit rules this file exists to respect:
  1. Every UI call must happen on the main thread. Events arrive on the mic,
     announcer and worker threads, so `on_event` marshals via AppHelper.callAfter
     and never touches a view directly.
  2. A panel that takes focus would steal it from whatever you're working in.
     NSNonactivatingPanelMask + accessory activation policy keep the HUD
     visible and clickable without ever pulling you out of your app.
"""

import sys
import threading
import time

from AppKit import (
    NSApplication,
    NSBezierPath,
    NSColor,
    NSFont,
    NSMakeRect,
    NSPanel,
    NSScreen,
    NSTextField,
    NSView,
    NSVisualEffectView,
)
import objc
from PyObjCTools import AppHelper

from ..voice import audio, events

# --- AppKit constants, spelled out so this doesn't depend on which names a
# given PyObjC version happens to re-export. ---
_STYLE_BORDERLESS = 0
_STYLE_NONACTIVATING_PANEL = 1 << 7

_LEVEL_STATUS = 25  # above normal and floating windows, below screensaver

_BEHAVIOR_CAN_JOIN_ALL_SPACES = 1 << 0
_BEHAVIOR_STATIONARY = 1 << 4
_BEHAVIOR_FULLSCREEN_AUXILIARY = 1 << 8

_VE_MATERIAL_HUD = 13          # NSVisualEffectMaterialHUDWindow
_VE_BLENDING_BEHIND_WINDOW = 0
_VE_STATE_ACTIVE = 1

_ACTIVATION_ACCESSORY = 1      # no Dock icon, no menu bar

_PANEL_W = 620.0
_PANEL_H = 168.0
_BOTTOM_MARGIN = 96.0
_CORNER = 18.0

# How long an answer stays up before the HUD fades out on its own.
_ANSWER_DWELL_SECONDS = 12.0

_WAVE_BARS = 44
# RMS is on the int16 scale; speech sits well under this, so it maps a normal
# speaking voice across most of the bar height without clipping constantly.
_WAVE_FULL_SCALE = 4000.0


class WaveView(NSView):
    """Live mic level as a row of bars growing from the centre line.

    Fed by the same per-block RMS the endpointer already computes, so the
    waveform reflects exactly what aanya is hearing — when it stays flat, the
    mic genuinely isn't picking you up.
    """

    def initWithFrame_(self, frame):
        self = objc.super(WaveView, self).initWithFrame_(frame)
        if self is None:
            return None
        self._levels = [0.0] * _WAVE_BARS
        self._active = False
        return self

    def push_(self, value):
        self._levels = self._levels[1:] + [max(0.0, min(1.0, value))]
        self.setNeedsDisplay_(True)

    def setActive_(self, flag):
        self._active = bool(flag)
        if not flag:
            self._levels = [0.0] * _WAVE_BARS
        self.setNeedsDisplay_(True)

    def drawRect_(self, rect):
        bounds = self.bounds()
        width, height = bounds.size.width, bounds.size.height
        if width <= 0 or height <= 0:
            return
        mid = height / 2.0
        gap = 3.0
        bar_w = max(2.0, (width - gap * (_WAVE_BARS - 1)) / _WAVE_BARS)

        if self._active:
            NSColor.colorWithCalibratedRed_green_blue_alpha_(0.31, 0.79, 0.68, 1.0).set()
        else:
            NSColor.colorWithCalibratedRed_green_blue_alpha_(1, 1, 1, 0.22).set()

        for i, level in enumerate(self._levels):
            # A floor keeps the bar row visible (and clearly "listening") even
            # in silence, instead of collapsing into an empty strip.
            h = max(2.0, level * (height - 6.0))
            x = i * (bar_w + gap)
            path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                NSMakeRect(x, mid - h / 2.0, bar_w, h), bar_w / 2.0, bar_w / 2.0
            )
            path.fill()


class HudPanel:
    """Owns the window and its subviews. All methods here assume main thread.

    Deliberately a plain Python class, not an NSObject subclass: it never
    receives Objective-C callbacks, and subclassing would force every helper
    to obey selector arity rules for no benefit.
    """

    def __init__(self):
        self._hide_token = 0
        self._build()

    # ---------- construction ----------

    def _build(self):
        screen = NSScreen.mainScreen()
        vf = screen.visibleFrame()
        x = vf.origin.x + (vf.size.width - _PANEL_W) / 2.0
        y = vf.origin.y + _BOTTOM_MARGIN
        rect = NSMakeRect(x, y, _PANEL_W, _PANEL_H)

        panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            rect, _STYLE_BORDERLESS | _STYLE_NONACTIVATING_PANEL, 2, False
        )
        panel.setLevel_(_LEVEL_STATUS)
        panel.setCollectionBehavior_(
            _BEHAVIOR_CAN_JOIN_ALL_SPACES
            | _BEHAVIOR_STATIONARY
            | _BEHAVIOR_FULLSCREEN_AUXILIARY
        )
        panel.setOpaque_(False)
        panel.setBackgroundColor_(NSColor.clearColor())
        panel.setHasShadow_(True)
        panel.setAlphaValue_(0.0)
        # Never become the key/main window — the user keeps typing wherever
        # they were; the HUD is glanceable, not something you switch into.
        panel.setBecomesKeyOnlyIfNeeded_(True)
        panel.setHidesOnDeactivate_(False)
        panel.setIgnoresMouseEvents_(False)
        panel.setMovableByWindowBackground_(True)

        blur = NSVisualEffectView.alloc().initWithFrame_(
            NSMakeRect(0, 0, _PANEL_W, _PANEL_H)
        )
        blur.setMaterial_(_VE_MATERIAL_HUD)
        blur.setBlendingMode_(_VE_BLENDING_BEHIND_WINDOW)
        blur.setState_(_VE_STATE_ACTIVE)
        blur.setWantsLayer_(True)
        blur.layer().setCornerRadius_(_CORNER)
        blur.layer().setMasksToBounds_(True)
        blur.setAutoresizingMask_(18)  # width | height
        panel.setContentView_(blur)

        self._status = self._label(
            NSMakeRect(26, _PANEL_H - 46, _PANEL_W - 52, 22),
            NSFont.systemFontOfSize_weight_(13.0, 0.3),
            NSColor.colorWithCalibratedRed_green_blue_alpha_(0.31, 0.79, 0.68, 1.0),
        )
        blur.addSubview_(self._status)

        self._wave = WaveView.alloc().initWithFrame_(
            NSMakeRect(26, _PANEL_H - 96, _PANEL_W - 52, 40)
        )
        blur.addSubview_(self._wave)

        self._body = self._label(
            NSMakeRect(26, 18, _PANEL_W - 52, 56),
            NSFont.systemFontOfSize_weight_(16.0, 0.0),
            NSColor.whiteColor(),
        )
        self._body.setUsesSingleLineMode_(False)
        self._body.cell().setWraps_(True)
        blur.addSubview_(self._body)

        self._panel = panel

    def _label(self, frame, font, color):
        f = NSTextField.alloc().initWithFrame_(frame)
        f.setBezeled_(False)
        f.setDrawsBackground_(False)
        f.setEditable_(False)
        f.setSelectable_(False)
        f.setFont_(font)
        f.setTextColor_(color)
        f.setStringValue_("")
        return f

    # ---------- visibility ----------

    def show(self):
        self._panel.orderFrontRegardless()
        self._panel.animator().setAlphaValue_(1.0)

    def hide(self):
        self._panel.animator().setAlphaValue_(0.0)

    def hide_after(self, seconds):
        """Auto-dismiss, guarded by a token so a newer interaction cancels an
        older pending hide (otherwise a fast follow-up would be wiped out by
        the previous answer's timer)."""
        self._hide_token += 1
        token = self._hide_token

        def _later():
            time.sleep(seconds)
            if token == self._hide_token:
                AppHelper.callAfter(self.hide)

        threading.Thread(target=_later, daemon=True).start()

    # ---------- rendering ----------

    def render(self, payload):
        kind, data = payload
        if kind == "state":
            self._render_state(data.get("phase", ""))
        elif kind == "level":
            self._wave.push_(float(data.get("rms", 0.0)) / _WAVE_FULL_SCALE)
        elif kind == "transcript":
            self._status.setStringValue_("heard")
            self._body.setStringValue_(data.get("text", ""))
            self.show()
        elif kind == "tool":
            name = str(data.get("name", "")).replace("_", " ")
            self._status.setStringValue_(f"working — {name}")
        elif kind == "answer":
            self._status.setStringValue_("answer")
            self._body.setStringValue_(data.get("text", ""))
            self._wave.setActive_(False)
            self.show()
            self.hide_after(_ANSWER_DWELL_SECONDS)
        elif kind == "notice":
            self._status.setStringValue_(data.get("text", ""))
            self._body.setStringValue_("")
            self._wave.setActive_(False)
            self.hide_after(2.0)

    def _render_state(self, phase):
        if phase == "capturing":
            self._status.setStringValue_("listening — click here when you're done")
            self._body.setStringValue_("")
            self._wave.setActive_(True)
            self.show()
        elif phase == "processing":
            self._status.setStringValue_("thinking…")
            self._wave.setActive_(False)
        elif phase == "speaking":
            self._status.setStringValue_("speaking")
        elif phase in ("idle", "listening"):
            # Idle is the resting state: the HUD gets out of the way entirely
            # rather than sitting on screen waiting.
            self.hide_after(0.6)

    # ---------- interaction ----------

    def mouseDownInPanel(self):
        """Clicking the panel while it's capturing means 'I'm done talking' —
        the on-screen equivalent of pressing Enter in the terminal, which is
        needed because with a HUD the terminal usually isn't focused."""
        if audio.capture_active.is_set():
            audio.stop_requested.set()


def create_panel():
    """Build the HUD. Must be called on the main thread."""
    return HudPanel()


def install(panel) -> None:
    """Subscribe the panel to the voice event bus, marshalling every update onto
    the main thread (AppKit is not thread-safe and events arrive from the mic,
    announcer, and worker threads)."""

    def on_event(kind: str, data: dict) -> None:
        try:
            AppHelper.callAfter(panel.render, (kind, data))
        except Exception as exc:
            print(f"[hud] dropped event {kind}: {exc}", file=sys.stderr, flush=True)

    events.subscribe(on_event)


def run(on_ready=None) -> None:
    """Own the main thread with the AppKit run loop.

    The voice loop runs on a background thread instead — AppKit requires the
    main thread for any UI, and that ordering is the single structural change
    the HUD imposes on the app.
    """
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(_ACTIVATION_ACCESSORY)  # no Dock icon
    panel = create_panel()
    install(panel)
    if on_ready is not None:
        on_ready()
    AppHelper.runEventLoop(installInterrupt=True)
