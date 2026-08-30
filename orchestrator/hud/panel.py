"""The floating on-screen HUD — a translucent conversation panel pinned to the
right edge of the screen, which grows as the exchange gets longer and quietly
fades away when aanya is idle.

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

Behaviours worth knowing:
  * **Top-anchored growth.** The window's TOP edge is fixed and its height
    grows downward as turns accumulate (capped, then it scrolls). macOS
    origins are bottom-left, so holding the top still means lowering
    origin.y by exactly the height gained.
  * **Three opacity states.** Active while something is happening, a faint
    ghost once idle so you can still glance back at what was said, then gone.
  * **Mute / mini pill.** A HUD mute button flips the shared `audio.muted`
    flag (same Event pattern as `speaking`). Wake detectors and
    `record_utterance` abort when the flag is set — including when mute is
    flipped mid-listen (the common case: idle is spent inside
    `listen_for_command`, so a pre-call choke point alone is not enough).
    While muted the panel never fully hides — it settles on a tiny
    always-on-top pill; a chevron expands/collapses the full HUD even while
    muted. Unmuted idle still hides completely, as before. The pill is
    draggable (press–move–release with a small movement threshold so
    click-to-unmute and the chevron stay clean); drop position is kept for
    the process lifetime.
  * **Skip button.** A small control, centered in the header, shown ONLY
    while `audio.speaking` is set (polled, not just event-driven — a short
    tool-progress phrase like "Reading that file." sets that flag directly
    without publishing a 'state' event, and the button should track exactly
    what the flag covers). Clicking it calls `tts.stop_playback()` — the
    exact same stop mechanism barge-in already uses to cut audio short — so
    there's one stop path in the whole codebase, not two. Hidden in compact
    /pill mode, same as the mute button.
  * **Keyboard-input button.** A small keyboard-icon control at the BOTTOM
    RIGHT of the full HUD. Clicking it enters typed-command mode: the shared
    `audio.keyboard_input` Event (same pattern as `muted`/`speaking`) stands
    the mic down, a borderless text field appears in the footer and is
    focused automatically so typing starts immediately, and keystrokes are
    captured live. Enter submits via `audio.submit_typed_command()` into the
    voice loop's exact same command path as a spoken transcript (STT skipped
    only because the text is already available); Esc (or clicking the icon
    again) cancels without sending. Hidden in compact/pill mode.
  * **Reload continuity.** When ``aanya-reload`` respawns this process after
    a code/config change, HUD turns (and the voice session / conversation id)
    are restored from ``~/.aanya/reload_session.json``. A normal manual launch
    still starts with an empty conversation.
"""

import os
import signal
import sys
import threading
import time
import warnings

import objc
from AppKit import (
    NSApplication,
    NSBezierPath,
    NSColor,
    NSEvent,
    NSFont,
    NSFontAttributeName,
    NSFontManager,
    NSForegroundColorAttributeName,
    NSImage,
    NSImageView,
    NSMakeRect,
    NSMutableParagraphStyle,
    NSPanel,
    NSParagraphStyleAttributeName,
    NSScreen,
    NSScrollView,
    NSTextField,
    NSTextView,
    NSTimer,
    NSTrackingArea,
    NSView,
    NSVisualEffectView,
)


