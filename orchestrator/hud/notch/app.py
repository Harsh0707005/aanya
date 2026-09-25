"""AppKit run loop ownership for the notch surface.

Mirrors ``orchestrator.hud.panel.run()``: AppKit owns the main thread; the
voice loop (if any) runs on a background daemon thread started from
``on_ready``.
"""

from __future__ import annotations

import os
import signal
import sys
import threading

from AppKit import NSApplication, NSTimer
from PyObjCTools import AppHelper

from . import geometry, surface as surface_mod

_ACTIVATION_ACCESSORY = 1
_INTERRUPT_POLL_SECONDS = 0.2
_active_surface = None


def run(on_ready=None, restored_snapshot=None) -> None:
    """Own the main thread with the AppKit run loop.

    ``restored_snapshot`` is accepted for API parity with ``panel.run`` and
    currently unused (the notch surface has no conversation log to restore).
    """
    del restored_snapshot  # API parity; notch has nothing to restore yet
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(_ACTIVATION_ACCESSORY)

    mode, reason = geometry.detect_mode()
    if mode != geometry.NotchMode.NOTCHED:
        print(
            f"[notch] refusing to show surface: {mode.value} — {reason}",
            file=sys.stderr,
            flush=True,
        )
        if on_ready is not None:
            on_ready()
        # No surface; still run a minimal loop so callers that expect AppKit
        # ownership don't fall through. Prefer exiting cleanly instead.
        return

    rect = geometry.current_rect()
    surf = surface_mod.create_surface(rect=rect)
    surface_mod.install(surf)
    global _active_surface
    _active_surface = surf
    _install_interrupt_handling()
    if on_ready is not None:
        on_ready()
    AppHelper.runEventLoop(installInterrupt=False)
    _shutdown()


def _shutdown() -> None:
    global _active_surface
    _active_surface = None
    try:
        from ...voice import keys

        keys.restore_terminal()
    except Exception:
        pass


def _install_interrupt_handling() -> None:
    interrupted = threading.Event()

    def _on_sigint(_signum, _frame):
        interrupted.set()

    try:
        signal.signal(signal.SIGINT, _on_sigint)
    except ValueError:
        return

    def _tick(_timer):
        if not interrupted.is_set():
            return
        print("[notch] stopping.", file=sys.stderr, flush=True)
        _shutdown()
        sys.stderr.flush()
        sys.stdout.flush()
        os._exit(0)

    NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
        _INTERRUPT_POLL_SECONDS, True, _tick
    )
