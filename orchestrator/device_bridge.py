"""Local device bridge — makes this machine reachable from aanya-server.

When a thin client runs with AANYA_MODE=server, this module:

1. Serves a tiny HTTP API on 127.0.0.1 (random port) that can run shell commands.
2. Opens a reverse SSH tunnel so the remote server can reach that localhost port.
3. Registers + heartbeats with the server so the device_remote tool can find us.

Lifecycle is tied to the client process: start() on first ask(), stop() via
atexit / explicit stop(). AANYA_BRIDGE=0 disables everything.
"""

from __future__ import annotations

import atexit
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# Defaults (overridable via env — see .env.example).
_DEFAULT_RUN_TIMEOUT = 60
_DEFAULT_SERVER_BRIDGE_PORT = 43210
_DEFAULT_HEARTBEAT_SECONDS = 20
_DEFAULT_SSH_USER = "ubuntu"
_DEFAULT_SSH_KEY = "~/.ssh/aanya_bridge"
_TUNNEL_RETRY_SECONDS = 10
_TUNNEL_MAX_ATTEMPTS = 30
_DEVICE_ID_PATH = Path.home() / ".aanya" / "device_id"

_NO_DEVICE_MSG = (
    "No device is currently connected — the user is not running a local "
    "aanya client, so I can only operate on the server."
)

# Module state — one bridge per process.
_lock = threading.Lock()
_started = False
_http_server: ThreadingHTTPServer | None = None
_http_thread: threading.Thread | None = None
_local_port: int | None = None
_tunnel_proc: subprocess.Popen | None = None
_tunnel_thread: threading.Thread | None = None
_heartbeat_thread: threading.Thread | None = None
_stop_event = threading.Event()
_atexit_registered = False