def _cgcolor(nscolor):
    """NSColor -> CGColorRef for a layer's border/background color. PyObjC has
    no full bridge for CGColorRef, so ``.CGColor()`` emits an ObjCPointerWarning
    on every call — harmless (the pointer is handed straight to a layer setter
    and never inspected on the Python side), but it printed three warning lines
    on every aanya-voice startup. Silence just this conversion; nothing else is
    affected."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", objc.ObjCPointerWarning)
        return nscolor.CGColor()

from Foundation import NSData, NSMakeSize, NSMutableAttributedString
from PyObjCTools import AppHelper

from .. import markdown_lite
from ..voice import audio, events, tts

# Set by run(); cleared on shutdown so the CDP screencast stops cleanly.
_active_panel = None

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

# NSFocusRingTypeNone — hide the system focus ring so the keyboard field
# stays a plain caret on glass, not a boxed outline.
_FOCUS_RING_NONE = 1

# How often the main thread re-enters Python so a pending SIGINT handler can
# run. Small enough that Ctrl+C feels instant, coarse enough to be free.
_INTERRUPT_POLL_SECONDS = 0.2

# How often the skip button's visibility is re-synced against audio.speaking.
# Most transitions are also pushed immediately (from _render_state, on every
# 'state' event) — this poll is the fallback that covers speaking windows with
# no matching event, e.g. a short tool-progress phrase spoken directly via
# tts.speak() rather than through _speak_locked.
_SKIP_POLL_SECONDS = 0.15

# --- geometry: a narrow column against the right edge ---
_PANEL_W = 400.0
_RIGHT_MARGIN = 22.0
_TOP_MARGIN = 16.0
_PAD = 18.0
_CORNER = 16.0

_HEADER_H = 28.0               # mute + chevron controls along the top
_FOOTER_H = 70.0               # waveform + status strip, fixed at the bottom
_MIN_LOG_H = 26.0
_MAX_LOG_H = 460.0             # beyond this the transcript scrolls instead

# Live browser projection — a true picture-in-picture, horizontally centered
# above the footer, shown only while the CDP screencast is active. The outer
# frame IS the picture (label overlays the bottom of the JPEG); the
# transcript scroll view is raised by the panel's current projection height
# so text never sits under the thumbnail. (An earlier pass set width/height
# on paper but still stretched frames via the wrong NSImageScaling value and
# left the scroll view height-sizable, so AppKit could fight the manual
# layout.)
#
# Width is fixed; HEIGHT tracks the real captured frame's aspect ratio
# (`HudPanel._proj_h`, updated from `BrowserProjectionView.natural_height`)
# instead of assuming 16:9 — the automation window's actual shape rarely
# matches that exactly, and forcing it produced visible black letterbox bars
# around the real content. `_PROJ_H` below is only the fallback used before
# the first real frame arrives.
_PROJ_W = 300.0
_PROJ_H = _PROJ_W * 9.0 / 16.0            # ~168.75 — fallback before frame 1
_PROJ_H_MIN = 90.0                        # sane bounds so a stray aspect
_PROJ_H_MAX = 420.0                       # ratio can't wreck the layout
_PROJ_LABEL_H = 22.0                      # overlay bar inside the frame
_PROJ_GAP = 8.0                           # below -> footer
_PROJ_GAP_TOP = 10.0                      # above -> transcript
_PROJ_X = (_PANEL_W - _PROJ_W) / 2.0      # horizontally centered in the panel
# NSImageScaleProportionallyUpOrDown — NOT AxesIndependently (1), which
# stretches and was the source of the visually "squashed" thumbnail. Safe to
# keep as a fit (not fill/crop) scaler now that the box itself is sized to
# match the frame's real aspect ratio, so there is nothing left over to letterbox.
_IMAGE_SCALE_PROPORTIONAL = 3

# Mini pill shown while muted (never fully hides) or when the user collapses
# the full HUD via the chevron. Always-on-top; click-on-mic unmutes / expands.
# The frosted body stays ~30px tall; the window is larger with a transparent
# grab margin so there is room to drag without hitting the mic or chevron.
_PILL_CONTENT_W = 56.0
_PILL_CONTENT_H = 30.0
_PILL_GRAB = 10.0
_PILL_W = _PILL_CONTENT_W + 2 * _PILL_GRAB
_PILL_H = _PILL_CONTENT_H + 2 * _PILL_GRAB
_PILL_ICON = 22.0
_PILL_ALPHA = 0.88
_CTRL_SIZE = 22.0
# Mouse travel (px) before a press counts as a drag rather than a click —
# small jitter while clicking the mic must not unmute or toggle expand.
_DRAG_THRESHOLD_PX = 4.0


def _movement_is_drag(dx: float, dy: float,
                      threshold: float = _DRAG_THRESHOLD_PX) -> bool:
    """True once the cursor has moved far enough to count as dragging."""
    return (dx * dx + dy * dy) >= (threshold * threshold)

# --- opacity states ---
# Deliberately never fully opaque: this sits on top of whatever you're actually
# working in, so it should read as an overlay rather than block the window.
_ALPHA_ACTIVE = 0.90
_ALPHA_GHOST = 0.20
# Hovering means you're reading it, so bring it fully forward — and hold it
# there: a panel that fades out from under the cursor is infuriating.
_ALPHA_HOVER = 1.0

_ANSWER_DWELL_S = 9.0          # answer stays fully readable this long
_GHOST_HOLD_S = 15.0           # then lingers faintly, still glanceable
_IDLE_GHOST_AFTER_S = 1.2      # going idle dims almost immediately
_WORKING_DIM_AFTER_S = 4.0     # while thinking: dim out of the way, never hide

_TURN_LIMIT = 14               # bound height/memory on a long session

# Warm amber, drawn from aanya's existing terminal vocabulary (ui.py already
# uses yellow/bold_yellow for in-progress states) rather than invented for the
# HUD. On the cool, dark frosted material this reads as lamplight — warm and
# calm — instead of the cold mint/violet glow that makes an overlay look
# machine-generated. One constant: change it here and the status text, the
# waveform, and the highlight all move together.
_ACCENT = (0.93, 0.71, 0.38)          # warm amber
_TEXT_AANYA = (1.00, 0.97, 0.93)      # barely-warm white, softer than pure #fff
_TEXT_YOU = (1.00, 0.93, 0.85)        # same warmth, carried at low alpha

# Mouse-tracking option bits (spelled out; see the AppKit constants note above).
_TRACK_ENTER_EXIT = 0x01
_TRACK_ACTIVE_ALWAYS = 0x80
_TRACK_IN_VISIBLE_RECT = 0x200

# Slices of history shown at once. At ~33 blocks/second this is about 2.5s
# of trailing waveform, which is roughly what Voice Memos shows.
_WAVE_BARS = 84
_WAVE_GAP = 1.6          # px between bars
_WAVE_FLOOR_PX = 2.0     # visible baseline during silence
# Auto-gain: the running peak decays so quiet speech still fills the display,
# and the floor stops silence from being amplified into noise.
_AUTO_GAIN_DECAY = 0.96
_AUTO_GAIN_FLOOR = 250.0


class WaveView(NSView):
    """Scrolling amplitude waveform — the Voice Memos / dictation look.

    Each bar is one 30ms slice of how loud you were at that instant. New slices
    enter at the RIGHT and the history scrolls LEFT, with every bar mirrored
    about the centre line so the trace grows in both directions. That's what
    makes it read as a recording of speech over time, rather than as a meter.

    Deliberately NOT smoothed across time: each bar is a snapshot, and averaging
    neighbours would smear exactly the peaks and pauses that make a waveform
    legible. (RMS over the 30ms window is already the smoothing.)

    Auto-gain against a slowly-decaying peak means it self-calibrates to
    whatever mic and speaking volume are in use, instead of depending on a
    hand-tuned full-scale constant that would be wrong on a different machine.
    """

    def initWithFrame_(self, frame):
        self = objc.super(WaveView, self).initWithFrame_(frame)
        if self is None:
            return None
        self._levels = [0.0] * _WAVE_BARS
        self._peak = _AUTO_GAIN_FLOOR
        self._active = False
        return self

    def pushLevel_(self, value):
        """Append one slice at the right; the oldest falls off the left."""
        value = max(0.0, float(value))
        self._peak = max(value, self._peak * _AUTO_GAIN_DECAY, _AUTO_GAIN_FLOOR)
        # Compress perceptually — loudness is not linear, and without this a
        # normal speaking voice barely lifts off the baseline.
        norm = min(1.0, (value / self._peak) ** 0.65)
        self._levels = self._levels[1:] + [norm]
        self.setNeedsDisplay_(True)

    def setActive_(self, flag):
        self._active = bool(flag)
        if not flag:
            self._levels = [0.0] * _WAVE_BARS
            self._peak = _AUTO_GAIN_FLOOR
        self.setNeedsDisplay_(True)

    def drawRect_(self, rect):
        bounds = self.bounds()
        width, height = bounds.size.width, bounds.size.height
        if width <= 0 or height <= 0:
            return
        mid = height / 2.0
        n = len(self._levels)
        pitch = width / float(n)
        bar_w = max(1.5, pitch - _WAVE_GAP)
        radius = bar_w / 2.0

        for i, level in enumerate(self._levels):
            # Older slices (left) sit slightly back, so the trace reads as
            # travelling rather than as a static row of bars.
            age = i / float(max(1, n - 1))
            alpha = (0.30 + 0.70 * age) if self._active else 0.14
            if self._active:
                NSColor.colorWithCalibratedRed_green_blue_alpha_(*_ACCENT, alpha).set()
            else:
                NSColor.colorWithCalibratedRed_green_blue_alpha_(*_TEXT_YOU, alpha).set()

            # Mirrored about the centre; a floor keeps a visible baseline in
            # silence instead of the row vanishing.
            h = max(_WAVE_FLOOR_PX, level * (height - 2.0))
            NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                NSMakeRect(i * pitch, mid - h / 2.0, bar_w, h), radius, radius
            ).fill()


class RootView(NSView):
    """Clear window content root.

    In compact (pill) mode the frosted body sits inset inside this view,
    leaving a transparent grab margin the user can drag without hitting the
    mic or chevron.
    """

    def initWithFrame_owner_(self, frame, owner):
        self = objc.super(RootView, self).initWithFrame_(frame)
        if self is None:
            return None
        self._owner = owner
        return self

    def mouseDown_(self, event):
        if self._owner is not None and self._owner._compact:
            self._owner.begin_pill_gesture(event, "none")

    def mouseDragged_(self, event):
        if self._owner is not None:
            self._owner.continue_pill_gesture(event)

    def mouseUp_(self, event):
        if self._owner is not None:
            self._owner.end_pill_gesture(event)


class PanelView(NSVisualEffectView):
    """The frosted background, which also owns mouse tracking.

    Hover has to be detected here rather than on an overlay view, because an
    overlay covering the panel would swallow the scroll events the conversation
    log needs.
    """

    def initWithFrame_(self, frame):
        self = objc.super(PanelView, self).initWithFrame_(frame)
        if self is None:
            return None
        self._owner = None
        return self

    def setOwner_(self, owner):
        self._owner = owner

    def updateTrackingAreas(self):
        objc.super(PanelView, self).updateTrackingAreas()
        for area in list(self.trackingAreas()):
            self.removeTrackingArea_(area)
        self.addTrackingArea_(
            NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(
                self.bounds(),
                _TRACK_ENTER_EXIT | _TRACK_ACTIVE_ALWAYS | _TRACK_IN_VISIBLE_RECT,
                self,
                None,
            )
        )

    def mouseEntered_(self, event):
        if self._owner is not None:
            self._owner.hover_changed(True)

    def mouseExited_(self, event):
        if self._owner is not None:
            self._owner.hover_changed(False)

    def mouseDown_(self, event):
        if self._owner is None:
            return
        # Compact chrome (frosted area that isn't the mic/chevron): drag only.
        # A clean click here must NOT unmute — only the mic icon does that.
        if self._owner._compact:
            self._owner.begin_pill_gesture(event, "none")
            return
        # Keyboard mode turns off movableByWindowBackground so the text field
        # / field editor can receive clicks. Chrome still has to be draggable
        # — hand the event to the window when AppKit isn't doing it for us.
        # Subviews (field, buttons, scroll) get hit-tested first, so this only
        # runs for empty frosted chrome.
        try:
            window = self.window()
            if window is not None and not window.isMovableByWindowBackground():
                window.performWindowDragWithEvent_(event)
        except Exception:  # noqa: BLE001 — drag is best-effort
            pass
        self._owner.click()

    def mouseDragged_(self, event):
        if self._owner is not None:
            self._owner.continue_pill_gesture(event)

    def mouseUp_(self, event):
        if self._owner is not None:
            self._owner.end_pill_gesture(event)


class KeyableHudPanel(NSPanel):
    """Borderless panel that can become key for the keyboard-input field.

    Stock borderless ``NSPanel`` returns NO from ``canBecomeKeyWindow``, so
    ``makeKeyAndOrderFront_`` / ``makeFirstResponder_`` silently no-op — the
    keyboard icon would show the field but keystrokes would never land in it.
    Nonactivating style still keeps ordinary HUD clicks from activating the
    app; we only call ``makeKey…`` when entering keyboard-input mode.
    """

    def canBecomeKeyWindow(self):
        return True


# NSEventTypeKeyDown / modifier flag bits — spelled out like the other AppKit
# constants above so we don't depend on which names a given PyObjC exports.
_EVENT_KEY_DOWN = 10
_MOD_COMMAND = 1 << 20
_MOD_SHIFT = 1 << 17
_MOD_DEVICE_INDEPENDENT = 0xFFFF0000


class KeyboardInputField(NSTextField):
    """Typed-command field that accepts Cmd+V/C/X/A without an Edit menu.

    The HUD runs under ``NSApplicationActivationPolicyAccessory`` and never
    installs a main menu, so Cocoa has nowhere to bind the standard Edit key
    equivalents. Plain typing still reaches the field editor via ``keyDown:``,
    but Cmd+V (and copy/cut/select-all) are silent no-ops — exactly the
    reported paste bug. Map those equivalents to the first-responder actions
    here so paste lands in the field and survives Enter → submit.

    Mouse handling is also custom: the panel is
    ``movableByWindowBackground`` and this field is bezel-/background-less, so
    AppKit otherwise treats clicks (and the field editor's clicks) as window
    drags — no refocus after blur, no click-to-place-caret. Initial focus only
    worked because ``_focus_keyboard_field`` activated the app programmatically;
    a later click never repeated that step under accessory policy.
    """

    def acceptsFirstMouse_(self, event):
        # First click on an inactive accessory panel should hit the field,
        # not merely order the window front without engaging the editor.
        return True

    def mouseDownCanMoveWindow(self):
        # Bezel-less / no-fill fields look like chrome to movable-by-background.
        return False

    def mouseDown_(self, event):
        # Same activate+key path as _focus_keyboard_field: after the field
        # resigns (click elsewhere / another app), a plain click will not make
        # an accessory panel key again, so makeFirstResponder_ would no-op and
        # the caret would never move. Do not selectText_ here — that would
        # select-all and defeat click-to-position; super places the caret.
        try:
            window = self.window()
            if window is not None:
                NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
                window.makeKeyAndOrderFront_(None)
                window.makeFirstResponder_(self)
        except Exception as exc:  # noqa: BLE001 — HUD must never break voice
            print(f"[hud] keyboard field mouseDown failed: {exc}", file=sys.stderr, flush=True)
        return objc.super(KeyboardInputField, self).mouseDown_(event)

    def performKeyEquivalent_(self, event):
        try:
            if int(event.type()) == _EVENT_KEY_DOWN:
                flags = int(event.modifierFlags()) & _MOD_DEVICE_INDEPENDENT
                chars = str(event.charactersIgnoringModifiers() or "").lower()
                app = NSApplication.sharedApplication()
                action = None
                if flags == _MOD_COMMAND:
                    action = {
                        "v": "paste:",
                        "c": "copy:",
                        "x": "cut:",
                        "a": "selectAll:",
                        "z": "undo:",
                    }.get(chars)
                elif flags == (_MOD_COMMAND | _MOD_SHIFT) and chars == "z":
                    action = "redo:"
                if action and app.sendAction_to_from_(action, None, self):
                    return True
        except Exception as exc:  # noqa: BLE001 — HUD must never break voice
            print(
                f"[hud] keyboard field keyEquivalent failed: {exc}",
                file=sys.stderr,
                flush=True,
            )
        return objc.super(KeyboardInputField, self).performKeyEquivalent_(event)


class KeyboardFieldDelegate(objc.lookUpClass("NSObject")):
    """NSTextField delegate: Enter submits, Esc cancels keyboard-input mode.

    HudPanel itself is a plain Python class (no ObjC callbacks), so this thin
    NSObject owns the field-editor command selectors and forwards to the panel.
    """

    def initWithOwner_(self, owner):
        self = objc.super(KeyboardFieldDelegate, self).init()
        if self is None:
            return None
        self._owner = owner
        return self

    def control_textView_doCommandBySelector_(self, control, textView, commandSelector):
        # PyObjC may hand the selector as a str or bytes depending on version.
        name = commandSelector
        if isinstance(name, bytes):
            name = name.decode("ascii", errors="replace")
        name = str(name)
        try:
            if name in ("insertNewline:", "insertNewlineIgnoringFieldEditor:"):
                if self._owner is not None:
                    self._owner.submit_keyboard_input()
                return True
            if name in ("cancelOperation:", "cancel:"):
                if self._owner is not None:
                    self._owner.cancel_keyboard_input()
                return True
        except Exception as exc:  # noqa: BLE001 — HUD must never break voice
            print(f"[hud] keyboard field command failed: {exc}", file=sys.stderr, flush=True)
            return True
        return False


class ControlButton(NSView):
    """Tiny hit-target drawn with a callback — mute / chevron / pill icon.

    Plain NSView rather than NSButton so we stay consistent with the rest of
    this file (no NSObject target/action ceremony) and can draw the icons
    ourselves without bundling image assets. Pill/chevron presses in compact
    mode are click-or-drag (see HudPanel.begin_pill_gesture) so dragging the
    pill never unmutes or toggles expand.
    """

    def initWithFrame_kind_owner_(self, frame, kind, owner):
        self = objc.super(ControlButton, self).initWithFrame_(frame)
        if self is None:
            return None
        self._kind = kind
        self._owner = owner
        self.setWantsLayer_(True)
        return self

    def mouseDown_(self, event):
        # Stop the click bubbling into PanelView (which means "I'm done talking"
        # while capturing) — control clicks are their own actions.
        if self._owner is None:
            return
        try:
            if self._kind == "pill":
                self._owner.begin_pill_gesture(event, "unmute")
                return
            if self._kind == "chevron" and self._owner._compact:
                self._owner.begin_pill_gesture(event, "chevron")
                return
            if self._kind == "mute":
                self._owner.toggle_muted()
            elif self._kind == "chevron":
                self._owner.toggle_compact()
            elif self._kind == "skip":
                self._owner.skip_speech()
            elif self._kind == "keyboard":
                self._owner.toggle_keyboard_input()
        except Exception as exc:  # noqa: BLE001 — HUD must never break voice
            print(f"[hud] control '{self._kind}' failed: {exc}", file=sys.stderr, flush=True)

    def mouseDragged_(self, event):
        if self._owner is not None:
            self._owner.continue_pill_gesture(event)

    def mouseUp_(self, event):
        if self._owner is not None:
            self._owner.end_pill_gesture(event)

    def drawRect_(self, rect):
        bounds = self.bounds()
        accent = NSColor.colorWithCalibratedRed_green_blue_alpha_(*_ACCENT, 0.95)
        muted_on = False
        try:
            muted_on = audio.muted.is_set()
        except Exception:
            muted_on = False
        kb_on = bool(getattr(self._owner, "_keyboard_mode", False)) if self._owner else False
        if self._kind == "mute":
            _draw_mic_icon(bounds, accent, slashed=muted_on)
        elif self._kind == "chevron":
            # Compact → point up (expand); full → point down (collapse).
            expand = bool(getattr(self._owner, "_compact", False)) if self._owner else False
            _draw_chevron(bounds, accent, point_up=expand)
        elif self._kind == "pill":
            _draw_mic_icon(bounds, accent, slashed=True)
        elif self._kind == "skip":
            _draw_skip_icon(bounds, accent)
        elif self._kind == "keyboard":
            _draw_keyboard_icon(bounds, accent, active=kb_on)


class BrowserProjectionView(NSView):
    """Compact live thumbnail of the automation browser (CDP screencast).

    Frosted border, true 16:9 frame, JPEG letterboxed (never stretched), LIVE
    + URL overlay along the bottom inside the rounded rect. Hidden until the
    projector delivers a frame; the HUD owns show/hide and reserved layout.
    """

    def initWithFrame_(self, frame):
        self = objc.super(BrowserProjectionView, self).initWithFrame_(frame)
        if self is None:
            return None
        self.setWantsLayer_(True)
        self.layer().setCornerRadius_(10.0)
        self.layer().setMasksToBounds_(True)
        self.layer().setBorderWidth_(1.0)
        self.layer().setBorderColor_(
            _cgcolor(NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.14))
        )
        self.layer().setBackgroundColor_(
            _cgcolor(NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.40))
        )

        # Image fills the whole 16:9 frame; label overlays the bottom edge.
        self._image = NSImageView.alloc().initWithFrame_(
            NSMakeRect(0, 0, frame.size.width, frame.size.height)
        )
        self._image.setImageScaling_(_IMAGE_SCALE_PROPORTIONAL)
        self._image.setImageAlignment_(5)  # center
        self._image.setAnimates_(False)
        self.addSubview_(self._image)

        self._label_bg = NSView.alloc().initWithFrame_(
            NSMakeRect(0, 0, frame.size.width, _PROJ_LABEL_H)
        )
        self._label_bg.setWantsLayer_(True)
        self._label_bg.layer().setBackgroundColor_(
            _cgcolor(NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.55))
        )
        self.addSubview_(self._label_bg)

        self._label = NSTextField.alloc().initWithFrame_(
            NSMakeRect(10, 0, max(40.0, frame.size.width - 20), _PROJ_LABEL_H)
        )
        self._label.setBezeled_(False)
        self._label.setBordered_(False)
        self._label.setDrawsBackground_(False)
        self._label.setEditable_(False)
        self._label.setSelectable_(False)
        self._label.setFont_(NSFont.systemFontOfSize_weight_(11.0, 0.5))
        self._label.setTextColor_(
            NSColor.colorWithCalibratedRed_green_blue_alpha_(*_ACCENT, 0.95)
        )
        self._label.setStringValue_("● LIVE")
        self.addSubview_(self._label)
        self._pulse_on = True
        self._url = ""
        # Height the box SHOULD be for the most recently seen frame's real
        # aspect ratio, at the fixed `_PROJ_W` — read (and acted on) by the
        # owning HudPanel after each setJpeg_url_ call. None until frame 1.
        self.natural_height = None
        self._layout_subviews()
        return self

    def resizeSubviewsWithOldSize_(self, _old):
        self._layout_subviews()

    def _layout_subviews(self):
        """Keep image + overlay fitted when the outer frame is set explicitly."""
        b = self.bounds()
        w = float(b.size.width)
        h = float(b.size.height)
        label_h = min(_PROJ_LABEL_H, h)
        self._image.setFrame_(NSMakeRect(0, 0, w, h))
        self._label_bg.setFrame_(NSMakeRect(0, 0, w, label_h))
        # Vertically center the text in the overlay bar.
        self._label.setFrame_(NSMakeRect(10, 0, max(40.0, w - 20), label_h))

    def setJpeg_url_(self, jpeg_bytes, url):
        """Update the preview from JPEG bytes. None clears the image."""
        if not jpeg_bytes:
            self._image.setImage_(None)
            return
        data = NSData.dataWithBytes_length_(jpeg_bytes, len(jpeg_bytes))
        image = NSImage.alloc().initWithData_(data)
        if image is not None:
            self._image.setImage_(image)
            self.natural_height = self._compute_natural_height(image)
        if url:
            self._url = url
            self._refresh_label()

    def _compute_natural_height(self, image):
        """Box height (at the fixed `_PROJ_W`) matching this frame's real
        pixel aspect ratio, clamped to sane bounds. Read pixel dimensions
        from the bitmap representation, not `image.size()` — a JPEG can
        carry a non-72 DPI tag that would otherwise skew the ratio."""
        try:
            reps = image.representations()
            if reps:
                w, h = float(reps[0].pixelsWide()), float(reps[0].pixelsHigh())
            else:
                sz = image.size()
                w, h = float(sz.width), float(sz.height)
            if w <= 0 or h <= 0:
                return None
            return max(_PROJ_H_MIN, min(_PROJ_H_MAX, _PROJ_W * h / w))
        except Exception:
            return None

    def setUrl_(self, url):
        self._url = url or ""
        self._refresh_label()

    def pulse_(self, _timer):
        """Subtle LIVE dot blink — only while the view is visible."""
        if self.isHidden():
            return
        self._pulse_on = not self._pulse_on
        self._refresh_label()

    def _refresh_label(self):
        from ..browser.projector import short_url
        dot = "●" if self._pulse_on else "○"
        label = f"{dot} LIVE"
        short = short_url(self._url)
        if short:
            label = f"{label}  ·  {short}"
        self._label.setStringValue_(label)


class HudPanel:
    """Owns the window and its subviews. All methods assume the main thread.

    Deliberately a plain Python class, not an NSObject subclass: it never
    receives Objective-C callbacks, and subclassing would force every helper to
    obey selector arity rules for no benefit.
    """

    def __init__(self):
        # Conversation history lives for the lifetime of the process: it
        # survives the panel fading out and coming back. On a cold launch it
        # starts empty; across an aanya-reload restart the prior turns are
        # restored via reload_session (see restore_from_snapshot).
        self._turns: list[tuple[str, str]] = []
        self._fade_token = 0
        self._pending_kind = None
        self._hovering = False
        self._baseline = 0.0
        # True between 'processing' and the answer — the foreground turn is
        # mid-flight even if no background task is registered yet.
        self._thinking = False
        # Compact (mini pill) vs full HUD. Mute forces the pill when idle so
        # the panel never fully hides; the chevron toggles this manually too.
        self._compact = False
        # Last place the user dropped the pill (screen bottom-left). None →
        # default top-right. Restored across auto-reloads when present.
        self._pill_origin = None
        self._pill_gesture = None
        # Tracks whether the skip button is currently shown, so repeated
        # poll ticks that agree with the current state are a no-op (no
        # pointless setHidden_/redraw every 150ms).
        self._skip_visible = False
        # After a successful skip click, keep the button hidden until
        # `speaking` actually clears. Without this, the poll would flash it
        # back on for ~one tick: stop_playback() returns immediately but
        # speak()'s finally (which clears the flag) hasn't run yet.
        self._skip_suppressed = False
        # Keyboard-input mode (typed commands). Tracks local UI state so the
        # icon can highlight and the text field show/hide without waiting on
        # a state event; the shared audio.keyboard_input Event is the source
        # of truth the voice loop reads.
        self._keyboard_mode = False
        self._kb_saved_style = None
        self._build()
        # Keep the timer referenced on self. scheduledTimer… adds it to the
        # run loop (which also retains it), but a discarded result is an easy
        # footgun if the run-loop ownership ever changes — same discipline as
        # holding any repeating timer we own.
        self._skip_timer = NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
            _SKIP_POLL_SECONDS, True, lambda _t: self._sync_skip_button()
        )

    # ---------- construction ----------

    def _build(self):
        vf = NSScreen.mainScreen().visibleFrame()
        # Top-right. x and the TOP edge stay fixed for the window's whole
        # life; only the height changes, so the panel grows downward from a
        # stable corner. visibleFrame already excludes the menu bar.
        self._x = vf.origin.x + vf.size.width - _PANEL_W - _RIGHT_MARGIN
        self._top = vf.origin.y + vf.size.height - _TOP_MARGIN

        height = _PAD + _HEADER_H + _MIN_LOG_H + _FOOTER_H
        panel = KeyableHudPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(self._x, self._top - height, _PANEL_W, height),
            _STYLE_BORDERLESS | _STYLE_NONACTIVATING_PANEL, 2, False,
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
        # Never become key — you keep typing wherever you were; the HUD is
        # glanceable, not something you switch into.
        panel.setBecomesKeyOnlyIfNeeded_(True)
        panel.setHidesOnDeactivate_(False)
        panel.setIgnoresMouseEvents_(False)
        panel.setMovableByWindowBackground_(True)

        # Clear root so compact mode can leave a transparent grab margin
        # around the inset frosted pill body.
        root = RootView.alloc().initWithFrame_owner_(
            NSMakeRect(0, 0, _PANEL_W, height), self
        )
        root.setWantsLayer_(True)
        panel.setContentView_(root)

        blur = PanelView.alloc().initWithFrame_(NSMakeRect(0, 0, _PANEL_W, height))
        blur.setOwner_(self)
        blur.setMaterial_(_VE_MATERIAL_HUD)
        blur.setBlendingMode_(_VE_BLENDING_BEHIND_WINDOW)
        blur.setState_(_VE_STATE_ACTIVE)
        blur.setWantsLayer_(True)
        blur.layer().setCornerRadius_(_CORNER)
        blur.layer().setMasksToBounds_(True)
        blur.setAutoresizingMask_(18)  # width | height
        root.addSubview_(blur)

        # --- footer (fixed to the bottom): waveform + status ---
        self._wave = WaveView.alloc().initWithFrame_(
            NSMakeRect(_PAD, 28, _PANEL_W - 2 * _PAD, 34)
        )
        self._wave.setAutoresizingMask_(2)  # pin to bottom
        blur.addSubview_(self._wave)

        self._status = NSTextView.alloc().initWithFrame_(
            NSMakeRect(_PAD - 4, 8, _PANEL_W - 2 * _PAD + 8, 18)
        )
        self._prep_textview(self._status)
        self._status.setAutoresizingMask_(2)
        blur.addSubview_(self._status)

        # --- conversation log: scrolls once it hits the height cap ---
        self._scroll = NSScrollView.alloc().initWithFrame_(
            NSMakeRect(_PAD - 4, _FOOTER_H, _PANEL_W - 2 * _PAD + 8, _MIN_LOG_H)
        )
        self._scroll.setDrawsBackground_(False)
        self._scroll.setBorderType_(0)
        self._scroll.setHasVerticalScroller_(True)
        self._scroll.setScrollerStyle_(1)          # overlay: no width stolen
        self._scroll.setAutohidesScrollers_(True)
        # Manual layout in `_resize_to_fit` only — height-sizable (18) let
        # AppKit expand the scroll into the projection band during animated
        # window resizes, which put transcript text under the thumbnail.
        self._scroll.setAutoresizingMask_(0)

        self._log = NSTextView.alloc().initWithFrame_(
            NSMakeRect(0, 0, _PANEL_W - 2 * _PAD + 8, _MIN_LOG_H)
        )
        self._prep_textview(self._log)
        self._log.setVerticallyResizable_(True)
        self._log.setHorizontallyResizable_(False)
        self._log.textContainer().setWidthTracksTextView_(True)
        self._log.textContainer().setContainerSize_(
            NSMakeSize(_PANEL_W - 2 * _PAD + 8, 1e7)
        )
        self._scroll.setDocumentView_(self._log)
        blur.addSubview_(self._scroll)

        # --- live browser projection (above footer; hidden until active) ---
        self._proj_visible = False
        self._projector = None
        # Current box height — starts at the 16:9 fallback, replaced by the
        # real captured frame's aspect ratio the moment frame 1 arrives (see
        # `_apply_projection`), so the box never has to letterbox its content.
        self._proj_h = _PROJ_H
        self._proj_view = BrowserProjectionView.alloc().initWithFrame_(
            NSMakeRect(
                _PROJ_X,
                _FOOTER_H + _PROJ_GAP,
                _PROJ_W,
                self._proj_h,
            )
        )
        self._proj_view.setHidden_(True)
        # Manual layout only (same reason as the scroll view).
        self._proj_view.setAutoresizingMask_(0)
        blur.addSubview_(self._proj_view)
        self._proj_pulse = None  # NSTimer started when projection shows

        # --- header controls (mute + chevron), pinned to the top ---
        # y is set in _place_controls after we know the current height.
        self._mute_btn = ControlButton.alloc().initWithFrame_kind_owner_(
            NSMakeRect(_PAD, height - _PAD - _CTRL_SIZE, _CTRL_SIZE, _CTRL_SIZE),
            "mute",
            self,
        )
        blur.addSubview_(self._mute_btn)

        self._chevron_btn = ControlButton.alloc().initWithFrame_kind_owner_(
            NSMakeRect(
                _PANEL_W - _PAD - _CTRL_SIZE,
                height - _PAD - _CTRL_SIZE,
                _CTRL_SIZE,
                _CTRL_SIZE,
            ),
            "chevron",
            self,
        )
        blur.addSubview_(self._chevron_btn)

        # Skip button — centered in the header, shown only while aanya is
        # actually speaking (see _sync_skip_button). Hidden by default.
        self._skip_btn = ControlButton.alloc().initWithFrame_kind_owner_(
            NSMakeRect(
                (_PANEL_W - _CTRL_SIZE) / 2.0,
                height - _PAD - _CTRL_SIZE,
                _CTRL_SIZE,
                _CTRL_SIZE,
            ),
            "skip",
            self,
        )
        self._skip_btn.setHidden_(True)
        blur.addSubview_(self._skip_btn)

        # Keyboard-input button — bottom-right of the full HUD. Always visible
        # in full mode (unlike skip, which only appears while speaking).
        self._kb_btn = ControlButton.alloc().initWithFrame_kind_owner_(
            NSMakeRect(
                _PANEL_W - _PAD - _CTRL_SIZE,
                _PAD,
                _CTRL_SIZE,
                _CTRL_SIZE,
            ),
            "keyboard",
            self,
        )
        blur.addSubview_(self._kb_btn)

        # Text field for typed commands — hidden until keyboard mode. Sits in
        # the footer to the left of the keyboard button; live typing shows here.
        # Borderless / no bezel / no focus ring / no fill so it reads as plain
        # text on the frosted HUD rather than a boxed form control.
        # KeyboardInputField (not stock NSTextField): accessory apps have no
        # Edit menu, so Cmd+V must be wired explicitly — see that class.
        self._kb_field = KeyboardInputField.alloc().initWithFrame_(
            NSMakeRect(_PAD, _PAD, _PANEL_W - 2 * _PAD - _CTRL_SIZE - 8, _CTRL_SIZE)
        )
        self._kb_field.setBezeled_(False)
        self._kb_field.setBordered_(False)
        self._kb_field.setDrawsBackground_(False)
        self._kb_field.setFocusRingType_(_FOCUS_RING_NONE)
        self._kb_field.setEditable_(True)
        self._kb_field.setSelectable_(True)
        self._kb_field.setFont_(NSFont.systemFontOfSize_weight_(13.0, 0.0))
        self._kb_field.setTextColor_(
            NSColor.colorWithCalibratedRed_green_blue_alpha_(*_TEXT_YOU, 0.95)
        )
        self._kb_field.setPlaceholderString_("Type a command…")
        self._kb_field.setHidden_(True)
        self._kb_field.setAutoresizingMask_(2)  # pin to bottom
        self._kb_delegate = KeyboardFieldDelegate.alloc().initWithOwner_(self)
        self._kb_field.setDelegate_(self._kb_delegate)
        blur.addSubview_(self._kb_field)

        # Pill-body hit target (muted-mic icon). Hidden until compact mode.
        self._pill_btn = ControlButton.alloc().initWithFrame_kind_owner_(
            NSMakeRect(6, 4, 22, 22),
            "pill",
            self,
        )
        self._pill_btn.setHidden_(True)
        blur.addSubview_(self._pill_btn)

        self._panel = panel
        self._root = root
        self._blur = blur

    def _prep_textview(self, tv):
        tv.setDrawsBackground_(False)
        tv.setEditable_(False)
        tv.setSelectable_(False)
        tv.setTextContainerInset_(NSMakeSize(0, 0))
        tv.textContainer().setLineFragmentPadding_(4.0)

    # ---------- conversation ----------

    def add_turn(self, role: str, text: str):
        """Append a line to the conversation and regrow the panel."""
        text = (text or "").strip()
        if not text:
            return
        self._turns.append((role, text))
        del self._turns[:-_TURN_LIMIT]
        self._render_log()
        # Snapshot for aanya-reload continuity — best-effort, never breaks UI.
        try:
            from .. import reload_session

            reload_session.note_turn(role, text)
        except Exception:  # noqa: BLE001
            pass

    def restore_from_snapshot(self, snapshot: dict | None) -> None:
        """Replay prior HUD turns after an auto-reload. No-op on cold start."""
        if not snapshot:
            return
        raw_turns = snapshot.get("turns") or []
        restored: list[tuple[str, str]] = []
        for item in raw_turns:
            if isinstance(item, dict):
                role = str(item.get("role") or "").strip()
                text = str(item.get("text") or "").strip()
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                role, text = str(item[0]).strip(), str(item[1]).strip()
            else:
                continue
            if role and text:
                restored.append((role, text))
        if not restored:
            return
        self._turns = restored[-_TURN_LIMIT:]
        self._render_log()
        origin = snapshot.get("pill_origin")
        if isinstance(origin, (list, tuple)) and len(origin) == 2:
            try:
                self._pill_origin = (float(origin[0]), float(origin[1]))
            except (TypeError, ValueError):
                pass
        # Show the restored conversation briefly so the reload doesn't look
        # like a blank launch.
        self.wake()
        self.set_status("restored")
        self._schedule_fade("notice", 2.0, _GHOST_HOLD_S)
        try:
            from .. import reload_session

            reload_session.replace_turns(self._turns)
        except Exception:  # noqa: BLE001
            pass

    def _render_log(self):
        body = NSMutableAttributedString.alloc().init()
        para = NSMutableParagraphStyle.alloc().init()
        para.setLineSpacing_(2.0)
        para.setParagraphSpacing_(7.0)

        for i, (role, text) in enumerate(self._turns):
            if i:
                body.appendAttributedString_(_attr("\n", NSFont.systemFontOfSize_(4.0),
                                                   NSColor.clearColor(), para))
            if role == "you":
                # Your own words are shown verbatim: you didn't write markdown,
                # and interpreting stray asterisks in speech would be wrong.
                color = NSColor.colorWithCalibratedRed_green_blue_alpha_(*_TEXT_YOU, 0.52)
                body.appendAttributedString_(
                    _attr(text, NSFont.systemFontOfSize_weight_(12.5, 0.0), color, para)
                )
            else:
                self._append_markdown(body, text, para)

        self._log.textStorage().setAttributedString_(body)
        self._resize_to_fit()
        # Keep the newest line in view once the log is long enough to scroll.
        self._log.scrollRangeToVisible_((body.length(), 0))

    def _append_markdown(self, body, text: str, para):
        """Render one of aanya's replies with its formatting applied.

        Replies routinely arrive containing markdown, and before this they were
        shown raw — "**aanya-server**" with the asterisks visible. Rendering the
        structure is what makes a multi-part answer (a list of regions, a
        command, an emphasised name) actually scannable at a glance.
        """
        base = 13.5
        aanya = NSColor.colorWithCalibratedRed_green_blue_alpha_(*_TEXT_AANYA, 0.97)
        accent = NSColor.colorWithCalibratedRed_green_blue_alpha_(*_ACCENT, 0.95)

        for index, block in enumerate(markdown_lite.parse(text)):
            if index:
                body.appendAttributedString_(_attr("\n", NSFont.systemFontOfSize_(base), aanya, para))

            indent = "    " * getattr(block, "level", 0)
            if block.marker:
                body.appendAttributedString_(
                    _attr(f"{indent}{block.marker} ",
                          NSFont.systemFontOfSize_weight_(base, 0.0), accent, para)
                )
            elif indent:
                body.appendAttributedString_(
                    _attr(indent, NSFont.systemFontOfSize_(base), aanya, para))

            for run in block.runs:
                if block.kind == "heading":
                    font = NSFont.systemFontOfSize_weight_(base + 1.5, 0.5)
                    color = aanya
                elif block.kind == "code" or markdown_lite.CODE in run.styles:
                    # Monospace, tinted: a command or an identifier should be
                    # visually separable from prose you're meant to just read.
                    font = NSFont.monospacedSystemFontOfSize_weight_(base - 1.5, 0.0)
                    color = accent
                elif markdown_lite.BOLD in run.styles:
                    font = NSFont.systemFontOfSize_weight_(base, 0.62)
                    color = aanya
                elif markdown_lite.ITALIC in run.styles:
                    font = _italic(NSFont.systemFontOfSize_weight_(base, 0.0))
                    color = aanya
                else:
                    font = NSFont.systemFontOfSize_weight_(base, 0.0)
                    color = aanya
                body.appendAttributedString_(_attr(run.text, font, color, para))

    def _resize_to_fit(self, animate: bool = True):
        if self._compact:
            self._apply_compact_frame()
            return
        lm = self._log.layoutManager()
        lm.ensureLayoutForTextContainer_(self._log.textContainer())
        used = lm.usedRectForTextContainer_(self._log.textContainer())
        log_h = max(_MIN_LOG_H, min(_MAX_LOG_H, used.size.height + 6))

        # Reserve a full band above the footer so the transcript's bottom edge
        # sits cleanly above the PiP (horizontally centered inside that band).
        # `self._proj_h` — not a fixed constant — so the reserved band always
        # matches the box's real, aspect-correct current height.
        proj_h = (_PROJ_GAP + self._proj_h + _PROJ_GAP_TOP) if self._proj_visible else 0.0
        height = _PAD + _HEADER_H + log_h + proj_h + _FOOTER_H
        # Top edge stays put; the window grows DOWNWARD. Since macOS frames
        # are measured from the bottom-left, origin.y drops as height grows.
        # Projection show/hide uses animate=False so autoresizing can't leave
        # the scroll overlapping the thumbnail mid-animation.
        self._panel.setFrame_display_animate_(
            NSMakeRect(self._x, self._top - height, _PANEL_W, height),
            True,
            bool(animate),
        )
        self._scroll.setFrame_(
            NSMakeRect(
                _PAD - 4,
                _FOOTER_H + proj_h,
                _PANEL_W - 2 * _PAD + 8,
                log_h,
            )
        )
        if self._proj_visible:
            self._proj_view.setFrame_(
                NSMakeRect(
                    _PROJ_X,
                    _FOOTER_H + _PROJ_GAP,
                    _PROJ_W,
                    self._proj_h,
                )
            )
            self._proj_view.setHidden_(False)
        else:
            self._proj_view.setHidden_(True)
        self._place_controls(height)

    def _place_controls(self, height: float):
        """Pin mute/skip/chevron to the top edge; keyboard to the bottom-right."""
        y = height - _PAD - _CTRL_SIZE
        self._mute_btn.setFrame_(NSMakeRect(_PAD, y, _CTRL_SIZE, _CTRL_SIZE))
        self._chevron_btn.setFrame_(
            NSMakeRect(_PANEL_W - _PAD - _CTRL_SIZE, y, _CTRL_SIZE, _CTRL_SIZE)
        )
        self._skip_btn.setFrame_(
            NSMakeRect((_PANEL_W - _CTRL_SIZE) / 2.0, y, _CTRL_SIZE, _CTRL_SIZE)
        )
        # Keyboard button + field stay pinned to the bottom of the panel
        # (origin is bottom-left), so they don't move with height changes.
        self._kb_btn.setFrame_(
            NSMakeRect(_PANEL_W - _PAD - _CTRL_SIZE, _PAD, _CTRL_SIZE, _CTRL_SIZE)
        )
        self._kb_field.setFrame_(
            NSMakeRect(_PAD, _PAD, _PANEL_W - 2 * _PAD - _CTRL_SIZE - 8, _CTRL_SIZE)
        )

    def _default_pill_origin(self) -> tuple[float, float]:
        """Top-right default when the user hasn't dragged the pill yet."""
        vf = NSScreen.mainScreen().visibleFrame()
        x = vf.origin.x + vf.size.width - _PILL_W - _RIGHT_MARGIN
        y = self._top - _PILL_H
        return float(x), float(y)

    def _clamp_pill_origin(self, x: float, y: float) -> tuple[float, float]:
        """Keep at least part of the pill on the visible screen."""
        vf = NSScreen.mainScreen().visibleFrame()
        min_x = float(vf.origin.x)
        min_y = float(vf.origin.y)
        max_x = min_x + float(vf.size.width) - _PILL_W
        max_y = min_y + float(vf.size.height) - _PILL_H
        return max(min_x, min(x, max_x)), max(min_y, min(y, max_y))

    def _apply_compact_frame(self):
        """Shrink to the always-visible mini pill, honouring a prior drop spot."""
        if self._pill_origin is None:
            x, y = self._default_pill_origin()
        else:
            x, y = self._clamp_pill_origin(*self._pill_origin)
        self._panel.setFrame_display_animate_(
            NSMakeRect(x, y, _PILL_W, _PILL_H), True, False
        )
        # Disable AppKit's background-drag while we own click-vs-drag ourselves
        # (otherwise it races the mic/chevron gesture and feels broken).
        self._panel.setMovableByWindowBackground_(False)
        g = _PILL_GRAB
        self._blur.setAutoresizingMask_(0)
        self._blur.setFrame_(NSMakeRect(g, g, _PILL_CONTENT_W, _PILL_CONTENT_H))
        self._blur.layer().setCornerRadius_(_PILL_CONTENT_H / 2.0)
        # Icon on the left, chevron on the right — both usable while muted.
        self._pill_btn.setFrame_(
            NSMakeRect(6, (_PILL_CONTENT_H - _PILL_ICON) / 2.0,
                       _PILL_ICON, _PILL_ICON)
        )
        self._chevron_btn.setFrame_(
            NSMakeRect(
                _PILL_CONTENT_W - 6 - _CTRL_SIZE,
                (_PILL_CONTENT_H - _CTRL_SIZE) / 2.0,
                _CTRL_SIZE,
                _CTRL_SIZE,
            )
        )

    def set_status(self, text: str):
        para = NSMutableParagraphStyle.alloc().init()
        self._status.textStorage().setAttributedString_(
            _attr(
                text,
                NSFont.systemFontOfSize_weight_(11.0, 0.3),
                NSColor.colorWithCalibratedRed_green_blue_alpha_(*_ACCENT, 0.95),
                para,
            )
        )

    # ---------- visibility ----------

    def _muted(self) -> bool:
        """Read the shared flag; never raise into AppKit callbacks."""
        try:
            return audio.muted.is_set()
        except Exception:
            return False

    def _apply_alpha(self, alpha):
        """Set opacity, honouring hover. Hovering always wins — a panel that
        dims or vanishes under the cursor while you're reading it is the single
        most annoying thing an overlay can do.

        While muted, alpha 0 is redirected to the mini pill — the idle-hide
        rule is overridden so the mute affordance never disappears.
        """
        if alpha <= 0 and (self._muted() or self._compact):
            # Stay visible as the pill rather than orderOut.
            if not self._compact:
                self.set_compact(True)
            alpha = _PILL_ALPHA
        self._baseline = alpha
        target = _ALPHA_HOVER if self._hovering else alpha
        self._panel.animator().setAlphaValue_(target)
        if target > 0:
            self._panel.orderFrontRegardless()
        else:
            # Fully faded: take the window out of the screen list entirely,
            # otherwise an invisible panel keeps swallowing clicks and hover.
            self._panel.orderOut_(None)

    def hover_changed(self, hovering: bool):
        self._hovering = bool(hovering)
        target = _ALPHA_HOVER if self._hovering else self._baseline
        self._panel.animator().setAlphaValue_(target)

    def wake(self):
        """Bring the panel to working opacity and cancel any pending fade."""
        self._fade_token += 1
        self._pending_kind = None
        # Fresh activity while unmuted restores the full HUD (compact was only
        # an idle/manual collapse). While muted, honour the user's expand/
        # collapse choice so they can keep the pill or the full panel.
        if not self._muted() and self._compact:
            self.set_compact(False)
        self._panel.orderFrontRegardless()
        self._apply_alpha(_ALPHA_ACTIVE)

    def _busy(self) -> bool:
        """True while either party is mid-sentence, or the user is typing.

        Checked against the live audio state rather than inferred from event
        ordering, so the panel can't dim while aanya is still talking or while
        the user is still being recorded — which event ordering alone got
        wrong, since an answer's fade timer keeps running through the speech
        that follows it. Keyboard-input mode is the same class of "someone is
        mid-turn" — fading under the text field would be wrong.
        """
        return (
            audio.capture_active.is_set()
            or audio.speaking.is_set()
            or self._hovering
            or self._keyboard_mode
        )

    def _schedule_fade(self, kind: str, dwell: float, hold: float):
        """dwell → ghost → gone, pausing for as long as anything is happening.

        Token-guarded so a newer interaction cancels an older pending fade;
        without it a fast follow-up gets wiped out mid-sentence by the previous
        answer's timer. While muted, "gone" becomes the mini pill instead.
        """
        self._fade_token += 1
        token = self._fade_token
        self._pending_kind = kind

        def _wait(seconds) -> bool:
            """Sleep, then hold while busy. False if this fade was superseded."""
            time.sleep(seconds)
            while self._busy():
                time.sleep(0.2)
                if token != self._fade_token:
                    return False
            return token == self._fade_token

        def _seq():
            if not _wait(dwell):
                return
            AppHelper.callAfter(self._apply_alpha, _ALPHA_GHOST)
            if not _wait(hold):
                return
            # Dimming while aanya is thinking or a background task is running is
            # fine — vanishing is not. Disappearing entirely should mean "there
            # is nothing going on", so hold at the ghost until the work is
            # actually finished.
            while self._work_in_progress():
                time.sleep(0.4)
                if token != self._fade_token:
                    return
            AppHelper.callAfter(self._finish_idle_fade)

        threading.Thread(target=_seq, daemon=True).start()

    def _finish_idle_fade(self):
        """Last step of an idle fade: hide, or settle on the muted mini pill."""
        if self._keyboard_mode:
            # Still typing — never orderOut under the text field.
            self._apply_alpha(_ALPHA_ACTIVE)
            return
        if self._muted():
            self.set_compact(True)
            self._apply_alpha(_PILL_ALPHA)
            return
        if self._compact:
            # Manually minimized while unmuted — still honour hide-when-idle.
            self.set_compact(False)
        self._apply_alpha(0.0)

    def _work_in_progress(self) -> bool:
        """Whether aanya still has something on. Asked of the task registry
        directly rather than tracked from events, so it can't drift out of sync
        with reality."""
        if self._thinking:
            return True
        try:
            from ..tasks import runner

            return bool(runner.registry().active())
        except Exception:
            return False

    # ---------- event rendering ----------

    def render(self, payload):
        kind, data = payload
        if kind == "state":
            self._render_state(data.get("phase", ""))
        elif kind == "level":
            self._wave.pushLevel_(data.get("rms", 0.0))
        elif kind == "transcript":
            self.wake()
            self.set_status("heard you")
            self.add_turn("you", data.get("text", ""))
        elif kind == "tool":
            self.set_status(f"working — {str(data.get('name','')).replace('_',' ')}")
        elif kind == "answer":
            self._thinking = False
            self.wake()
            self.set_status("aanya")
            self._wave.setActive_(False)
            self.add_turn("aanya", data.get("text", ""))
            self._schedule_fade("answer", _ANSWER_DWELL_S, _GHOST_HOLD_S)
        elif kind == "notice":
            self.set_status(data.get("text", ""))
            self._wave.setActive_(False)
            self._schedule_fade("notice", 1.5, 3.0)

    def _render_state(self, phase):
        # Unconditional, before any phase branch (including the early return
        # below for a dwelling answer) — every 'state' event is a fresh, cheap
        # opportunity to match the skip button to reality, not just the ones
        # that fall through to the rest of this method.
        self._sync_skip_button()
        if phase == "capturing":
            self.wake()
            self.set_status("listening — click when you're done")
            self._wave.setActive_(True)
        elif phase == "processing":
            self._thinking = True
            self.wake()
            self.set_status("thinking…")
            self._wave.setActive_(False)
            # Working, not idle: let it settle back to the ghost so it's
            # out of the way, but the hide step will block until the work
            # is genuinely done.
            self._schedule_fade("working", _WORKING_DIM_AFTER_S, 0.0)
        elif phase == "speaking":
            # wake(), not just a label change: an answer's fade timer is
            # still running at this point and would dim the panel while
            # aanya is mid-sentence.
            self.wake()
            self.set_status("speaking")
        elif phase == "muted":
            # Loop is in warm standby — keep a visible mute affordance.
            self._fade_token += 1
            self._pending_kind = None
            self._thinking = False
            self.set_compact(True)
            self.set_status("muted")
            self._wave.setActive_(False)
            self._panel.orderFrontRegardless()
            self._apply_alpha(_PILL_ALPHA)
            self._mute_btn.setNeedsDisplay_(True)
            self._pill_btn.setNeedsDisplay_(True)
        elif phase == "keyboard":
            # Typed-command mode — keep the full HUD up with the text field.
            self._fade_token += 1
            self._pending_kind = None
            self._thinking = False
            self.wake()
            self.set_status("typing — Enter to send, Esc to cancel")
            self._wave.setActive_(False)
            self._wave.setHidden_(True)
            self._status.setHidden_(True)
        elif phase in ("idle", "listening"):
            # Waiting for the wake word. Dim quickly to a ghost so the last
            # exchange is still glanceable, then disappear entirely — unless
            # muted, in which case idle settles on the mini pill. An answer
            # currently dwelling keeps its own longer schedule — this event
            # fires immediately after speaking and would otherwise cut it short.
            if self._pending_kind == "answer":
                return
            if self._keyboard_mode:
                # Still in typed-command mode — don't start an idle fade.
                return
            self._thinking = False
            # Clear the label, or it keeps reading "speaking"/"thinking…"
            # long after that stopped being true. The conversation itself
            # is self-explanatory once nothing is happening.
            self.set_status("muted" if self._muted() else "")
            self._wave.setActive_(False)
            if self._muted():
                self.set_compact(True)
                self._panel.orderFrontRegardless()
                self._apply_alpha(_PILL_ALPHA)
            else:
                self._schedule_fade("idle", _IDLE_GHOST_AFTER_S, _GHOST_HOLD_S)

    # ---------- interaction ----------

    # ---------- browser projection ----------

    def attach_browser_projection(self) -> None:
        """Start the CDP screencast and show frames in the HUD thumbnail."""
        if self._projector is not None:
            return
        from ..browser.projector import get_projector

        self._projector = get_projector()
        self._projector.add_listener(self._on_browser_frame)
        self._projector.start()

    def detach_browser_projection(self) -> None:
        """Stop listening and tear down the screencast client."""
        projector = self._projector
        self._projector = None
        if projector is not None:
            try:
                projector.remove_listener(self._on_browser_frame)
            except Exception:
                pass
            try:
                projector.stop()
            except Exception:
                pass
        self._apply_projection(None, None)

    def _on_browser_frame(self, jpeg, url) -> None:
        # Projector callbacks arrive on the worker thread — AppKit needs main.
        AppHelper.callAfter(self._apply_projection, jpeg, url)

    def _apply_projection(self, jpeg, url) -> None:
        """Show/update/hide the thumbnail. Main thread only."""
        if self._compact:
            # Keep state so expanding the pill can reveal an active cast.
            if jpeg:
                self._proj_visible = True
                self._proj_view.setJpeg_url_(jpeg, url)
                # Update the target height too, even while compact, so
                # expanding later lays out at the right size on the first
                # frame instead of the 16:9 fallback.
                natural_h = getattr(self._proj_view, "natural_height", None)
                if natural_h is not None:
                    self._proj_h = natural_h
            else:
                self._proj_visible = False
            return

        if jpeg is None:
            if not self._proj_visible:
                return
            self._proj_visible = False
            self._proj_view.setHidden_(True)
            self._proj_view.setJpeg_url_(None, None)
            if self._proj_pulse is not None:
                self._proj_pulse.invalidate()
                self._proj_pulse = None
            self._resize_to_fit(animate=False)
            return

        was = self._proj_visible
        self._proj_visible = True
        self._proj_view.setJpeg_url_(jpeg, url)
        if self._proj_pulse is None:
            self._proj_pulse = NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
                0.8, True, lambda _t: self._proj_view.pulse_(_t)
            )
        # Adopt the real frame's aspect ratio the moment it's known, so the
        # box height matches the actual content instead of an assumed 16:9 —
        # that mismatch is what showed up as black letterbox bars. Only a
        # genuine change (not every JPEG) triggers a relayout.
        natural_h = getattr(self._proj_view, "natural_height", None)
        ratio_changed = natural_h is not None and abs(natural_h - self._proj_h) > 1.0
        if ratio_changed:
            self._proj_h = natural_h
        if not was or ratio_changed:
            # Reserve transcript space BEFORE unhiding (resize unhides).
            self._resize_to_fit(animate=False)
            if not was:
                self.wake()
        else:
            # Already laid out at the right size — don't thrash the window
            # on every JPEG.
            self._proj_view.setHidden_(False)

    def set_compact(self, compact: bool):
        """Switch between the full conversation HUD and the mini pill."""
        compact = bool(compact)
        if compact == self._compact:
            if compact:
                self._apply_compact_frame()
            return
        self._compact = compact
        self._scroll.setHidden_(compact)
        self._wave.setHidden_(compact)
        self._status.setHidden_(compact)
        self._mute_btn.setHidden_(compact)
        self._pill_btn.setHidden_(not compact)
        self._kb_btn.setHidden_(compact)
        # Projection is a full-HUD affordance — never on the pill. When
        # expanding with an active cast, `_resize_to_fit` unhides after
        # reserving transcript space — don't flash it over the log first.
        if compact:
            self._proj_view.setHidden_(True)
            # No room for a third control on the pill — hide immediately
            # rather than waiting for the next poll tick.
            self._skip_btn.setHidden_(True)
            self._skip_visible = False
            # Compact has no text field — leave keyboard mode without sending
            # rather than leaving a dangling Event the loop would park on.
            if self._keyboard_mode:
                self.cancel_keyboard_input()
            else:
                self._kb_field.setHidden_(True)
            self._apply_compact_frame()
        else:
            self._blur.layer().setCornerRadius_(_CORNER)
            self._blur.setAutoresizingMask_(18)  # width | height
            self._panel.setMovableByWindowBackground_(True)
            # Recenter on the full-panel x (pill uses a different width).
            self._x = (
                NSScreen.mainScreen().visibleFrame().origin.x
                + NSScreen.mainScreen().visibleFrame().size.width
                - _PANEL_W
                - _RIGHT_MARGIN
            )
            # No animation when revealing a reserved projection band — otherwise
            # the scroll can briefly draw through the PiP area mid-tween.
            self._resize_to_fit(animate=not self._proj_visible)
            # Root fills the panel as contentView; blur must fill the root again
            # after leaving the inset compact layout.
            self._blur.setFrame_(self._root.bounds())
            # Expanding while she's mid-utterance should show skip right away
            # rather than waiting up to one poll tick.
            self._sync_skip_button()
        self._chevron_btn.setNeedsDisplay_(True)
        self._mute_btn.setNeedsDisplay_(True)
        self._pill_btn.setNeedsDisplay_(True)
        self._kb_btn.setNeedsDisplay_(True)

    def toggle_compact(self):
        """Chevron: minimize full HUD ↔ expand pill. Works while muted too."""
        self._fade_token += 1
        self._pending_kind = None
        self.set_compact(not self._compact)
        self._panel.orderFrontRegardless()
        if self._compact:
            self._apply_alpha(_PILL_ALPHA if self._muted() else _ALPHA_ACTIVE)
        else:
            self._apply_alpha(_ALPHA_ACTIVE)
            if self._muted():
                self.set_status("muted")

    def begin_pill_gesture(self, event, action: str):
        """Start a click-or-drag on the compact pill.

        `action` is what a clean click (no drag) should do: ``unmute`` (mic
        icon), ``chevron`` (expand/collapse), or ``none`` (grab margin /
        empty chrome — drag only).
        """
        if not self._compact:
            return
        mouse = NSEvent.mouseLocation()
        origin = self._panel.frame().origin
        self._pill_gesture = {
            "action": action,
            "start_mouse": (float(mouse.x), float(mouse.y)),
            "start_origin": (float(origin.x), float(origin.y)),
            "dragging": False,
        }

    def continue_pill_gesture(self, event):
        """Follow the cursor once movement clears the drag threshold."""
        g = self._pill_gesture
        if not g:
            return
        mouse = NSEvent.mouseLocation()
        dx = float(mouse.x) - g["start_mouse"][0]
        dy = float(mouse.y) - g["start_mouse"][1]
        if not g["dragging"] and _movement_is_drag(dx, dy):
            g["dragging"] = True
        if not g["dragging"]:
            return
        x, y = self._clamp_pill_origin(
            g["start_origin"][0] + dx,
            g["start_origin"][1] + dy,
        )
        self._panel.setFrameOrigin_((x, y))

    def end_pill_gesture(self, event=None):
        """Drop (persist position) or fire the pending click action."""
        g = self._pill_gesture
        self._pill_gesture = None
        if not g:
            return
        if g["dragging"]:
            origin = self._panel.frame().origin
            self._pill_origin = (float(origin.x), float(origin.y))
            try:
                from .. import reload_session

                reload_session.set_pill_origin(self._pill_origin)
            except Exception:  # noqa: BLE001
                pass
            return
        action = g["action"]
        if action == "unmute":
            self.pill_clicked()
        elif action == "chevron":
            self.toggle_compact()

    def toggle_muted(self):
        """Mute button on the full HUD — flips the shared audio.muted flag."""
        try:
            if audio.muted.is_set():
                audio.muted.clear()
            else:
                audio.muted.set()
        except Exception as exc:  # noqa: BLE001
            print(f"[hud] mute toggle failed: {exc}", file=sys.stderr, flush=True)
            return
        self._on_mute_changed()

    def pill_clicked(self):
        """Clean click on the pill mic icon — unmute (or expand if only minimized)."""
        try:
            if audio.muted.is_set():
                audio.muted.clear()
                self._on_mute_changed()
                return
        except Exception as exc:  # noqa: BLE001
            print(f"[hud] pill unmute failed: {exc}", file=sys.stderr, flush=True)
            return
        # Unmuted but compact (manual minimize) — expand back.
        self.toggle_compact()

    def _on_mute_changed(self):
        """Apply HUD layout/visibility after the shared muted flag flips."""
        self._fade_token += 1
        self._pending_kind = None
        self._mute_btn.setNeedsDisplay_(True)
        self._pill_btn.setNeedsDisplay_(True)
        if self._muted():
            self.set_compact(True)
            self.set_status("muted")
            self._wave.setActive_(False)
            self._panel.orderFrontRegardless()
            self._apply_alpha(_PILL_ALPHA)
        else:
            # Restores normal idle-hide: expand, then fade away like today.
            self.set_compact(False)
            self.set_status("")
            self._panel.orderFrontRegardless()
            self._apply_alpha(_ALPHA_ACTIVE)
            self._schedule_fade("idle", _IDLE_GHOST_AFTER_S, _GHOST_HOLD_S)

    def click(self):
        """Clicking while capturing means 'I'm done talking' — the on-screen
        equivalent of pressing Enter, needed because with a HUD on screen the
        terminal usually isn't focused. Compact mode handles its own gestures
        (drag / mic / chevron); this path is full-HUD only."""
        if self._compact:
            return
        if audio.capture_active.is_set():
            audio.stop_requested.set()

    # ---------- skip button ----------

    def _sync_skip_button(self):
        """Show the skip button exactly while `audio.speaking` is set (and the
        HUD isn't collapsed to the pill, where there's no room for it).

        Called both immediately (from `_render_state`, on every 'state' event)
        and from a standalone poll timer (`_SKIP_POLL_SECONDS`) — the poll is
        the part that matters for a short tool-progress phrase like "Reading
        that file.", which sets `speaking` directly via `tts.speak()` without
        going through `_speak_locked` and so never publishes a matching
        'state' event at all.
        """
        try:
            is_speaking = audio.speaking.is_set()
        except Exception:
            is_speaking = False
        if not is_speaking:
            # Clip finished (or never started) — lift any post-click suppress
            # so the next utterance can show the button again.
            self._skip_suppressed = False
        visible = (
            bool(is_speaking)
            and not self._compact
            and not self._skip_suppressed
        )
        if visible == self._skip_visible:
            return
        self._skip_visible = visible
        self._skip_btn.setHidden_(not visible)
        self._skip_btn.setNeedsDisplay_(True)

    def skip_speech(self):
        """Skip button: stop whatever aanya is saying right now and move on.

        Reuses the exact stop mechanism barge-in already relies on
        (`tts.stop_playback()`) instead of inventing a second one — it kills
        the `afplay` process if one is already running, or arms an early
        -abort if the clip is still being generated, and marks the clip
        interrupted so `speak()` returns immediately. The caller's own
        `finally` (either `_speak_locked` or `_speak_progress`) then clears
        `speaking` and — for the locked path — publishes 'idle', so the voice
        loop moves on with nothing special for the HUD to reset.

        Safe to click in the gap between utterances (e.g. a race right as
        speech finishes on its own): `stop_playback()` is a no-op whenever
        nothing is currently in flight.
        """
        try:
            stopped = tts.stop_playback()
        except Exception as exc:  # noqa: BLE001 — HUD must never break voice
            print(f"[hud] skip failed: {exc}", file=sys.stderr, flush=True)
            return
        if not stopped:
            # Nothing in flight yet (speaking can be set a beat before
            # speak() arms _in_flight). Leave the button alone so the poll
            # can keep tracking the real clip once it starts.
            return
        # Immediate feedback rather than waiting for the next poll tick —
        # and suppress re-show until speaking clears, or the poll would
        # flash the button back on for one tick while speak() winds down.
        self._skip_suppressed = True
        self._skip_visible = False
        self._skip_btn.setHidden_(True)

    # ---------- keyboard-input mode ----------

    def toggle_keyboard_input(self):
        """Keyboard button: enter typed-command mode, or cancel if already in it.

        Entering sets the shared `audio.keyboard_input` Event (wake detectors
        abort; the voice loop parks on `_await_typed_command`) and makes the
        panel briefly keyable so the text field can receive keystrokes — the
        HUD is otherwise a non-activating panel that never steals focus.
        """
        if self._keyboard_mode:
            self.cancel_keyboard_input()
            return
        self._enter_keyboard_input()

    def _enter_keyboard_input(self):
        if self._compact:
            self.set_compact(False)
        self.wake()
        self._keyboard_mode = True
        try:
            audio.keyboard_input.set()
        except Exception as exc:  # noqa: BLE001
            print(f"[hud] keyboard mode flag failed: {exc}", file=sys.stderr, flush=True)
            self._keyboard_mode = False
            return
        self._kb_field.setStringValue_("")
        self._kb_field.setHidden_(False)
        self._wave.setHidden_(True)
        self._status.setHidden_(True)
        self.set_status("typing — Enter to send, Esc to cancel")
        self._kb_btn.setNeedsDisplay_(True)
        # Non-activating panels can't become key. Drop that bit for the
        # duration of typing so the field editor can receive keystrokes;
        # restored on exit. Also disable movable-by-background: with it on,
        # clicks on this bezel-less field (and its field editor) are treated
        # as window drags — PanelView.mouseDown_ takes over chrome dragging
        # while this is off. Focus is deferred one run-loop tick so the
        # keyboard-button mouse-up does not immediately steal first-responder
        # back from the field.
        try:
            self._kb_saved_style = self._panel.styleMask()
            self._panel.setStyleMask_(_STYLE_BORDERLESS)
            self._panel.setBecomesKeyOnlyIfNeeded_(False)
            self._panel.setMovableByWindowBackground_(False)
        except Exception as exc:  # noqa: BLE001
            print(f"[hud] keyboard focus prep failed: {exc}", file=sys.stderr, flush=True)
            return
        AppHelper.callAfter(self._focus_keyboard_field)

    def _focus_keyboard_field(self):
        """Make the typed-command field first responder so typing starts immediately."""
        if not self._keyboard_mode:
            return
        try:
            NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            self._panel.makeKeyAndOrderFront_(None)
            if not self._panel.makeFirstResponder_(self._kb_field):
                # One more attempt next tick — AppKit sometimes refuses while
                # still finishing the control-button mouse tracking.
                AppHelper.callAfter(self._focus_keyboard_field_retry)
                return
            self._kb_field.selectText_(None)
        except Exception as exc:  # noqa: BLE001
            print(f"[hud] keyboard focus failed: {exc}", file=sys.stderr, flush=True)

    def _focus_keyboard_field_retry(self):
        if not self._keyboard_mode:
            return
        try:
            self._panel.makeKeyAndOrderFront_(None)
            self._panel.makeFirstResponder_(self._kb_field)
            self._kb_field.selectText_(None)
        except Exception as exc:  # noqa: BLE001
            print(f"[hud] keyboard focus retry failed: {exc}", file=sys.stderr, flush=True)

    def cancel_keyboard_input(self):
        """Esc / keyboard-button toggle-off: leave mode without sending."""
        try:
            audio.cancel_keyboard_input()
        except Exception as exc:  # noqa: BLE001
            print(f"[hud] keyboard cancel failed: {exc}", file=sys.stderr, flush=True)
        self._leave_keyboard_ui()

    def submit_keyboard_input(self):
        """Enter: enqueue the typed text for the voice loop as a spoken command.

        Same downstream path as a spoken transcript — ``submit_typed_command``
        puts the string on ``typed_commands``; the voice loop drains it into
        the identical handler (events → manager/brain → reply). No STT step
        because the text is already available.
        """
        try:
            text = str(self._kb_field.stringValue() or "")
        except Exception:
            text = ""
        try:
            audio.submit_typed_command(text)
        except Exception as exc:  # noqa: BLE001
            print(f"[hud] keyboard submit failed: {exc}", file=sys.stderr, flush=True)
        self._leave_keyboard_ui()

    def _leave_keyboard_ui(self):
        """Restore the non-activating HUD after keyboard mode ends."""
        was = self._keyboard_mode
        self._keyboard_mode = False
        self._kb_field.setStringValue_("")
        self._kb_field.setHidden_(True)
        if not self._compact:
            self._wave.setHidden_(False)
            self._status.setHidden_(False)
        self._kb_btn.setNeedsDisplay_(True)
        # Put the panel back to glanceable / non-activating.
        try:
            if self._panel.isKeyWindow():
                self._panel.resignKeyWindow()
            if self._kb_saved_style is not None:
                self._panel.setStyleMask_(self._kb_saved_style)
                self._kb_saved_style = None
            else:
                self._panel.setStyleMask_(
                    _STYLE_BORDERLESS | _STYLE_NONACTIVATING_PANEL
                )
            self._panel.setBecomesKeyOnlyIfNeeded_(True)
            # Compact mode manages its own drag gestures; full HUD uses
            # movable-by-background again now that the field is gone.
            if not self._compact:
                self._panel.setMovableByWindowBackground_(True)
        except Exception as exc:  # noqa: BLE001
            print(f"[hud] keyboard leave failed: {exc}", file=sys.stderr, flush=True)
        if was:
            self.set_status("")


