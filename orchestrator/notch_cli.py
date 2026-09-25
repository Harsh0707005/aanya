"""`aanya-notch` — native macOS notch voice surface.

Two modes, structurally enforcing single-mic ownership:

  * **Owner** — acquired ``voice_mic.lock``; runs ``voice.loop.run_forever`` on
    a daemon thread and serves the event relay. Exactly one wake listener.
  * **Attach** — lock held elsewhere; opens NO audio device, connects to the
    owner's relay, re-publishes onto the local bus for the notch renderer.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading


def _truthy(val: str | None) -> bool:
    return (val or "").strip().lower() in {"1", "true", "yes", "on"}


def _print_status() -> int:
    from .hud.notch import available, geometry
    from .voice import mic_lock

    ok, reason = available()
    diag = geometry.diagnostics()
    own = mic_lock.owner()
    print(f"available: {ok}" + (f" ({reason})" if reason else ""))
    print(f"mode: {diag['mode']}" + (f" — {diag['mode_reason']}" if diag["mode_reason"] else ""))
    rect = diag["rect"]
    print(
        f"geometry: x0={rect['x0']} x1={rect['x1']} width={rect['width']} "
        f"band_h={rect['band_h']} center_x={rect['center_x']} screen_h={rect['screen_h']}"
    )
    for name, fr in diag["frames"].items():
        print(f"  frame.{name}: origin({fr['x']}, {fr['y']}) size({fr['w']}, {fr['h']})")
    if own:
        print(f"mic owner: {own.get('name')} pid {own.get('pid')}")
    else:
        print("mic owner: (none)")
    # Also dump probe JSON for evidence.
    print("diagnostics_json:")
    print(json.dumps({k: diag[k] for k in ("mode", "mode_reason", "rect", "frames", "measured_constants")}, indent=2))
    return 0


def _start_inject_socket() -> None:
    """Optional typed-command inject at ~/.aanya/notch_inject.sock.

    One JSON line per command: {"cmd":"typed","text":"say hello"} — drives the
    REAL keyboard_input / typed_commands path inside this process. Used for
    evidence drives when the wake-word speaker path is suppressed by AEC.
    """
    import socket
    from pathlib import Path

    path = Path.home() / ".aanya" / "notch_inject.sock"

    def _loop() -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                path.unlink()
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(path))
            os.chmod(str(path), 0o600)
            srv.listen(2)
            srv.settimeout(1.0)
        except Exception as exc:
            print(f"[notch] inject socket unavailable: {exc}", file=sys.stderr, flush=True)
            return
        print(f"[notch] inject socket at {path}", file=sys.stderr, flush=True)
        while True:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except Exception:
                continue
            try:
                data = b""
                while b"\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                line = data.split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                msg = json.loads(line)
                if msg.get("cmd") == "typed":
                    text = str(msg.get("text") or "").strip()
                    from .voice import audio

                    audio.keyboard_input.set()
                    # Give the loop a beat to leave listen_for_command, then submit.
                    def _submit():
                        import time

                        time.sleep(0.35)
                        audio.submit_typed_command(text)

                    threading.Thread(target=_submit, daemon=True).start()
                    conn.sendall(b'{"ok":true}\n')
                    print(f"[notch] inject typed: {text!r}", file=sys.stderr, flush=True)
                else:
                    conn.sendall(b'{"ok":false,"error":"unknown cmd"}\n')
            except Exception as exc:
                print(f"[notch] inject error: {exc}", file=sys.stderr, flush=True)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

    threading.Thread(target=_loop, name="notch-inject", daemon=True).start()


def main(argv: list[str] | None = None) -> None:
    from dotenv import load_dotenv

    load_dotenv()

    parser = argparse.ArgumentParser(prog="aanya-notch", description="Notch voice surface")
    parser.add_argument("--status", action="store_true", help="Print mode + geometry + mic owner and exit")
    parser.add_argument("--debug", action="store_true", help="Verbose notch state logging (AANYA_NOTCH_DEBUG=1)")
    parser.add_argument(
        "--voice",
        action="store_true",
        help="If display mode is stubbed, fall through to terminal-only voice",
    )
    parser.add_argument(
        "--inject",
        action="store_true",
        help="Listen on ~/.aanya/notch_inject.sock for typed-command injects",
    )
    args = parser.parse_args(argv)

    if args.debug:
        os.environ["AANYA_NOTCH_DEBUG"] = "1"

    if args.status:
        raise SystemExit(_print_status())

    from .hud.notch import available, geometry
    from .voice import mic_lock

    mode, reason = geometry.detect_mode()
    if mode != geometry.NotchMode.NOTCHED:
        print(
            f"[notch] detected mode={mode.value}. {reason or 'not implemented in this build.'}",
            file=sys.stderr,
            flush=True,
        )
        if args.voice:
            print("[notch] --voice: falling through to terminal-only voice loop.", file=sys.stderr, flush=True)
            from .voice.loop import run_forever

            run_forever()
            return
        raise SystemExit(2)

    ok, why = available()
    if not ok:
        print(f"[notch] unavailable: {why}", file=sys.stderr, flush=True)
        raise SystemExit(2)

    handle = mic_lock.acquire("notch")
    owner_mode = handle is not None

    if owner_mode:
        # OWNER: this process holds the mic and runs the real voice loop.
        # Defer importing wake/loop until we know we own the lock — attach mode
        # must never construct a detector.
        from .voice.loop import run_forever
        from .voice import relay
        from .voice.wake import create_detector

        # Probe which detector class would be used (same factory as the loop).
        # Close immediately — the loop creates its own instance.
        access_key = os.environ.get("PICOVOICE_ACCESS_KEY")
        probe = None
        det_name = "unknown"
        try:
            probe = create_detector(access_key)
            det_name = type(probe).__name__
        finally:
            if probe is not None:
                try:
                    probe.close()
                except Exception:
                    pass

        print(
            f"[notch] owner mode — wake detector: {det_name}, "
            f"mic held by pid {os.getpid()}",
            file=sys.stderr,
            flush=True,
        )
        relay.serve()
        if args.inject or _truthy(os.environ.get("AANYA_NOTCH_INJECT")):
            _start_inject_socket()

        def _start() -> None:
            delay = float(os.environ.get("AANYA_NOTCH_VOICE_DELAY", "0") or "0")

            def _go() -> None:
                if delay > 0:
                    import time as _t

                    _t.sleep(delay)
                threading.Thread(target=run_forever, daemon=True).start()

            if delay > 0:
                threading.Thread(target=_go, daemon=True).start()
            else:
                _go()

        from .hud.notch import app as notch_app

        try:
            notch_app.run(on_ready=_start)
        except KeyboardInterrupt:
            print("[notch] stopping.", file=sys.stderr, flush=True)
        finally:
            mic_lock.release(handle)
        return

    # ATTACH: another process owns the mic — open NO audio device.
    own = mic_lock.owner()
    own_desc = (
        f"{own.get('name')} pid {own.get('pid')}" if own else "unknown"
    )
    print(
        f"[notch] attach mode — microphone NOT opened (owner: {own_desc})",
        file=sys.stderr,
        flush=True,
    )
    print(
        "[notch] attach mode — wake detector: not constructed",
        file=sys.stderr,
        flush=True,
    )

    from .hud.notch import app as notch_app
    from .voice import relay

    def _start_attach() -> None:
        def _status(msg: str) -> None:
            print(f"[notch] relay: {msg}", file=sys.stderr, flush=True)

        threading.Thread(
            target=relay.attach_and_republish,
            kwargs={"on_status": _status},
            daemon=True,
        ).start()

    try:
        notch_app.run(on_ready=_start_attach)
    except KeyboardInterrupt:
        print("[notch] stopping.", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
