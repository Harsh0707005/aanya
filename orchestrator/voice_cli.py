"""`aanya-voice` — the wake-word voice loop, in the terminal.

The on-screen surface for voice is the desktop app (its notch). This loop has
no window of its own; with AANYA_VOICE_RELAY=1 it publishes its events so the
desktop app's notch can show them.
"""

import os
import sys

from dotenv import load_dotenv

from . import reload_session
from .voice.loop import run_forever


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def main() -> None:
    load_dotenv()
    # Consumes AANYA_IS_RELOAD + snapshot on an auto-reload, or discards
    # leftovers on a cold/manual launch.
    if reload_session.begin_or_restore():
        print("[voice] restored session after reload.", file=sys.stderr, flush=True)

    if _env_truthy("AANYA_VOICE_RELAY"):
        try:
            from .voice import relay

            relay.serve()
            print("[voice] event relay listening.", file=sys.stderr, flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[voice] event relay failed to start: {exc}",
                  file=sys.stderr, flush=True)

    try:
        run_forever()
    except KeyboardInterrupt:
        print("[voice] stopping.", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