def _italic(font):
    """Italic variant, falling back to the upright face if the family has
    none — a missing italic must not blank the text."""
    converted = NSFontManager.sharedFontManager().convertFont_toHaveTrait_(font, 1 << 0)
    return converted or font


def _attr(text, font, color, para):
    return NSMutableAttributedString.alloc().initWithString_attributes_(
        text,
        {
            NSFontAttributeName: font,
            NSForegroundColorAttributeName: color,
            NSParagraphStyleAttributeName: para,
        },
    )


def _draw_mic_icon(bounds, color, slashed: bool = False):
    """Simple mic glyph (capsule + stand). Slash when muted."""
    color.set()
    w, h = bounds.size.width, bounds.size.height
    cx, cy = w / 2.0, h / 2.0 + 1.0
    # Capsule body
    body = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        NSMakeRect(cx - 3.5, cy - 5.5, 7.0, 11.0), 3.5, 3.5
    )
    body.setLineWidth_(1.6)
    body.stroke()
    # U-shaped yoke
    yoke = NSBezierPath.bezierPath()
    yoke.moveToPoint_((cx - 6.0, cy - 1.0))
    yoke.curveToPoint_controlPoint1_controlPoint2_(
        (cx + 6.0, cy - 1.0), (cx - 6.0, cy - 8.5), (cx + 6.0, cy - 8.5)
    )
    yoke.setLineWidth_(1.5)
    yoke.stroke()
    # Stand + base
    stem = NSBezierPath.bezierPath()
    stem.moveToPoint_((cx, cy - 8.0))
    stem.lineToPoint_((cx, cy - 11.0))
    stem.moveToPoint_((cx - 4.0, cy - 11.0))
    stem.lineToPoint_((cx + 4.0, cy - 11.0))
    stem.setLineWidth_(1.5)
    stem.stroke()
    if slashed:
        slash = NSBezierPath.bezierPath()
        slash.moveToPoint_((cx - 7.0, cy - 10.0))
        slash.lineToPoint_((cx + 7.0, cy + 8.0))
        slash.setLineWidth_(2.0)
        slash.stroke()


