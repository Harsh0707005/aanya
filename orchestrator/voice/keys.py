"""Best-effort ESC-key detection on the terminal, used to let the user discard
an in-flight response while aanya is processing a just-heard command.

POSIX-only (termios/tty — fine for macOS, this project's target). If stdin
isn't a real TTY (piped/non-interactive), this silently does nothing rather
than breaking voice mode — it's a convenience, not a requirement.
"""

import select
import sys

try:
    import termios
    import tty
except ImportError:  # non-POSIX platform — feature simply unavailable
    termios = None
    tty = None


class EscListener:
    """Puts stdin in cbreak mode (so a keypress is readable immediately,
    without waiting for Enter) for the lifetime of the `with` block, and
    restores the terminal's original settings on exit no matter what."""

    def __init__(self) -> None:
        self._enabled = bool(termios and tty and sys.stdin.isatty())
        self._old_settings = None

    def __enter__(self) -> "EscListener":
        if self._enabled:
            try:
                self._old_settings = termios.tcgetattr(sys.stdin.fileno())
                tty.setcbreak(sys.stdin.fileno())
            except Exception:
                self._enabled = False
        return self

    @property
    def enabled(self) -> bool:
        return self._enabled

    def __exit__(self, *exc_info) -> None:
        if self._enabled and self._old_settings is not None:
            try:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._old_settings)
            except Exception:
                pass

    def esc_pressed(self, timeout: float = 0.05) -> bool:
        """Non-blocking: True if ESC was pressed since the last check. Drains
        one waiting character so unrelated keypresses don't pile up."""
        if not self._enabled:
            return False
        try:
            ready, _, _ = select.select([sys.stdin], [], [], timeout)
        except Exception:
            return False
        if not ready:
            return False
        try:
            ch = sys.stdin.read(1)
        except Exception:
            return False
        return ch == "\x1b"
