#!/usr/bin/env python3
"""Brief owner run to capture mic-lock + lsof evidence, then exit."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
os.chdir(_ROOT)

from dotenv import load_dotenv

load_dotenv(_ROOT / ".env")


def main() -> None:
    from orchestrator.hud.notch import app as notch_app
    from orchestrator.voice import mic_lock, relay
    from orchestrator.voice.loop import run_forever

    h = mic_lock.acquire("notch")
    if not h:
        print("FAILED lock", mic_lock.owner())
        sys.exit(1)
    pid = os.getpid()
    print(f"ACQUIRED pid={pid}", flush=True)
    relay.serve()

    def ready():
        threading.Thread(target=run_forever, daemon=True).start()

        def snap():
            time.sleep(2.5)
            lock_txt = Path.home().joinpath(".aanya/voice_mic.lock").read_text()
            out = subprocess.check_output(["lsof", "-p", str(pid)], text=True, stderr=subprocess.DEVNULL)
            audio = [
                ln
                for ln in out.splitlines()
                if any(
                    k in ln.lower()
                    for k in ("coreaudio", "applehda", "audiod", "iokit", "vdc", "microphone")
                )
            ]
            # Also look for device files
            dev = [ln for ln in out.splitlines() if "/dev/" in ln]
            lines = [
                f"owner_pid={pid}",
                f"lock={lock_txt.strip()}",
                f"lsof_audio_related_count={len(audio)}",
                *audio[:40],
                f"lsof_dev_count={len(dev)}",
                *dev[:20],
                "ps:",
                subprocess.check_output(["ps", "-p", str(pid), "-o", "pid=,command="], text=True),
            ]
            Path("/tmp/notch_mic_evidence.txt").write_text("\n".join(lines) + "\n")
            print("evidence written", flush=True)
            # Second process attach attempt
            r = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from orchestrator.voice import mic_lock; "
                    "h=mic_lock.acquire('notch2'); print('second_acquire', h); "
                    "print('owner', mic_lock.owner())",
                ],
                capture_output=True,
                text=True,
                cwd=str(_ROOT),
            )
            Path("/tmp/notch_mic_evidence.txt").write_text(
                Path("/tmp/notch_mic_evidence.txt").read_text()
                + "second_process:\n"
                + r.stdout
                + r.stderr
            )
            mic_lock.release(h)
            os._exit(0)

        threading.Thread(target=snap, daemon=True).start()

    notch_app.run(on_ready=ready)


if __name__ == "__main__":
    main()
