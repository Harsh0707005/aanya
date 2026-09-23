"""Local device bridge — makes this machine reachable from aanya-server.

When a thin client runs with AANYA_MODE=server, this module:

1. Serves a tiny HTTP API on 127.0.0.1 (random port) that can run shell commands.
2. Opens a reverse SSH tunnel so the remote server can reach that localhost port.
3. Registers + heartbeats with the server so the device_remote tool can find us.

Lifecycle is tied to the client process: start() on first ask(), stop() via
atexit / explicit stop(). AANYA_BRIDGE=0 disables everything.

Security / liveness notes (deliberate, not accidental):

- Auth on inbound /run uses a bridge secret resolved once by `_bridge_secret()`
  (AANYA_BRIDGE_SECRET, falling back to AANYA_API_TOKEN for legacy setups).
  The SAME helper fills the register/heartbeat body — the two must never
  drift. The secret is never logged, not even truncated.
- Registration is gated on tunnel liveness. A dead tunnel must not keep
  heartbeating: otherwise the server routes at a loopback port nothing is
  listening on, and a second machine that fails to bind the same fixed
  remote port can still register and steal the first machine's routing.
- Reverse-forward ports are tried as a candidate list (base..base+9) so a
  collision with another device's tunnel is recoverable rather than fatal.
- Host-key checking uses a dedicated ~/.aanya/bridge_known_hosts file
  (never ~/.ssh/known_hosts) and NEVER StrictHostKeyChecking=no. Spot
  instance replacement rotates the host key under a stable EIP; see
  `_decide_host_key_action` for the rotate-vs-refuse tradeoff.
"""

from __future__ import annotations

import atexit
import json
import os
import re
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

from .bounded_subprocess import run_bounded

# Defaults (overridable via env — see .env.example).
_DEFAULT_RUN_TIMEOUT = 60
_DEFAULT_SERVER_BRIDGE_PORT = 43210
_DEFAULT_HEARTBEAT_SECONDS = 20
_DEFAULT_SSH_USER = "ubuntu"
_DEFAULT_SSH_KEY = "~/.ssh/aanya_bridge"
_CANDIDATE_PORT_COUNT = 10
# Grace window after spawning ssh before treating the reverse-forward as
# established. ExitOnForwardFailure means a collision exits quickly; a
# process still alive past this window owns the remote port. Injectable
# (module-level) so tests don't sleep a real 4s.
_TUNNEL_GRACE_SECONDS = 4.0
_TUNNEL_RETRY_SECONDS = 10
_TUNNEL_MAX_ATTEMPTS = 30
_DEVICE_ID_PATH = Path.home() / ".aanya" / "device_id"
_BRIDGE_KNOWN_HOSTS = Path.home() / ".aanya" / "bridge_known_hosts"

_FORWARD_FAIL_RE = re.compile(
    r"remote port forwarding failed|forwarding failed|Address already in use",
    re.IGNORECASE,
)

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
_tunnel_up = False
_active_remote_port: int | None = None
_atexit_registered = False
_unregister_attempted = False


