"""Brief full-screen 'camera flash' after a successful screen capture.

Fired AFTER `screencapture` has already written the pixels to disk, so the
overlay is never composited into the image the user (or the vision model)
sees — it is purely visual feedback that the shutter fired.

Best-effort and opt-outable:
  * Default ON; set `AANYA_CAPTURE_FLASH=0` (or false/no/off) to disable.
  * Missing pyobjc, non-macOS, locked screen, headless, or any AppKit
    failure → silent no-op. Never raises into the capture path.
  * When the HUD's AppKit run loop is already alive, the flash is scheduled
    on the main thread (same marshalling the HUD uses). Otherwise a tiny
    detached subprocess owns a short-lived NSApplication just for the fade,
    so one-shot CLI / background workers without a HUD still get the flash.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent

# Soft white — reads as a shutter flash, not a strobe.
_PEAK_ALPHA = 0.70
_DURATION_S = 0.20
_STEPS = 8

# Match the HUD's window level / collection behaviour so the flash sits above
# normal windows the same way, without stealing focus or fighting the panel.
_LEVEL_STATUS = 25
_STYLE_BORDERLESS = 0
_BEHAVIOR_CAN_JOIN_ALL_SPACES = 1 << 0
_BEHAVIOR_FULLSCREEN_AUXILIARY = 1 << 8
_ACTIVATION_ACCESSORY = 1
_BACKING_BUFFERED = 2


def flash_wanted() -> bool:
    """Default ON; AANYA_CAPTURE_FLASH=0/false/no/off disables."""
    return os.environ.get("AANYA_CAPTURE_FLASH", "").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def trigger_capture_flash() -> None:
    """Fire-and-forget. Never raises; never blocks waiting for the fade."""
    if not flash_wanted() or sys.platform != "darwin":
        return
    try:
        if _try_schedule_in_process():
            return
        _spawn_subprocess()
    except Exception:
        return


def _try_schedule_in_process() -> bool:
    """If an AppKit run loop is already running (HUD voice mode), schedule
    the flash on the main thread. Returns True when scheduled, False when
    the caller should fall back to a subprocess."""
    try:
        from AppKit import NSApp
        from PyObjCTools import AppHelper
    except ImportError:
        return False
    app = NSApp
    if app is None or not app.isRunning():
        return False
    AppHelper.callAfter(_animate_flash)
    return True


def _spawn_subprocess() -> None:
    """Detached helper process — same shape as background consolidation."""
    subprocess.Popen(
        [sys.executable, "-m", "orchestrator.flash"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        cwd=str(_REPO_ROOT),
        env={**os.environ},
    )


def _animate_flash() -> None:
    """Create a soft-white overlay on every display and fade it out.

    Must run on the AppKit main thread (or in a process whose main thread we
    own). Blocks that thread for ~_DURATION_S — deliberate: the flash *is*
    the UI for those 200ms.
    """
    from AppKit import NSColor, NSScreen, NSWindow
    from Foundation import NSDate, NSRunLoop

    screens = list(NSScreen.screens() or [])
    if not screens:
        return

    windows = []
    for screen in screens:
        frame = screen.frame()
        win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            frame,
            _STYLE_BORDERLESS,
            _BACKING_BUFFERED,
            False,
        )
        win.setLevel_(_LEVEL_STATUS)
        win.setOpaque_(False)
        win.setBackgroundColor_(NSColor.whiteColor())
        win.setAlphaValue_(_PEAK_ALPHA)
        win.setIgnoresMouseEvents_(True)
        win.setHasShadow_(False)
        win.setCollectionBehavior_(
            _BEHAVIOR_CAN_JOIN_ALL_SPACES | _BEHAVIOR_FULLSCREEN_AUXILIARY
        )
        # Never become key — keep typing wherever you were.
        win.setHidesOnDeactivate_(False)
        win.orderFrontRegardless()
        windows.append(win)

    step = _DURATION_S / float(_STEPS)
    for i in range(_STEPS):
        alpha = _PEAK_ALPHA * (1.0 - (i + 1) / float(_STEPS))
        for win in windows:
            win.setAlphaValue_(alpha)
        NSRunLoop.currentRunLoop().runUntilDate_(
            NSDate.dateWithTimeIntervalSinceNow_(step)
        )

    for win in windows:
        win.orderOut_(None)


def main() -> None:
    """`python -m orchestrator.flash` — standalone fade, then exit."""
    if not flash_wanted() or sys.platform != "darwin":
        return
    try:
        from AppKit import NSApplication
        from Foundation import NSDate, NSRunLoop

        app = NSApplication.sharedApplication()
        app.setActivationPolicy_(_ACTIVATION_ACCESSORY)
        _animate_flash()
        # Drain any trailing AppKit work briefly, then leave.
        NSRunLoop.currentRunLoop().runUntilDate_(
            NSDate.dateWithTimeIntervalSinceNow_(0.02)
        )
    except Exception:
        return


if __name__ == "__main__":
    main()