def _draw_chevron(bounds, color, point_up: bool):
    """Small V chevron; point_up means 'expand', otherwise 'collapse'."""
    color.set()
    w, h = bounds.size.width, bounds.size.height
    cx, cy = w / 2.0, h / 2.0
    path = NSBezierPath.bezierPath()
    if point_up:
        path.moveToPoint_((cx - 5.0, cy + 2.0))
        path.lineToPoint_((cx, cy - 3.0))
        path.lineToPoint_((cx + 5.0, cy + 2.0))
    else:
        path.moveToPoint_((cx - 5.0, cy - 2.0))
        path.lineToPoint_((cx, cy + 3.0))
        path.lineToPoint_((cx + 5.0, cy - 2.0))
    path.setLineWidth_(1.8)
    path.setLineCapStyle_(1)  # round
    path.setLineJoinStyle_(1)
    path.stroke()


def _draw_skip_icon(bounds, color):
    """The familiar media 'skip' glyph — two right-pointing triangles and a
    trailing bar — for the skip-speaking control."""
    color.set()
    w, h = bounds.size.width, bounds.size.height
    cy = h / 2.0
    tri_w, tri_h = 5.5, 8.0

    def _triangle(cx):
        path = NSBezierPath.bezierPath()
        path.moveToPoint_((cx - tri_w / 2.0, cy - tri_h / 2.0))
        path.lineToPoint_((cx - tri_w / 2.0, cy + tri_h / 2.0))
        path.lineToPoint_((cx + tri_w / 2.0, cy))
        path.closePath()
        path.fill()

    center = w / 2.0
    _triangle(center - 5.0)
    _triangle(center + 1.0)
    bar = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        NSMakeRect(center + 5.5, cy - tri_h / 2.0, 1.6, tri_h), 0.8, 0.8
    )
    bar.fill()


