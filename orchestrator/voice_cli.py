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


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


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

    # Opt-in notch surface (AANYA_VOICE_SURFACE=notch). Absent => today's path.
    if os.environ.get("AANYA_VOICE_SURFACE", "").strip().lower() == "notch":
        try:
            from .hud.notch import available as notch_available

            can_notch, notch_reason = notch_available()
        except Exception as exc:  # noqa: BLE001
            can_notch, notch_reason = False, str(exc)
        if can_notch:
            from .hud.notch import app as notch_app

            if _env_truthy("AANYA_VOICE_RELAY"):
                try:
                    from .voice import relay

                    relay.serve()
                except Exception as exc:  # noqa: BLE001
                    print(f"[voice] event relay failed to start: {exc}",
                          file=sys.stderr, flush=True)

            def _start_voice_notch() -> None:
                threading.Thread(target=run_forever, daemon=True).start()

            print("[voice] notch surface active (AANYA_VOICE_SURFACE=notch).",
                  file=sys.stderr, flush=True)
            try:
                notch_app.run(on_ready=_start_voice_notch, restored_snapshot=restored)
            except KeyboardInterrupt:
                print("[voice] stopping.", file=sys.stderr, flush=True)
            return
        print(
            f"[voice] notch surface unavailable ({notch_reason}) — falling back.",
            file=sys.stderr,
            flush=True,
        )

    # Opt-in event relay for other surfaces watching aanya-voice.
    # Absent AANYA_VOICE_RELAY => bit-for-bit today's behaviour below.
    if _env_truthy("AANYA_VOICE_RELAY"):
        try:
            from .voice import relay

            relay.serve()
            print("[voice] event relay listening.", file=sys.stderr, flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[voice] event relay failed to start: {exc}",
                  file=sys.stderr, flush=True)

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