def bridge_enabled() -> bool:
    return os.environ.get("AANYA_BRIDGE", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _api_token() -> str:
    return os.environ.get("AANYA_API_TOKEN", "").strip()


def _auth_ok(handler: BaseHTTPRequestHandler) -> bool:
    expected = _api_token()
    if not expected:
        return False
    header = handler.headers.get("Authorization", "") or ""
    if header.lower().startswith("bearer "):
        supplied = header[7:].strip()
    else:
        supplied = handler.headers.get("X-Aanya-Token", "").strip()
    if not supplied:
        return False
    return secrets.compare_digest(supplied, expected)


def _read_json(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    length = int(handler.headers.get("Content-Length", "0") or "0")
    raw = handler.rfile.read(length) if length > 0 else b"{}"
    try:
        data = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _send_json(handler: BaseHTTPRequestHandler, status: int, body: dict) -> None:
    payload = json.dumps(body).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)


def _run_command(command: str, timeout: int) -> dict[str, Any]:
    timed_out = False
    try:
        completed = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return {
            "stdout": completed.stdout or "",
            "stderr": completed.stderr or "",
            "exit_code": completed.returncode,
            "timed_out": False,
        }
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        return {
            "stdout": stdout,
            "stderr": stderr or f"timed out after {timeout}s",
            "exit_code": -1,
            "timed_out": timed_out,
        }


class _BridgeHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A003
        # Keep the client terminal clean — bridge is infrastructure.
        return

    def do_GET(self) -> None:  # noqa: N802
        if not _auth_ok(self):
            _send_json(self, 401, {"error": "invalid or missing token"})
            return
        if self.path.rstrip("/") == "/ping":
            _send_json(self, 200, {"ok": True})
            return
        _send_json(self, 404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not _auth_ok(self):
            _send_json(self, 401, {"error": "invalid or missing token"})
            return
        if self.path.rstrip("/") != "/run":
            _send_json(self, 404, {"error": "not found"})
            return
        body = _read_json(self)
        command = body.get("command")
        if not isinstance(command, str) or not command.strip():
            _send_json(self, 400, {"error": "command is required"})
            return
        timeout = body.get("timeout", _DEFAULT_RUN_TIMEOUT)
        try:
            timeout_i = int(timeout)
        except (TypeError, ValueError):
            timeout_i = _DEFAULT_RUN_TIMEOUT
        if timeout_i < 1:
            timeout_i = 1
        result = _run_command(command.strip(), timeout_i)
        _send_json(self, 200, result)


def _server_bridge_port() -> int:
    raw = os.environ.get("AANYA_BRIDGE_SERVER_PORT", "").strip()
    if not raw:
        return _DEFAULT_SERVER_BRIDGE_PORT
    try:
        return int(raw)
    except ValueError:
        return _DEFAULT_SERVER_BRIDGE_PORT


def _heartbeat_interval() -> float:
    raw = os.environ.get("AANYA_BRIDGE_HEARTBEAT", "").strip()
    if not raw:
        return float(_DEFAULT_HEARTBEAT_SECONDS)
    try:
        return max(5.0, float(raw))
    except ValueError:
        return float(_DEFAULT_HEARTBEAT_SECONDS)


def _ssh_user() -> str:
    return os.environ.get("AANYA_BRIDGE_SSH_USER", _DEFAULT_SSH_USER).strip() or _DEFAULT_SSH_USER


def _ssh_host() -> str:
    explicit = os.environ.get("AANYA_BRIDGE_SSH_HOST", "").strip()
    if explicit:
        return explicit
    # Default: hostname from AANYA_SERVER_URL.
    from .remote_client import _server_url

    parsed = urllib.parse.urlparse(_server_url())
    return parsed.hostname or ""


def _ssh_key() -> Path:
    raw = os.environ.get("AANYA_BRIDGE_SSH_KEY", _DEFAULT_SSH_KEY).strip() or _DEFAULT_SSH_KEY
    return Path(os.path.expanduser(raw))


def device_id() -> str:
    """Stable per-device id — persisted under ~/.aanya/device_id."""
    try:
        if _DEVICE_ID_PATH.is_file():
            existing = _DEVICE_ID_PATH.read_text(encoding="utf-8").strip()
            if existing:
                return existing
    except OSError:
        pass
    new_id = f"{socket.gethostname()}-{secrets.token_hex(4)}"
    try:
        _DEVICE_ID_PATH.parent.mkdir(parents=True, exist_ok=True)
        _DEVICE_ID_PATH.write_text(new_id + "\n", encoding="utf-8")
        try:
            _DEVICE_ID_PATH.chmod(0o600)
        except OSError:
            pass
    except OSError:
        # Fall back to hostname-only if we can't persist.
        return socket.gethostname() or "unknown-device"
    return new_id


def device_name() -> str:
    return socket.gethostname() or "device"


def _start_http_server() -> int:
    """Bind 127.0.0.1:0 and serve forever in a daemon thread. Returns local port."""
    global _http_server, _http_thread, _local_port
    server = ThreadingHTTPServer(("127.0.0.1", 0), _BridgeHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(
        target=server.serve_forever,
        name="aanya-device-bridge-http",
        daemon=True,
    )
    thread.start()
    _http_server = server
    _http_thread = thread
    _local_port = port
    return port


def _build_ssh_argv(local_port: int) -> list[str] | None:
    key = _ssh_key()
    if not key.is_file():
        print(
            f"[device-bridge] SSH key not found at {key} — tunnel skipped "
            "(set AANYA_BRIDGE_SSH_KEY or create the key)",
            file=sys.stderr,
            flush=True,
        )
        return None
    host = _ssh_host()
    if not host:
        print(
            "[device-bridge] no SSH host (set AANYA_BRIDGE_SSH_HOST or AANYA_SERVER_URL)",
            file=sys.stderr,
            flush=True,
        )
        return None
    remote_port = _server_bridge_port()
    user = _ssh_user()
    return [
        "ssh",
        "-N",
        "-T",
        "-R",
        f"{remote_port}:127.0.0.1:{local_port}",
        f"{user}@{host}",
        "-i",
        str(key),
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=3",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ForwardAgent=no",
    ]


def _tunnel_supervisor(local_port: int) -> None:
    """Keep a reverse SSH tunnel alive; retry with backoff if it dies."""
    global _tunnel_proc
    argv = _build_ssh_argv(local_port)
    if argv is None:
        return
    attempts = 0
    while not _stop_event.is_set() and attempts < _TUNNEL_MAX_ATTEMPTS:
        attempts += 1
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            print(f"[device-bridge] failed to spawn ssh: {exc}", file=sys.stderr, flush=True)
            if _stop_event.wait(_TUNNEL_RETRY_SECONDS):
                break
            continue
        with _lock:
            _tunnel_proc = proc
        # Wait until it exits or we are told to stop.
        while not _stop_event.is_set():
            try:
                proc.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                continue
        with _lock:
            if _tunnel_proc is proc:
                _tunnel_proc = None
        if _stop_event.is_set():
            break
        print(
            f"[device-bridge] SSH tunnel exited (attempt {attempts}/{_TUNNEL_MAX_ATTEMPTS}); "
            f"retrying in {_TUNNEL_RETRY_SECONDS}s",
            file=sys.stderr,
            flush=True,
        )
        if _stop_event.wait(_TUNNEL_RETRY_SECONDS):
            break


def _post_to_server(path: str, body: dict) -> tuple[int, dict | None]:
    """POST JSON to aanya-server. Reuses remote_client TLS pinning."""
    import requests

    from .remote_client import _server_url, _tls_verify, _token

    url = f"{_server_url()}{path}"
    headers = {
        "Authorization": f"Bearer {_token()}",
        "Content-Type": "application/json",
    }
    resp = requests.post(
        url,
        json=body,
        headers=headers,
        timeout=30,
        verify=_tls_verify(),
    )
    try:
        data = resp.json()
    except ValueError:
        data = None
    return resp.status_code, data if isinstance(data, dict) else None


def _register() -> bool:
    body = {
        "device_id": device_id(),
        "bridge_port": _server_bridge_port(),
        "name": device_name(),
    }
    try:
        status, _data = _post_to_server("/device/register", body)
        if status == 200:
            return True
        print(
            f"[device-bridge] register failed (HTTP {status})",
            file=sys.stderr,
            flush=True,
        )
    except Exception as exc:
        print(f"[device-bridge] register error: {exc}", file=sys.stderr, flush=True)
    return False


def _heartbeat_loop() -> None:
    interval = _heartbeat_interval()
    # First registration happens in start(); this loop keeps heartbeating.
    while not _stop_event.wait(interval):
        body = {
            "device_id": device_id(),
            "bridge_port": _server_bridge_port(),
            "name": device_name(),
        }
        try:
            status, _data = _post_to_server("/device/heartbeat", body)
            if status == 404:
                # Server restarted / forgot us — re-register.
                _register()
            elif status != 200:
                print(
                    f"[device-bridge] heartbeat failed (HTTP {status})",
                    file=sys.stderr,
                    flush=True,
                )
        except Exception as exc:
            print(f"[device-bridge] heartbeat error: {exc}", file=sys.stderr, flush=True)


def start(*, skip_tunnel: bool = False, skip_register: bool = False) -> int | None:
    """Start the local bridge (idempotent). Returns the local listen port, or None if disabled."""
    global _started, _tunnel_thread, _heartbeat_thread, _atexit_registered, _stop_event

    if not bridge_enabled():
        return None

    with _lock:
        if _started:
            return _local_port
        _stop_event = threading.Event()
        try:
            port = _start_http_server()
        except OSError as exc:
            print(f"[device-bridge] could not bind local HTTP: {exc}", file=sys.stderr, flush=True)
            return None
        _started = True

        if not skip_tunnel:
            t = threading.Thread(
                target=_tunnel_supervisor,
                args=(port,),
                name="aanya-device-bridge-tunnel",
                daemon=True,
            )
            t.start()
            _tunnel_thread = t

        if not skip_register:
            # Best-effort initial register; failures are retried by heartbeat.
            try:
                _register()
            except Exception as exc:
                print(f"[device-bridge] initial register failed: {exc}", file=sys.stderr, flush=True)
            hb = threading.Thread(
                target=_heartbeat_loop,
                name="aanya-device-bridge-heartbeat",
                daemon=True,
            )
            hb.start()
            _heartbeat_thread = hb

        if not _atexit_registered:
            atexit.register(stop)
            _atexit_registered = True

        print(
            f"[device-bridge] listening on 127.0.0.1:{port} "
            f"(server tunnel port {_server_bridge_port()})",
            file=sys.stderr,
            flush=True,
        )
        return port


def stop() -> None:
    """Tear down HTTP server + SSH tunnel. Safe to call multiple times."""
    global _started, _http_server, _http_thread, _local_port
    global _tunnel_proc, _tunnel_thread, _heartbeat_thread

    with _lock:
        if not _started and _http_server is None and _tunnel_proc is None:
            return
        _stop_event.set()
        proc = _tunnel_proc
        _tunnel_proc = None
        server = _http_server
        _http_server = None
        _http_thread = None
        _tunnel_thread = None
        _heartbeat_thread = None
        _local_port = None
        _started = False

    if proc is not None:
        try:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        except Exception:
            pass

    if server is not None:
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass


def local_port() -> int | None:
    return _local_port


def is_running() -> bool:
    return _started


def main() -> int:
    """`python -m orchestrator.device_bridge` — run the bridge standalone."""
    # Load .env if present (same as other entry points).
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass

    if not bridge_enabled():
        print("AANYA_BRIDGE=0 — bridge disabled.", file=sys.stderr)
        return 1

    # Standalone mode still needs server URL/token for register+heartbeat.
    port = start()
    if port is None:
        return 1
    print(f"device bridge running on 127.0.0.1:{port} (Ctrl+C to stop)", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("\nstopping…", flush=True)
    finally:
        stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
