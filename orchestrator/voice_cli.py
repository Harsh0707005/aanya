"""`aanya-voice` — the wake-word voice loop.

Runs in one of two shapes:

  * **HUD mode** (macOS + pyobjc, the default when available): AppKit owns the
    main thread and the voice loop runs on a background thread, because any
    on-screen UI *must* be driven from the main thread. A floating panel shows
    what aanya is hearing and thinking.
  * **Terminal-only**: the voice loop owns the main thread exactly as it always
    has. This is what runs on Linux, without the optional GUI dependency, or
    with AANYA_HUD=0.

Terminal output is identical in both — the HUD is an additional renderer
subscribed to the same event bus, never a replacement.
"""

import os
import sys
import threading

from dotenv import load_dotenv

from . import reload_session
from .voice.loop import run_forever


def _hud_wanted() -> bool:
    """Default on where it can work; AANYA_HUD=0 opts out."""
    return os.environ.get("AANYA_HUD", "").strip().lower() not in {"0", "false", "no", "off"}


def main() -> None:
    load_dotenv()
    # Must run before HUD/voice start: consumes AANYA_IS_RELOAD + snapshot on
    # an auto-reload, or discards leftovers on a cold/manual launch.
    restored = reload_session.begin_or_restore()
    if restored:
        n = len(restored.get("turns") or [])
        print(
            f"[voice] restored session after reload "
            f"({n} HUD turn{'s' if n != 1 else ''}).",
            file=sys.stderr,
            flush=True,
        )

    from .hud import available

    can_hud, reason = available()
    if not (_hud_wanted() and can_hud):
        if _hud_wanted() and reason:
            print(f"[voice] on-screen HUD unavailable ({reason}) — terminal only.",
                  file=sys.stderr, flush=True)
        run_forever()
        return

    from .hud import panel

    # The voice loop is a daemon thread so quitting tears everything down
    # together rather than leaving the mic loop orphaned.
    def _start_voice() -> None:
        threading.Thread(target=run_forever, daemon=True).start()

    print("[voice] on-screen HUD active (AANYA_HUD=0 for terminal only).",
          file=sys.stderr, flush=True)
    try:
        panel.run(on_ready=_start_voice, restored_snapshot=restored)
    except KeyboardInterrupt:
        print("[voice] stopping.", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
