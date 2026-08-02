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

Three behaviours worth knowing:
  * **Top-anchored growth.** The window's TOP edge is fixed and its height
    grows downward as turns accumulate (capped, then it scrolls). macOS
    origins are bottom-left, so holding the top still means lowering
    origin.y by exactly the height gained.
  * **Three opacity states.** Active while something is happening, a faint
    ghost once idle so you can still glance back at what was said, then gone.
  * **Main-thread discipline.** Events arrive on the mic, announcer and worker
    threads; every UI touch is marshalled via AppHelper.callAfter, because
    AppKit is not thread-safe.
"""

import os
import signal
import sys
import threading
import time

import objc
from AppKit import (
    NSApplication,
    NSBezierPath,
    NSColor,
    NSFont,
    NSFontAttributeName,
    NSForegroundColorAttributeName,
    NSMakeRect,
    NSMutableParagraphStyle,
    NSPanel,
    NSParagraphStyleAttributeName,
    NSScreen,
    NSScrollView,
    NSTextView,
    NSTimer,
    NSView,
    NSVisualEffectView,
)
from Foundation import NSMakeSize, NSMutableAttributedString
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

# How often the main thread re-enters Python so a pending SIGINT handler can
# run. Small enough that Ctrl+C feels instant, coarse enough to be free.
_INTERRUPT_POLL_SECONDS = 0.2

# --- geometry: a narrow column against the right edge ---
_PANEL_W = 400.0
_RIGHT_MARGIN = 22.0
_TOP_MARGIN = 16.0
_PAD = 18.0
_CORNER = 16.0

_FOOTER_H = 54.0               # waveform + status strip, fixed at the bottom
_MIN_LOG_H = 26.0
_MAX_LOG_H = 460.0             # beyond this the transcript scrolls instead

# --- opacity states ---
# Deliberately never fully opaque: this sits on top of whatever you're actually
# working in, so it should read as an overlay rather than block the window.
_ALPHA_ACTIVE = 0.90
_ALPHA_GHOST = 0.20

_ANSWER_DWELL_S = 9.0          # answer stays fully readable this long
_GHOST_HOLD_S = 15.0           # then lingers faintly, still glanceable
_IDLE_GHOST_AFTER_S = 1.2      # going idle dims almost immediately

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

_WAVE_BARS = 30
# RMS is on the int16 scale; a normal speaking voice maps across most of the
# bar height at this full-scale without clipping constantly.
_WAVE_FULL_SCALE = 4000.0


class WaveView(NSView):
    """Live mic level as bars growing from the centre line.

    Fed by the same per-block RMS the endpointer already computes, so it shows
    exactly what aanya is hearing — a flat row means the mic genuinely isn't
    picking you up.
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
            NSColor.colorWithCalibratedRed_green_blue_alpha_(*_ACCENT, 1.0).set()
        else:
            NSColor.colorWithCalibratedRed_green_blue_alpha_(*_TEXT_YOU, 0.16).set()

        for i, level in enumerate(self._levels):
            # A floor keeps the row visible (and clearly "listening") in silence
            # rather than collapsing into an empty strip.
            h = max(2.0, level * (height - 4.0))
            x = i * (bar_w + gap)
            NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                NSMakeRect(x, mid - h / 2.0, bar_w, h), bar_w / 2.0, bar_w / 2.0
            ).fill()