def _draw_keyboard_icon(bounds, color, active: bool = False):
    """Clean keyboard glyph — rounded slab, two rows of key squares and a wide
    space bar, matching the stroke style of the other HUD icons.

    When `active` (keyboard-input mode is on) the outline is drawn slightly
    heavier so the toggle state is visible at a glance.
    """
    color.set()
    w, h = bounds.size.width, bounds.size.height
    cx = w / 2.0
    lw = 1.8 if active else 1.4
    # Body: a wide, flat slab, vertically centred in the 22px hit target.
    body = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        NSMakeRect(3.5, 6.0, w - 7.0, h - 12.0), 2.0, 2.0
    )
    body.setLineWidth_(lw)
    body.setLineCapStyle_(1)
    body.setLineJoinStyle_(1)
    body.stroke()
    # Top + middle rows of key squares, then a wide space bar — reads as a
    # keyboard at a glance instead of a squashed grid of dots.
    key_w, key_h, gap = 2.6, 2.0, 1.0
    rows = (
        (4, 12.8),
        (3, 10.1),
    )
    for n, y in rows:
        row_w = n * key_w + (n - 1) * gap
        x0 = cx - row_w / 2.0
        for i in range(n):
            key = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                NSMakeRect(x0 + i * (key_w + gap), y, key_w, key_h), 0.5, 0.5
            )
            key.fill()
    # Space bar along the bottom of the slab.
    space = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        NSMakeRect(cx - 6.5, 7.4, 13.0, 2.0), 1.0, 1.0
    )
    space.fill()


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


