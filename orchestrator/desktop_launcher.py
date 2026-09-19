"""``aanya-desktop`` — start the backend and the Electron desktop app together,
and take both down together.

    aanya-desktop            # backend on 127.0.0.1:8010 + desktop app
    aanya-desktop --port 8010

Lifecycle, and the reason this exists: the app is only useful with a server
behind it, and two terminals plus a forgotten uvicorn is how stale
processes accumulate. So:

  1. If a healthy aanya server already answers on the port, it is REUSED
     (and left running at exit — we never kill what we did not start).
     Otherwise ``aanya-server`` (server.main: loads .env, starts the
     in-process scheduler thread) is started here, in its own process group.
  2. The desktop app (Electron) is started once the server answers /health.
  3. The launcher waits. When the app exits — window closed, ⌘Q, crash — the
     server we started is terminated (SIGTERM to its whole process group,
     SIGKILL after a grace period). If the server dies first, the app is
     closed the same way and the launcher exits non-zero.
  4. Ctrl+C / SIGTERM on the launcher tears both down identically.

Everything spawned is in a process group we own, so helper processes (the
Playwright MCP server the browser tools start, Electron's helpers) go with
their parent instead of becoming orphans.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DESKTOP_DIR = REPO / "desktop"
DEFAULT_PORT = 8010
HEALTH_TIMEOUT = 45.0     # seconds to wait for the backend to answer
GRACE = 8.0               # seconds between SIGTERM and SIGKILL


def _log(msg: str) -> None:
    print(f"[aanya-desktop] {msg}", file=sys.stderr, flush=True)


def _health(port: int, timeout: float = 1.5) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
            return body if body.get("status") == "ok" else None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _venv_bin(name: str) -> str:
    """Prefer the sibling of the running interpreter (the project venv)."""
    candidate = Path(sys.executable).with_name(name)
    return str(candidate) if candidate.exists() else name


def _electron_bin() -> Path:
    exe = DESKTOP_DIR / "node_modules" / ".bin" / "electron"
    if not exe.exists():
        raise SystemExit(
            f"Electron is not installed under {DESKTOP_DIR}/node_modules.\n"
            f"Run:  cd {DESKTOP_DIR} && npm install"
        )
    return exe


def _spawn(cmd: list[str], cwd: Path, env: dict) -> subprocess.Popen:
    # start_new_session → own process group, so killpg() reaches every helper.
    return subprocess.Popen(cmd, cwd=str(cwd), env=env, start_new_session=True)


def _terminate(proc: subprocess.Popen | None, label: str) -> None:
    """SIGTERM the whole group, wait, SIGKILL whatever is left."""
    if proc is None or proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
    except ProcessLookupError:
        return
    _log(f"stopping {label} (pid {proc.pid})")
    for sig, wait in ((signal.SIGTERM, GRACE), (signal.SIGKILL, 3.0)):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return
            time.sleep(0.1)
    _log(f"{label} did not exit after SIGKILL; giving up")


def _wait_for_health(port: int, server: subprocess.Popen) -> bool:
    deadline = time.monotonic() + HEALTH_TIMEOUT
    while time.monotonic() < deadline:
        if server.poll() is not None:
            return False
        if _health(port):
            return True
        time.sleep(0.4)
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="aanya-desktop", description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, default=int(os.environ.get("AANYA_DESKTOP_PORT", DEFAULT_PORT)))
    parser.add_argument("--no-reuse", action="store_true", help="fail instead of reusing an already-running server")
    args = parser.parse_args(argv)
    port = args.port

    env = dict(os.environ)
    env.setdefault("AANYA_PORT", str(port))
    env["AANYA_DESKTOP_QUIT_ON_CLOSE"] = "1"   # closing the window quits the app (see desktop/main.js)

    server: subprocess.Popen | None = None
    app: subprocess.Popen | None = None
    exit_code = 0
    stopping = False

    def shutdown(reason: str) -> None:
        nonlocal stopping
        if stopping:
            return
        stopping = True
        _log(reason)
        _terminate(app, "desktop app")
        _terminate(server, "backend")

    def on_signal(signum, _frame):
        shutdown(f"received {signal.Signals(signum).name}")
        raise SystemExit(130 if signum == signal.SIGINT else 143)

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    try:
        existing = _health(port)
        if existing and not args.no_reuse:
            _log(f"reusing the aanya server already on port {port} (commit {existing.get('commit', '?')}); it will be left running")
        elif existing:
            _log(f"port {port} is already serving aanya and --no-reuse was given")
            return 2
        else:
            # `aanya-server` (server.main), NOT bare uvicorn: main() loads .env,
            # checks the API token, and starts the in-process scheduler thread
            # that fires `schedules` rows. Bare `uvicorn orchestrator.server:app`
            # skips all three — schedules silently never fire.
            env["AANYA_HOST"] = "127.0.0.1"
            env["AANYA_PORT"] = str(port)
            cmd = [_venv_bin("aanya-server")]
            _log(f"starting backend (aanya-server, with scheduler) on 127.0.0.1:{port}")
            server = _spawn(cmd, REPO, env)
            if not _wait_for_health(port, server):
                shutdown("backend did not become healthy" if server.poll() is None else f"backend exited early (code {server.returncode})")
                return 1
            _log("backend is healthy")

        _log("starting desktop app")
        app = _spawn([str(_electron_bin()), "."], DESKTOP_DIR, env)

        # Wait for either side to go away.
        while True:
            if app.poll() is not None:
                code = app.returncode
                shutdown("desktop app closed" if code == 0 else f"desktop app exited with code {code}")
                exit_code = 0 if code == 0 else code
                break
            if server is not None and server.poll() is not None:
                shutdown(f"backend exited unexpectedly (code {server.returncode})")
                exit_code = 1
                break
            time.sleep(0.3)
    except SystemExit as exc:
        exit_code = int(exc.code or 0)
    finally:
        shutdown("cleaning up")
        _sweep_markers()
    return exit_code


def _sweep_markers() -> None:
    """Drop reload busy-markers whose owning pid is gone — the one kind of
    stale file a killed server can leave behind."""
    try:
        for marker in (Path.home() / ".aanya").glob("reload_busy.*.json"):
            pid_part = marker.name.split(".")[1]
            if not pid_part.isdigit():
                continue
            try:
                os.kill(int(pid_part), 0)
            except ProcessLookupError:
                marker.unlink(missing_ok=True)
            except PermissionError:
                pass
    except OSError:
        pass


if __name__ == "__main__":
    raise SystemExit(main())