class HudPanel:
    """Owns the window and its subviews. All methods assume the main thread.

    Deliberately a plain Python class, not an NSObject subclass: it never
    receives Objective-C callbacks, and subclassing would force every helper to
    obey selector arity rules for no benefit.
    """

    def __init__(self):
        self._turns: list[tuple[str, str]] = []
        self._fade_token = 0
        self._pending_kind = None
        self._build()

    # ---------- construction ----------

    def _build(self):
        vf = NSScreen.mainScreen().visibleFrame()
        # Top-right. x and the TOP edge stay fixed for the window's whole
        # life; only the height changes, so the panel grows downward from a
        # stable corner. visibleFrame already excludes the menu bar.
        self._x = vf.origin.x + vf.size.width - _PANEL_W - _RIGHT_MARGIN
        self._top = vf.origin.y + vf.size.height - _TOP_MARGIN

        height = _PAD + _MIN_LOG_H + _FOOTER_H
        panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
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

        blur = NSVisualEffectView.alloc().initWithFrame_(
            NSMakeRect(0, 0, _PANEL_W, height)
        )
        blur.setMaterial_(_VE_MATERIAL_HUD)
        blur.setBlendingMode_(_VE_BLENDING_BEHIND_WINDOW)
        blur.setState_(_VE_STATE_ACTIVE)
        blur.setWantsLayer_(True)
        blur.layer().setCornerRadius_(_CORNER)
        blur.layer().setMasksToBounds_(True)
        blur.setAutoresizingMask_(18)  # width | height
        panel.setContentView_(blur)

        # --- footer (fixed to the bottom): waveform + status ---
        self._wave = WaveView.alloc().initWithFrame_(
            NSMakeRect(_PAD, 30, _PANEL_W - 2 * _PAD, 18)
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
        self._scroll.setHasVerticalScroller_(False)
        self._scroll.setAutoresizingMask_(18)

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

        self._panel = panel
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

    def _render_log(self):
        body = NSMutableAttributedString.alloc().init()
        para = NSMutableParagraphStyle.alloc().init()
        para.setLineSpacing_(2.0)
        para.setParagraphSpacing_(7.0)

        for i, (role, text) in enumerate(self._turns):
            if role == "you":
                color = NSColor.colorWithCalibratedRed_green_blue_alpha_(*_TEXT_YOU, 0.52)
                font = NSFont.systemFontOfSize_weight_(12.5, 0.0)
            else:
                color = NSColor.colorWithCalibratedRed_green_blue_alpha_(*_TEXT_AANYA, 0.97)
                font = NSFont.systemFontOfSize_weight_(13.5, 0.0)
            prefix = "" if i == 0 else "\n"
            body.appendAttributedString_(
                _attr(f"{prefix}{text}", font, color, para)
            )

        self._log.textStorage().setAttributedString_(body)
        self._resize_to_fit()
        # Keep the newest line in view once the log is long enough to scroll.
        self._log.scrollRangeToVisible_((body.length(), 0))

    def _resize_to_fit(self):
        lm = self._log.layoutManager()
        lm.ensureLayoutForTextContainer_(self._log.textContainer())
        used = lm.usedRectForTextContainer_(self._log.textContainer())
        log_h = max(_MIN_LOG_H, min(_MAX_LOG_H, used.size.height + 6))

        height = _PAD + log_h + _FOOTER_H
        # Top edge stays put; the window grows DOWNWARD. Since macOS frames
        # are measured from the bottom-left, origin.y drops as height grows.
        self._panel.setFrame_display_animate_(
            NSMakeRect(self._x, self._top - height, _PANEL_W, height), True, True
        )
        self._scroll.setFrame_(
            NSMakeRect(_PAD - 4, _FOOTER_H, _PANEL_W - 2 * _PAD + 8, log_h)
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

    def _set_alpha(self, alpha):
        self._panel.animator().setAlphaValue_(alpha)

    def wake(self):
        """Bring the panel to full working opacity and cancel any pending fade."""
        self._fade_token += 1
        self._pending_kind = None
        self._panel.orderFrontRegardless()
        self._set_alpha(_ALPHA_ACTIVE)

    def _schedule_fade(self, kind: str, dwell: float, hold: float):
        """dwell at current opacity → ghost → gone.

        Token-guarded so a newer interaction cancels an older pending fade;
        without it, a fast follow-up would be wiped out mid-sentence by the
        previous answer's timer.
        """
        self._fade_token += 1
        token = self._fade_token
        self._pending_kind = kind

        def _seq():
            time.sleep(dwell)
            if token != self._fade_token:
                return
            AppHelper.callAfter(self._set_alpha, _ALPHA_GHOST)
            time.sleep(hold)
            if token != self._fade_token:
                return
            AppHelper.callAfter(self._set_alpha, 0.0)

        threading.Thread(target=_seq, daemon=True).start()

    # ---------- event rendering ----------

    def render(self, payload):
        kind, data = payload
        if kind == "state":
            self._render_state(data.get("phase", ""))
        elif kind == "level":
            self._wave.push_(float(data.get("rms", 0.0)) / _WAVE_FULL_SCALE)
        elif kind == "transcript":
            self.wake()
            self.set_status("heard you")
            self.add_turn("you", data.get("text", ""))
        elif kind == "tool":
            self.set_status(f"working — {str(data.get('name','')).replace('_',' ')}")
        elif kind == "answer":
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
        if phase == "capturing":
            self.wake()
            self.set_status("listening — click when you're done")
            self._wave.setActive_(True)
        elif phase == "processing":
            self.wake()
            self.set_status("thinking…")
            self._wave.setActive_(False)
        elif phase == "speaking":
            self.set_status("speaking")
        elif phase in ("idle", "listening"):
            # Waiting for the wake word. Dim quickly to a ghost so the last
            # exchange is still glanceable, then disappear entirely. An answer
            # currently dwelling keeps its own longer schedule — this event
            # fires immediately after speaking and would otherwise cut it short.
            if self._pending_kind == "answer":
                return
            self._wave.setActive_(False)
            self._schedule_fade("idle", _IDLE_GHOST_AFTER_S, _GHOST_HOLD_S)

    # ---------- interaction ----------

    def click(self):
        """Clicking while capturing means 'I'm done talking' — the on-screen
        equivalent of pressing Enter, needed because with a HUD on screen the
        terminal usually isn't focused."""
        if audio.capture_active.is_set():
            audio.stop_requested.set()


def _attr(text, font, color, para):
    return NSMutableAttributedString.alloc().initWithString_attributes_(
        text,
        {
            NSFontAttributeName: font,
            NSForegroundColorAttributeName: color,
            NSParagraphStyleAttributeName: para,
        },
    )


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
        if interrupted.is_set():
            # Second Ctrl+C: the graceful stop is evidently wedged, so leave
            # immediately rather than trapping the user in a process they've
            # now twice asked to end.
            _shutdown()
            os._exit(130)
        interrupted.set()
        print("[voice] stopping.", file=sys.stderr, flush=True)
        # Restore the terminal HERE rather than after runEventLoop returns:
        # stopping the loop from inside a signal handler doesn't reliably
        # unwind back to our caller, so anything left until "after" may simply
        # never run. _shutdown is idempotent, so doing it twice is harmless.
        _shutdown()
        AppHelper.stopEventLoop()

    try:
        signal.signal(signal.SIGINT, _on_sigint)
    except ValueError:
        return  # not on the main thread (e.g. embedded) — nothing to install

    NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
        _INTERRUPT_POLL_SECONDS, True, lambda _timer: None
    )