def run(on_ready=None, restored_snapshot=None) -> None:
    """Own the main thread with the AppKit run loop.

    The voice loop runs on a background thread instead — AppKit requires the
    main thread for any UI, and that ordering is the single structural change
    the HUD imposes on the app.

    ``restored_snapshot`` is the dict from ``reload_session.begin_or_restore()``
    when this process was respawned by ``aanya-reload``; cold starts pass None.
    """
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(_ACTIVATION_ACCESSORY)  # no Dock icon
    panel = create_panel()
    if restored_snapshot:
        panel.restore_from_snapshot(restored_snapshot)
    install(panel)
    panel.attach_browser_projection()
    global _active_panel
    _active_panel = panel
    _install_interrupt_handling()
    if on_ready is not None:
        on_ready()
    # installInterrupt=False: PyObjC's own handler does not reliably fire here
    # (see _install_interrupt_handling), so we own SIGINT ourselves.
    AppHelper.runEventLoop(installInterrupt=False)
    _shutdown()


def _shutdown() -> None:
    """Put the terminal back before the process goes away.

    In HUD mode the voice loop — and with it the `with EscListener()` block that
    owns cbreak mode — runs on a daemon thread, so its cleanup never runs at
    exit. Skipping this leaves the user's shell with no echo and no line
    editing.
    """
    global _active_panel
    panel = _active_panel
    _active_panel = None
    if panel is not None:
        try:
            panel.detach_browser_projection()
        except Exception:
            pass
    from ..voice import keys

    keys.restore_terminal()


