#!/usr/bin/env python3
"""Drive notch via REAL voice loop + typed commands; capture required shots."""

from __future__ import annotations
import faulthandler
faulthandler.enable()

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

SHOT_DIR = Path("/tmp/notch_shots")
SHOT_DIR.mkdir(parents=True, exist_ok=True)
RECT = "616,0,238,200"

os.environ["AANYA_NOTCH_DEBUG"] = "1"
os.environ.setdefault("AANYA_HUD", "0")


def shot(name: str) -> None:
    path = SHOT_DIR / name
    subprocess.run(["screencapture", "-x", "-R", RECT, str(path)], check=False)
    print(f"[drive] shot {path}", flush=True)


def main() -> int:
    from AppKit import NSApplication
    from PyObjCTools import AppHelper

    from orchestrator.hud.notch import app as notch_app
    from orchestrator.hud.notch import geometry, surface as surface_mod
    from orchestrator.voice import audio, events, mic_lock, relay
    from orchestrator.voice.loop import run_forever

    mode, reason = geometry.detect_mode()
    assert mode == geometry.NotchMode.NOTCHED, (mode, reason)

    handle = mic_lock.acquire("notch-drive")
    if not handle:
        print("[drive] mic lock busy:", mic_lock.owner(), file=sys.stderr)
        return 3
    print(f"[drive] owner mode pid={os.getpid()}", flush=True)
    relay.serve()

    phases: list[str] = []
    phase_event = threading.Event()
    lock = threading.Lock()

    def on_bus(kind, data):
        if kind == "state":
            with lock:
                phases.append(str(data.get("phase") or ""))
            phase_event.set()
            print(f"[drive] bus state={data.get('phase')}", flush=True)

    events.subscribe(on_bus)

    def wait_phase(name: str, timeout: float = 30.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            with lock:
                if name in phases:
                    return True
                # clear and wait for next
            phase_event.clear()
            phase_event.wait(timeout=0.4)
        with lock:
            return name in phases

    def driver():
        time.sleep(0.4)
        shot("01_idle.png")  # ordered out

        threading.Thread(target=run_forever, daemon=True).start()
        if not wait_phase("listening", 15):
            print("[drive] WARN: no listening yet", flush=True)
        time.sleep(0.45)  # let spring settle + paint
        # Push a few synthetic levels? NO — only real. During wake-listen there
        # are no level events; bars sit at floor. Try afplay wake for capturing.
        # Wake-via-speaker attempted separately; AEC often suppresses it.
        # Capture listening (wake-wait) then drive typed path.
        time.sleep(0.5)
        shot("02_listening.png")

        # Typed path — REAL keyboard_input → loop → processing/speaking
        print("[drive] typed: say hello in five words", flush=True)
        with lock:
            phases.clear()
        audio.keyboard_input.set()
        time.sleep(0.35)
        audio.submit_typed_command("say hello in five words")

        if wait_phase("processing", 20):
            time.sleep(0.35)
            shot("03_thinking.png")
        else:
            print("[drive] WARN: no processing", flush=True)
            shot("03_thinking.png")

        if wait_phase("speaking", 45):
            time.sleep(0.45)
            shot("04_speaking.png")
        else:
            print("[drive] WARN: no speaking", flush=True)
            shot("04_speaking.png")

        # Idle is published at end of speech, then listening almost immediately.
        # Capture collapse as soon as height settles / orderOut — poll briefly.
        if wait_phase("idle", 30):
            for _ in range(40):
                time.sleep(0.05)
                # surface collapses asynchronously on main thread
            shot("05_collapsed.png")
        else:
            time.sleep(1.0)
            shot("05_collapsed.png")

        print("[drive] DONE", flush=True)
        time.sleep(0.2)
        mic_lock.release(handle)
        os._exit(0)

    def on_ready():
        threading.Thread(target=driver, daemon=True).start()

    notch_app.run(on_ready=on_ready)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
