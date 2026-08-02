"""Optional floating on-screen HUD for voice mode (macOS, PyObjC).

Import-safe everywhere: `available()` reports whether this machine can actually
show it, so voice mode falls back to terminal-only on Linux (the server), or
when the optional GUI dependency isn't installed — without a try/except at
every call site.
"""

import sys


def available() -> tuple[bool, str]:
    """(can_show_hud, reason_if_not)."""
    if sys.platform != "darwin":
        return False, "not macOS"
    try:
        import AppKit  # noqa: F401
        from PyObjCTools import AppHelper  # noqa: F401
    except ImportError:
        return False, "pyobjc not installed — pip install -e '.[hud]'"
    return True, ""
