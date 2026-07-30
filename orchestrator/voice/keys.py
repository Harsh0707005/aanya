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

    def read_key(self, timeout: float = 0.05) -> str | None:
        """Non-blocking: the next waiting keypress, or None if none arrived
        within `timeout`. Consumes one character, so unrelated keypresses
        don't pile up in the buffer."""
        if not self._enabled:
            return None
        try:
            ready, _, _ = select.select([sys.stdin], [], [], timeout)
        except Exception:
            return None
        if not ready:
            return None
        try:
            return sys.stdin.read(1)
        except Exception:
            return None

    def esc_pressed(self, timeout: float = 0.05) -> bool:
        """Non-blocking: True if ESC was pressed since the last check."""
        return self.read_key(timeout) == "\x1b"


def is_enter(key: str | None) -> bool:
    """Whether a key read by read_key() is Enter/Return. In cbreak mode the
    Return key arrives as CR ("\\r"); "\\n" is accepted too so this holds
    regardless of terminal line-ending settings."""
    return key in ("\r", "\n")