def bridge_enabled() -> bool:
    return os.environ.get("AANYA_BRIDGE", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _bridge_secret() -> str:
    """Secret for inbound /run auth AND the register/heartbeat body.

    AANYA_BRIDGE_SECRET wins; falls back to AANYA_API_TOKEN so legacy
    single-user setups keep working unchanged. ONE helper — auth and the
    register body must never be able to drift. Never log the return value.
    """
    explicit = os.environ.get("AANYA_BRIDGE_SECRET", "").strip()
    if explicit:
        return explicit
    return os.environ.get("AANYA_API_TOKEN", "").strip()


def _auth_ok(handler: BaseHTTPRequestHandler) -> bool:
    expected = _bridge_secret()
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
    # run_bounded (not subprocess.run(timeout=)): a backgrounded child holding
    # the output pipes must not be able to outlive the timeout, and the whole
    # process group is killed rather than just the shell.
    res = run_bounded(command, timeout=timeout, shell=True)
    if res.status == "timeout":
        return {
            "stdout": res.stdout,
            "stderr": res.stderr or f"timed out after {timeout}s",
            "exit_code": -1,
            "timed_out": True,
        }
    if res.status == "error":
        return {"stdout": "", "stderr": res.stderr, "exit_code": -1, "timed_out": False}
    return {
        "stdout": res.stdout,
        "stderr": res.stderr,
        "exit_code": res.returncode,
        "timed_out": False,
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
        n = int(raw)
    except ValueError:
        return _DEFAULT_SERVER_BRIDGE_PORT
    if not (1 <= n <= 65535):
        return _DEFAULT_SERVER_BRIDGE_PORT
    return n


def _candidate_remote_ports(base: int, count: int = _CANDIDATE_PORT_COUNT) -> list[int]:
    """Ordered reverse-forward candidates: base, base+1, … base+(count-1)."""
    start = int(base) if base else _DEFAULT_SERVER_BRIDGE_PORT
    n = max(1, int(count) if count else _CANDIDATE_PORT_COUNT)
    return [start + i for i in range(n)]


def _forward_failed(stderr_text: str) -> bool:
    """True when ssh stderr indicates the remote reverse-forward could not bind."""
    if not stderr_text:
        return False
    return bool(_FORWARD_FAIL_RE.search(stderr_text))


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


def _bridge_known_hosts_path() -> Path:
    return _BRIDGE_KNOWN_HOSTS


def _norm_fp(fp: str | None) -> str:
    """Normalise an ssh fingerprint to `SHA256:…` (or '' if empty)."""
    if fp is None:
        return ""
    s = str(fp).strip()
    if not s:
        return ""
    # ssh-keygen -lf prints "256 SHA256:xxx …" — accept bare or prefixed.
    m = re.search(r"SHA256:[A-Za-z0-9+/=]+", s)
    if m:
        return m.group(0)
    if re.fullmatch(r"[A-Za-z0-9+/=]+", s) and not s.startswith("SHA256:"):
        return f"SHA256:{s}"
    return s


def _truthy_env(raw: str | None) -> bool:
    s = (raw or "").strip().lower()
    return s in {"1", "true", "yes", "on"}


def _decide_host_key_action(
    pinned: str | None,
    existing: str | None,
    offered: str | None,
    strict: bool | str | None,
) -> tuple[str, str]:
    """Decide what to do when the offered SSH host key differs from what we have.

    aanya-server runs on an AWS SPOT instance: when AWS replaces it the SSH
    host key changes while the Elastic IP stays the same.
    `StrictHostKeyChecking=accept-new` is NOT enough (it only accepts a host
    with NO existing entry) — that's exactly why tunnels die with
    "REMOTE HOST IDENTIFICATION HAS CHANGED".

    Tradeoff, deliberate:
      - No pin + not strict → 'rotate' that ONE host's entry in our dedicated
        known_hosts (TOFU-with-rotation for the spot-replacement case). Both
        fingerprints are logged loudly so a real MITM still leaves an audit trail.
      - Pin set + offered matches pin → 'rotate' (expected, intentional).
      - Pin set + offered mismatches → 'refuse' (never auto-trust an arbitrary key).
      - strict=1 + changed → 'refuse'.
    Never returns an action that would disable host-key checking globally —
    we never pass StrictHostKeyChecking=no.

    Returns (action, reason) with action in {'ok','accept-new','rotate','refuse'}.
    """
    offered_n = _norm_fp(offered)
    existing_n = _norm_fp(existing)
    pinned_n = _norm_fp(pinned)
    is_strict = strict if isinstance(strict, bool) else _truthy_env(str(strict) if strict is not None else "")

    if not offered_n:
        return "refuse", "no offered host key fingerprint"
    if existing_n and offered_n == existing_n:
        return "ok", "offered matches existing entry"
    if not existing_n:
        return "accept-new", "no existing entry — trust on first use for this host"
    # existing is set and differs from offered from here on.
    if is_strict:
        return (
            "refuse",
            f"host key changed under AANYA_BRIDGE_SSH_STRICT=1 "
            f"(had {existing_n}, offered {offered_n})",
        )
    if pinned_n:
        if offered_n == pinned_n:
            return (
                "rotate",
                f"offered matches pinned fingerprint {pinned_n} — "
                "rotating dedicated known_hosts entry",
            )
        return (
            "refuse",
            f"pinned fingerprint mismatch (pinned {pinned_n}, offered {offered_n}, "
            f"had {existing_n}) — possible MITM; verify the host or update "
            "AANYA_BRIDGE_SSH_HOST_FINGERPRINT",
        )
    return (
        "rotate",
        f"host key changed with no pin (had {existing_n}, offered {offered_n}) — "
        "rotating dedicated known_hosts entry (spot replacement); set "
        "AANYA_BRIDGE_SSH_HOST_FINGERPRINT to pin",
    )


def _host_field_matches(host_field: str, host: str) -> bool:
    """Exact hostname match only — never a wildcard. known_hosts host field
    may be comma-separated names / [host]:port."""
    h = (host or "").strip()
    if not h:
        return False
    for part in (host_field or "").split(","):
        p = part.strip()
        if p.startswith("[") and "]" in p:
            p = p[1 : p.index("]")]
        # Drop :port if present.
        if ":" in p and not p.startswith(":"):
            # IPv6 in brackets already handled; bare host:port → take host.
            maybe_host, _, maybe_port = p.rpartition(":")
            if maybe_port.isdigit():
                p = maybe_host
        if p == h:
            return True
    return False


def _fingerprint_from_known_hosts_line(line: str) -> str:
    """Pipe one known_hosts / keyscan line through `ssh-keygen -lf -`."""
    try:
        proc = subprocess.run(
            ["ssh-keygen", "-lf", "-"],
            input=(line.rstrip("\n") + "\n").encode("utf-8"),
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    out = (proc.stdout or b"").decode("utf-8", errors="replace")
    return _norm_fp(out)


def _probe_host_fingerprint(host: str) -> str:
    """Read offered host-key fingerprint via ssh-keyscan + ssh-keygen -lf.
    Returns '' on any failure (caller decides refuse/skip)."""
    h = (host or "").strip()
    if not h:
        return ""
    try:
        scanned = subprocess.run(
            ["ssh-keyscan", "-T", "10", "-t", "ed25519,rsa,ecdsa", h],
            capture_output=True,
            timeout=12,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    text = (scanned.stdout or b"").decode("utf-8", errors="replace")
    lines = [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
    if not lines:
        return ""
    ed = next((ln for ln in lines if re.search(r"\sed25519\s", ln)), lines[0])
    return _fingerprint_from_known_hosts_line(ed)


def _existing_host_fingerprint(known_hosts: Path, host: str) -> str:
    """Fingerprint for `host` in the dedicated known_hosts file, if any."""
    h = (host or "").strip()
    if not h or not known_hosts.is_file():
        return ""
    try:
        raw = known_hosts.read_text(encoding="utf-8")
    except OSError:
        return ""
    matched: list[str] = []
    for ln in raw.splitlines():
        if not ln or ln.startswith("#"):
            continue
        host_field = ln.split()[0] if ln.split() else ""
        if _host_field_matches(host_field, h):
            matched.append(ln)
    if not matched:
        return ""
    ed = next((ln for ln in matched if re.search(r"\sed25519\s", ln)), matched[0])
    return _fingerprint_from_known_hosts_line(ed)


def _rewrite_host_known_hosts(known_hosts: Path, host: str) -> bool:
    """Rewrite ONLY this host's entries with freshly scanned keys.
    Never touches ~/.ssh/known_hosts."""
    h = (host or "").strip()
    if not h:
        return False
    try:
        known_hosts.parent.mkdir(parents=True, exist_ok=True)
        scanned = subprocess.run(
            ["ssh-keyscan", "-T", "10", "-t", "ed25519,rsa,ecdsa", h],
            capture_output=True,
            timeout=12,
            check=False,
        )
        new_lines = [
            ln
            for ln in (scanned.stdout or b"").decode("utf-8", errors="replace").splitlines()
            if ln and not ln.startswith("#")
        ]
        if not new_lines:
            return False
        existing = ""
        try:
            existing = known_hosts.read_text(encoding="utf-8")
        except OSError:
            existing = ""
        kept: list[str] = []
        for ln in existing.splitlines():
            if not ln or ln.startswith("#"):
                if ln:
                    kept.append(ln)
                continue
            host_field = ln.split()[0] if ln.split() else ""
            if not _host_field_matches(host_field, h):
                kept.append(ln)
        out = "\n".join(kept + new_lines) + "\n"
        known_hosts.write_text(out, encoding="utf-8")
        try:
            known_hosts.chmod(0o600)
        except OSError:
            pass
        return True
    except OSError:
        return False


def _ensure_host_key(host: str) -> Path | None:
    """Probe / decide / maybe rewrite. Returns known_hosts path, or None to
    skip the tunnel (refuse / unusable environment). Never raises."""
    known_hosts = _bridge_known_hosts_path()
    try:
        known_hosts.parent.mkdir(parents=True, exist_ok=True)
        if not known_hosts.exists():
            known_hosts.write_text("", encoding="utf-8")
            try:
                known_hosts.chmod(0o600)
            except OSError:
                pass
    except OSError as exc:
        print(
            f"[device-bridge] cannot write {known_hosts.parent}: {exc} — tunnel skipped",
            file=sys.stderr,
            flush=True,
        )
        return None

    offered = _probe_host_fingerprint(host)
    if not offered:
        print(
            f"[device-bridge] could not probe SSH host key for {host} "
            "(ssh-keyscan/ssh missing or host unreachable) — tunnel skipped",
            file=sys.stderr,
            flush=True,
        )
        return None

    existing = _existing_host_fingerprint(known_hosts, host)
    pinned = os.environ.get("AANYA_BRIDGE_SSH_HOST_FINGERPRINT", "").strip()
    strict = os.environ.get("AANYA_BRIDGE_SSH_STRICT", "")
    action, reason = _decide_host_key_action(pinned, existing, offered, strict)

    if action == "refuse":
        print(
            f"[device-bridge] HOST KEY REFUSED for {host}: {reason}\n"
            f"  existing={existing or '(none)'}  offered={offered}  "
            f"pinned={pinned or '(none)'}\n"
            "  Verify the host (spot replacement?) then either set "
            "AANYA_BRIDGE_SSH_HOST_FINGERPRINT=SHA256:… to the expected "
            "fingerprint (obtain with: ssh-keyscan -t ed25519 HOST | "
            "ssh-keygen -lf -) or remove the host's lines from "
            f"{known_hosts} after confirming the new key is genuine.",
            file=sys.stderr,
            flush=True,
        )
        return None

    if action in {"accept-new", "rotate"}:
        if action == "rotate":
            print(
                f"[device-bridge] HOST KEY ROTATION for {host}: {reason}",
                file=sys.stderr,
                flush=True,
            )
        else:
            print(
                f"[device-bridge] accepting new host key for {host}",
                file=sys.stderr,
                flush=True,
            )
        if not _rewrite_host_known_hosts(known_hosts, host):
            print(
                f"[device-bridge] failed to update {known_hosts} — tunnel skipped",
                file=sys.stderr,
                flush=True,
            )
            return None

    return known_hosts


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


def _build_ssh_argv(
    local_port: int,
    remote_port: int,
    known_hosts_path: Path,
) -> list[str] | None:
    """Build the ssh argv for one reverse-forward candidate.

    Uses a dedicated UserKnownHostsFile under ~/.aanya — NEVER the user's
    ~/.ssh/known_hosts, and NEVER StrictHostKeyChecking=no (host-key
    checking stays on; accept-new only covers first-use after we have
    already written the entry ourselves when rotating).
    """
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
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=3",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ForwardAgent=no",
        "-o",
        f"UserKnownHostsFile={known_hosts_path}",
        "-o",
        "StrictHostKeyChecking=accept-new",
    ]


def _drain_stderr(proc: subprocess.Popen) -> str:
    if proc.stderr is None:
        return ""
    try:
        data = proc.stderr.read()
    except Exception:
        return ""
    if not data:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data)


def _wait_tunnel_grace(proc: subprocess.Popen) -> tuple[bool, str]:
    """Wait up to `_TUNNEL_GRACE_SECONDS` for the ssh process to stay alive.

    Returns (established, stderr_text). established=True only if the process
    is still running after the grace window (ExitOnForwardFailure means a
    collision exits quickly).
    """
    deadline = time.monotonic() + float(_TUNNEL_GRACE_SECONDS)
    while True:
        if _stop_event.is_set():
            return False, ""
        if proc.poll() is not None:
            return False, _drain_stderr(proc)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if _stop_event.wait(min(0.05, remaining)):
            return False, ""
    if proc.poll() is not None:
        return False, _drain_stderr(proc)
    return True, ""


def _mark_tunnel_down() -> None:
    global _tunnel_up, _active_remote_port, _tunnel_proc
    with _lock:
        _tunnel_up = False
        _active_remote_port = None
        if _tunnel_proc is not None and _tunnel_proc.poll() is not None:
            _tunnel_proc = None


def _mark_tunnel_up(proc: subprocess.Popen, remote_port: int) -> None:
    global _tunnel_up, _active_remote_port, _tunnel_proc
    with _lock:
        _tunnel_proc = proc
        _tunnel_up = True
        _active_remote_port = remote_port


def _register_body(bridge_port: int) -> dict[str, Any]:
    # Never log this dict — it contains bridge_secret.
    return {
        "device_id": device_id(),
        "bridge_port": int(bridge_port),
        "name": device_name(),
        "bridge_secret": _bridge_secret(),
        "platform": sys.platform,
    }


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


def _register(bridge_port: int | None = None) -> bool:
    port = bridge_port if bridge_port is not None else (
        _active_remote_port if _active_remote_port is not None else _server_bridge_port()
    )
    body = _register_body(port)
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


def _unregister_once() -> None:
    """Best-effort POST /device/unregister — at most once per start()/stop() cycle."""
    global _unregister_attempted
    with _lock:
        if _unregister_attempted:
            return
        _unregister_attempted = True
    try:
        _post_to_server("/device/unregister", {"device_id": device_id()})
    except Exception:
        pass


def _heartbeat_loop(*, require_tunnel: bool) -> None:
    """Heartbeat while the bridge is live.

    When require_tunnel is True (normal tunnel path), exit as soon as the
    tunnel drops so we stop advertising a dead forward. When False
    (skip_tunnel=True test/standalone path), keep heartbeating until stop.
    """
    interval = _heartbeat_interval()
    while not _stop_event.wait(interval):
        if require_tunnel and not _tunnel_up:
            return
        port = (
            _active_remote_port
            if _active_remote_port is not None
            else _server_bridge_port()
        )
        body = _register_body(port)
        try:
            status, _data = _post_to_server("/device/heartbeat", body)
            if status == 404:
                # Server restarted / forgot us — re-register.
                if require_tunnel and not _tunnel_up:
                    return
                _register(port)
            elif status != 200:
                print(
                    f"[device-bridge] heartbeat failed (HTTP {status})",
                    file=sys.stderr,
                    flush=True,
                )
        except Exception as exc:
            print(f"[device-bridge] heartbeat error: {exc}", file=sys.stderr, flush=True)


def _start_heartbeat_thread(*, require_tunnel: bool) -> None:
    global _heartbeat_thread
    # Replace any previous heartbeat thread (tunnel retry path).
    # Caller may already hold `_lock` (start's skip_tunnel path) — never
    # re-enter the lock here.
    hb = threading.Thread(
        target=_heartbeat_loop,
        kwargs={"require_tunnel": require_tunnel},
        name="aanya-device-bridge-heartbeat",
        daemon=True,
    )
    hb.start()
    _heartbeat_thread = hb


def _try_one_forward(
    local_port: int,
    remote_port: int,
    known_hosts_path: Path,
) -> tuple[str, subprocess.Popen | None, str]:
    """Spawn ssh for one candidate. Returns (outcome, proc, stderr).

    outcome is 'up' | 'collision' | 'failed' | 'stopped'.
    """
    argv = _build_ssh_argv(local_port, remote_port, known_hosts_path)
    if argv is None:
        return "failed", None, ""
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        print(f"[device-bridge] failed to spawn ssh: {exc}", file=sys.stderr, flush=True)
        return "failed", None, ""

    with _lock:
        global _tunnel_proc
        _tunnel_proc = proc

    established, stderr_text = _wait_tunnel_grace(proc)
    if _stop_event.is_set():
        try:
            proc.terminate()
        except Exception:
            pass
        return "stopped", proc, stderr_text

    if established:
        return "up", proc, ""

    # Exited within grace — collision or other failure.
    if not stderr_text:
        stderr_text = _drain_stderr(proc)
    if _forward_failed(stderr_text) or (proc.returncode not in (None, 0)):
        return "collision", proc, stderr_text
    return "failed", proc, stderr_text


def _establish_tunnel(local_port: int) -> subprocess.Popen | None:
    """Try candidate ports in order. Returns the live ssh Popen, or None."""
    global _active_remote_port, _tunnel_up, _tunnel_proc

    host = _ssh_host()
    if not host:
        print(
            "[device-bridge] no SSH host (set AANYA_BRIDGE_SSH_HOST or AANYA_SERVER_URL)",
            file=sys.stderr,
            flush=True,
        )
        return None

    key = _ssh_key()
    if not key.is_file():
        print(
            f"[device-bridge] SSH key not found at {key} — tunnel skipped "
            "(set AANYA_BRIDGE_SSH_KEY or create the key)",
            file=sys.stderr,
            flush=True,
        )
        return None

    known_hosts = _ensure_host_key(host)
    if known_hosts is None:
        return None

    ports = _candidate_remote_ports(_server_bridge_port())
    for i, candidate in enumerate(ports):
        if _stop_event.is_set():
            return None
        outcome, proc, stderr_text = _try_one_forward(local_port, candidate, known_hosts)
        if outcome == "up" and proc is not None:
            _mark_tunnel_up(proc, candidate)
            print(
                f"[device-bridge] reverse tunnel up "
                f"(remote {candidate} → 127.0.0.1:{local_port})",
                file=sys.stderr,
                flush=True,
            )
            return proc
        if outcome == "stopped":
            return None
        # Collision / early exit — try next candidate.
        next_port = ports[i + 1] if i + 1 < len(ports) else None
        if next_port is not None:
            print(
                f"[device-bridge] server bridge port {candidate} is already in use "
                f"by another device — trying {next_port}",
                file=sys.stderr,
                flush=True,
            )
        else:
            print(
                f"[device-bridge] server bridge port {candidate} failed"
                + (f" ({stderr_text.strip()[:200]})" if stderr_text.strip() else ""),
                file=sys.stderr,
                flush=True,
            )
        with _lock:
            if _tunnel_proc is proc:
                _tunnel_proc = None

    print(
        f"[device-bridge] all candidate bridge ports {ports[0]}–{ports[-1]} "
        "failed — not registering; will retry after backoff",
        file=sys.stderr,
        flush=True,
    )
    return None


def _tunnel_supervisor(local_port: int) -> None:
    """Own the tunnel lifecycle: establish → register → heartbeat → retry.

    start() must NOT register on its own when a tunnel is requested — only
    this supervisor registers, and only after the forward is confirmed up.
    When the tunnel dies, heartbeating stops so the server stops routing at
    a dead loopback port (and so a second machine cannot steal the first's
    registration while failing to bind the same remote port).
    """
    attempts = 0
    while not _stop_event.is_set() and attempts < _TUNNEL_MAX_ATTEMPTS:
        attempts += 1
        proc = _establish_tunnel(local_port)
        if proc is None:
            if _stop_event.is_set():
                break
            # All candidates failed (or host-key / key missing). Back off —
            # do NOT retry hot through the port list.
            if _stop_event.wait(_TUNNEL_RETRY_SECONDS):
                break
            continue

        # Tunnel confirmed — register, then heartbeat until it dies.
        if not _register(_active_remote_port or _server_bridge_port()):
            print(
                "[device-bridge] register failed after tunnel up; will keep heartbeating",
                file=sys.stderr,
                flush=True,
            )
        _start_heartbeat_thread(require_tunnel=True)

        # Wait until ssh exits or we are told to stop.
        while not _stop_event.is_set():
            try:
                proc.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                continue

        _mark_tunnel_down()
        # Heartbeat loop exits on its own once _tunnel_up is False; don't
        # join from here (daemon thread) — just clear the pointer.
        with _lock:
            global _heartbeat_thread
            _heartbeat_thread = None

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


def start(*, skip_tunnel: bool = False, skip_register: bool = False) -> int | None:
    """Start the local bridge (idempotent). Returns the local listen port, or None if disabled.

    When a tunnel is requested (skip_tunnel=False), registration is owned by
    `_tunnel_supervisor` and only happens after the reverse-forward is
    confirmed up. With skip_tunnel=True there is no tunnel to wait for, so
    register+heartbeat still run immediately when skip_register is False
    (the path the HTTP-only unit tests use).
    """
    global _started, _tunnel_thread, _heartbeat_thread, _atexit_registered
    global _stop_event, _unregister_attempted, _tunnel_up, _active_remote_port

    if not bridge_enabled():
        return None

    with _lock:
        if _started:
            return _local_port
        _stop_event = threading.Event()
        _unregister_attempted = False
        _tunnel_up = False
        _active_remote_port = None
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
        elif not skip_register:
            # No tunnel to wait for — register + heartbeat as before.
            _active_remote_port = _server_bridge_port()
            try:
                _register(_active_remote_port)
            except Exception as exc:
                print(
                    f"[device-bridge] initial register failed: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
            _start_heartbeat_thread(require_tunnel=False)

        if not _atexit_registered:
            atexit.register(stop)
            _atexit_registered = True

        print(
            f"[device-bridge] listening on 127.0.0.1:{port}"
            + (
                f" (server tunnel port {_server_bridge_port()}+)"
                if not skip_tunnel
                else ""
            ),
            file=sys.stderr,
            flush=True,
        )
        return port


def stop() -> None:
    """Tear down HTTP server + SSH tunnel. Safe to call multiple times."""
    global _started, _http_server, _http_thread, _local_port
    global _tunnel_proc, _tunnel_thread, _heartbeat_thread
    global _tunnel_up, _active_remote_port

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
        _tunnel_up = False
        _active_remote_port = None
        _started = False

    # Best-effort unregister so a clean quit disappears immediately instead
    # of waiting out the server's ~60s expiry. Failures ignored; at most once.
    _unregister_once()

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
