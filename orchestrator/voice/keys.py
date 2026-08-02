"""Best-effort ESC-key detection on the terminal, used to let the user discard
an in-flight response while aanya is processing a just-heard command.

POSIX-only (termios/tty — fine for macOS, this project's target). If stdin
isn't a real TTY (piped/non-interactive), this silently does nothing rather
than breaking voice mode — it's a convenience, not a requirement.
"""

import atexit
import select
import sys

try:
    import termios
    import tty
except ImportError:  # non-POSIX platform — feature simply unavailable
    termios = None
    tty = None

# The listener currently holding the terminal in cbreak mode, if any. Tracked at
# module level so the process can put the terminal back however it exits — in
# HUD mode the voice loop (and therefore the `with EscListener()` block) runs on
# a DAEMON thread, whose __exit__ never runs at shutdown. Without this, quitting
# would leave the shell with no echo and no line editing.
_active: "EscListener | None" = None


def restore_terminal() -> None:
    """Put the terminal back to normal. Idempotent and safe to call from a
    signal handler or atexit."""
    global _active
    listener, _active = _active, None
    if listener is not None:
        listener._restore()


atexit.register(restore_terminal)


class EscListener:
    """Puts stdin in cbreak mode (so a keypress is readable immediately,
    without waiting for Enter) for the lifetime of the `with` block, and
    restores the terminal's original settings on exit no matter what."""

    def __init__(self) -> None:
        self._enabled = bool(termios and tty and sys.stdin.isatty())
        self._old_settings = None

    def __enter__(self) -> "EscListener":
        global _active
        if self._enabled:
            try:
                self._old_settings = termios.tcgetattr(sys.stdin.fileno())
                tty.setcbreak(sys.stdin.fileno())
                _active = self
            except Exception:
                self._enabled = False
        return self

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _restore(self) -> None:
        """Undo cbreak mode. Idempotent — clearing _old_settings means a later
        call (atexit after __exit__, say) is a no-op rather than an error."""
        if self._old_settings is None:
            return
        settings, self._old_settings = self._old_settings, None
        try:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, settings)
        except Exception:
            pass

    def __exit__(self, *exc_info) -> None:
        global _active
        if _active is self:
            _active = None
        self._restore()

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
