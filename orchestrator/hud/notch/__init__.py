"""Optional native macOS notch voice surface (PyObjC).

Import-safe everywhere: ``available()`` reports whether this machine can show
it. Only ``NotchMode.NOTCHED`` is implemented in this build.
"""

from __future__ import annotations

import sys

from .geometry import NotchMode, detect_mode  # re-export

MODE = NotchMode  # alias for callers that want ``notch.MODE``


def available() -> tuple[bool, str]:
    """(can_show_notch, reason_if_not)."""
    if sys.platform != "darwin":
        return False, "not macOS"
    try:
        import AppKit  # noqa: F401
        from PyObjCTools import AppHelper  # noqa: F401
    except ImportError:
        return False, "pyobjc not installed — pip install -e '.[hud]'"
    mode, reason = detect_mode()
    if mode != NotchMode.NOTCHED:
        return False, reason or f"display mode {mode.value} not implemented"
    return True, ""


__all__ = ["available", "MODE", "NotchMode", "detect_mode"]