def _install_interrupt_handling() -> None:
    """Make Ctrl+C actually quit while AppKit owns the main thread.

    Cocoa's run loop is a C call: while the main thread is parked inside it,
    Python executes no bytecode, so a pending SIGINT handler never gets to run
    and Ctrl+C appears to do nothing at all (confirmed — the process survived
    SIGINT indefinitely, including with PyObjC's own installInterrupt=True).

    The fix is two parts: own the signal, and give Python regular opportunities
    to notice it via a no-op repeating timer.
    """
    interrupted = threading.Event()

    def _on_sigint(_signum, _frame):
        # Do as little as possible in here. This runs re-entrantly on the main
        # thread, potentially interrupting a Cocoa call — touching AppKit or
        # unwinding the interpreter from this context is what was producing a
        # segfault on quit. Just record the request; the timer below acts on it
        # from a normal main-thread context.
        interrupted.set()

    try:
        signal.signal(signal.SIGINT, _on_sigint)
    except ValueError:
        return  # not on the main thread (e.g. embedded) — nothing to install

    def _tick(_timer):
        if not interrupted.is_set():
            return
        print("[voice] stopping.", file=sys.stderr, flush=True)
        _shutdown()
        sys.stderr.flush()
        sys.stdout.flush()
        # Leave immediately instead of unwinding. The mic stream, the audio
        # subprocess and the worker threads are all still live; letting the
        # interpreter tear those down while CoreAudio is mid-callback is what
        # crashed on exit (segfault + leaked semaphores). There is nothing left
        # to persist at this point — memory and schedules are already committed
        # to Postgres — so exiting now costs nothing and is deterministic.
        os._exit(0)

    NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
        _INTERRUPT_POLL_SECONDS, True, _tick
    )
