"""Drive the user's real Chrome via a companion extension + native messaging.

Package layout (data dir alongside this module — NOT a Python package, so
auto-discovery still loads this file):

    orchestrator/tools/browse_chrome.py          # this tool
    orchestrator/tools/browse_chrome/
        native_host.py                           # Chrome native-messaging host
        extension/                               # MV3 unpacked extension

Protocol: tool <-> Unix socket (/tmp/aanya_browse_chrome.sock) <-> native
host <-> Chrome nativeMessaging <-> extension service worker / content script.
Messages are `{id, action, params}` with replies `{id, ok, result|error}`.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

from .base import Tool
from .registry import register

_SOCK_PATH = "/tmp/aanya_browse_chrome.sock"
_HOST_NAME = "com.aanya.browse_chrome"
_DEFAULT_TIMEOUT = 30.0
_LONG_TIMEOUT = 60.0

_PKG_DIR = Path(__file__).resolve().parent / "browse_chrome"
_EXTENSION_DIR = _PKG_DIR / "extension"
_NATIVE_HOST_PATH = _PKG_DIR / "native_host.py"

# Chromium-family user-data dirs under ~/Library/Application Support.
# NativeMessagingHosts is created only when the browser's root dir exists —
# same set Claude Code's installer writes to (plus Opera GX, Chrome for
# Testing / headless). "Opera" is the historical short name; on macOS the
# real product dir is com.operasoftware.Opera.
_NMH_BROWSER_REL_PATHS: tuple[str, ...] = (
    "Google/Chrome",
    "Google/Chrome for Testing",
    "Google/Chrome-headless",
    "Chromium",
    "Opera",
    "com.operasoftware.Opera",
    "com.operasoftware.OperaGX",
    "Microsoft Edge",
    "BraveSoftware/Brave-Browser",
)
_APP_SUPPORT = Path.home() / "Library" / "Application Support"
# Back-compat aliases for older tests that patched Chrome-only paths.
_NMH_DIR = _APP_SUPPORT / "Google" / "Chrome" / "NativeMessagingHosts"
_NMH_MANIFEST = _NMH_DIR / f"{_HOST_NAME}.json"

# Actions the extension understands (comprehensive browser control surface).
_ACTIONS = (
    "verify_setup",
    "register_host",
    "launch_chrome",
    "open_tab",
    "navigate",
    "list_tabs",
    "switch_tab",
    "close_tab",
    "click",
    "type",
    "press_key",
    "extract_text",
    "get_html",
    "get_url",
    "get_title",
    "wait_for",
    "eval_js",
    "scroll",
    "scroll_to",
    "screenshot",
    "go_back",
    "reload",
    "disconnect",
    "ping",
)


# ---------------------------------------------------------------------------
# Chrome unpacked-extension ID (Chromium id_util::GenerateIdForPath)
# ---------------------------------------------------------------------------

def extension_id_for_path(path: str | Path) -> str:
    """Derive the Chrome ID for an unpacked extension from its absolute path.

    Chromium algorithm: SHA-256 the absolute path bytes, take the first 16
    bytes as 32 hex digits, map each hex digit 0-f onto a-p
    (`chr(int(d, 16) + ord('a'))`). On macOS/Linux the path is used as-is
    (Windows would uppercase the drive letter first — not needed here).
    """
    abs_path = str(Path(path).resolve())
    digest_hex = hashlib.sha256(abs_path.encode("utf-8")).hexdigest()
    return "".join(chr(int(c, 16) + ord("a")) for c in digest_hex[:32])


def extension_dir() -> Path:
    return _EXTENSION_DIR


def extension_id() -> str:
    return extension_id_for_path(_EXTENSION_DIR)


def connect_url() -> str:
    return f"chrome-extension://{extension_id()}/connect.html"


def build_host_manifest(
    host_path: Path | None = None,
    ext_id: str | None = None,
) -> dict:
    """Native-messaging host manifest dict (not yet written to disk)."""
    hp = Path(host_path) if host_path else _NATIVE_HOST_PATH
    eid = ext_id if ext_id is not None else extension_id()
    return {
        "name": _HOST_NAME,
        "description": "Aanya Chrome bridge native messaging host",
        "path": str(hp.resolve()),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{eid}/"],
    }


def discovered_browser_roots(
    app_support: Path | None = None,
) -> list[tuple[str, Path]]:
    """Return (label, user-data-root) for Chromium browsers that exist on disk.

    Only includes browsers whose Application Support directory is present —
    NativeMessagingHosts is created under those, never for missing browsers.
    """
    root = Path(app_support) if app_support is not None else _APP_SUPPORT
    found: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    for rel in _NMH_BROWSER_REL_PATHS:
        path = root / rel
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        if path.is_dir():
            seen.add(resolved)
            found.append((rel, path))
    return found


def native_messaging_manifest_path(browser_root: Path) -> Path:
    return Path(browser_root) / "NativeMessagingHosts" / f"{_HOST_NAME}.json"


def write_host_manifests(
    app_support: Path | None = None,
    host_path: Path | None = None,
    ext_id: str | None = None,
) -> list[dict]:
    """Write the identical host manifest into every discovered browser's NMH dir.

    Returns a list of {browser, path, written} dicts (one per discovered
    browser). Raises if no Chromium-family browser root exists at all.
    """
    browsers = discovered_browser_roots(app_support=app_support)
    if not browsers:
        raise FileNotFoundError(
            f"no Chromium-family browser directories under "
            f"{app_support or _APP_SUPPORT}"
        )
    manifest = build_host_manifest(host_path=host_path, ext_id=ext_id)
    body = json.dumps(manifest, indent=2) + "\n"
    results: list[dict] = []
    for label, browser_root in browsers:
        nmh_dir = browser_root / "NativeMessagingHosts"
        nmh_dir.mkdir(parents=True, exist_ok=True)
        dest = nmh_dir / f"{_HOST_NAME}.json"
        dest.write_text(body, encoding="utf-8")
        results.append(
            {
                "browser": label,
                "path": str(dest),
                "written": True,
            }
        )
    return results


def _manifest_matches(
    manifest_path: Path,
    *,
    want_host: Path | None = None,
    want_origin: str | None = None,
) -> tuple[bool, str]:
    """Return (ok, detail) for an on-disk host manifest."""
    if not manifest_path.is_file():
        return False, "missing"
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as e:
        return False, f"unreadable: {e}"
    host = want_host or _NATIVE_HOST_PATH
    origin = want_origin or f"chrome-extension://{extension_id()}/"
    path_ok = Path(data.get("path", "")).resolve() == host.resolve()
    origins = data.get("allowed_origins") or []
    origin_ok = origin in origins
    if path_ok and origin_ok:
        return True, "ok"
    parts = []
    if not path_ok:
        parts.append(f"path={data.get('path')!r}")
    if not origin_ok:
        parts.append(f"allowed_origins={origins!r}")
    return False, "mismatched: " + ", ".join(parts)


def _browsers_with_extension_loaded(
    app_support: Path | None = None,
) -> list[str]:
    """Best-effort: which browser profiles reference this unpacked extension.

    Reads each profile's Secure Preferences / Preferences for an extensions
    settings entry whose path points at our extension folder (or whose id /
    name matches). Chrome/Edge/Brave use extensions.settings; Opera GX uses
    extensions.opsettings. Never modifies profile data.
    """
    root = Path(app_support) if app_support is not None else _APP_SUPPORT
    ext_resolved = str(_EXTENSION_DIR.resolve())
    eid = extension_id()
    hits: list[str] = []
    for label, browser_root in discovered_browser_roots(app_support=root):
        found = False
        for pref_name in ("Secure Preferences", "Preferences"):
            for pref in browser_root.glob(f"*/{pref_name}"):
                try:
                    data = json.loads(pref.read_text(encoding="utf-8"))
                except Exception:
                    continue
                ext_block = data.get("extensions") or {}
                # Chromium: settings; Opera GX: opsettings
                for bucket_name in ("settings", "opsettings"):
                    settings = ext_block.get(bucket_name) or {}
                    if not isinstance(settings, dict):
                        continue
                    for key, entry in settings.items():
                        if not isinstance(entry, dict):
                            continue
                        path = str(entry.get("path") or "")
                        name = str(
                            (entry.get("manifest") or {}).get("name") or ""
                        )
                        if not (
                            key == eid
                            or "browse_chrome" in path
                            or path.rstrip("/") == ext_resolved.rstrip("/")
                            or name == "Aanya Bridge"
                        ):
                            continue
                        # Skip entries that are clearly disabled/removed.
                        # Chromium uses state==0; Opera may omit state.
                        state = entry.get("state")
                        if state is not None and state == 0:
                            continue
                        found = True
                        break
                    if found:
                        break
                if found:
                    break
            if found:
                break
        if found:
            hits.append(label)
    return hits


# ---------------------------------------------------------------------------
# Length-prefixed framing (shared with native_host — kept here for tests)
# ---------------------------------------------------------------------------

def encode_frame(message: dict) -> bytes:
    encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return struct.pack("<I", len(encoded)) + encoded


def decode_frame(data: bytes) -> tuple[dict, bytes]:
    """Decode one frame from a buffer; return (message, remainder)."""
    if len(data) < 4:
        raise ValueError("incomplete length prefix")
    (length,) = struct.unpack("<I", data[:4])
    if len(data) < 4 + length:
        raise ValueError("incomplete body")
    msg = json.loads(data[4 : 4 + length].decode("utf-8"))
    return msg, data[4 + length :]


# ---------------------------------------------------------------------------
# Socket bridge (tool-side listener the native host connects to)
# ---------------------------------------------------------------------------

class _Bridge:
    """Accepts native-host connections and multiplexes request/response by id."""

    def __init__(self, sock_path: str = _SOCK_PATH) -> None:
        self.sock_path = sock_path
        self._server: socket.socket | None = None
        self._clients: list[socket.socket] = []
        self._clients_lock = threading.Lock()
        self._pending: dict[int, threading.Event] = {}
        self._results: dict[int, dict] = {}
        self._pending_lock = threading.Lock()
        self._id = 0
        self._id_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._started = False
        self._start_lock = threading.Lock()

    def start(self) -> None:
        with self._start_lock:
            if self._started:
                return
            # If another process already has a live listener, leave it alone.
            if os.path.exists(self.sock_path):
                probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    probe.settimeout(0.3)
                    probe.connect(self.sock_path)
                except OSError:
                    # Stale socket file — safe to replace.
                    try:
                        os.unlink(self.sock_path)
                    except OSError:
                        pass
                else:
                    _log.warning(
                        "browse_chrome bridge: %s already has a live listener "
                        "in another process; not binding here",
                        self.sock_path,
                    )
                    return
                finally:
                    try:
                        probe.close()
                    except OSError:
                        pass
            try:
                srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                srv.bind(self.sock_path)
                srv.listen(8)
                srv.settimeout(0.5)
            except OSError as e:
                _log.warning(
                    "browse_chrome bridge: failed to bind %s: %s",
                    self.sock_path,
                    e,
                )
                return
            self._server = srv
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._serve, name="browse_chrome_bridge", daemon=True
            )
            self._thread.start()
            self._started = True

    def stop(self) -> None:
        with self._start_lock:
            self._stop.set()
            if self._server is not None:
                try:
                    self._server.close()
                except OSError:
                    pass
                self._server = None
            with self._clients_lock:
                for c in self._clients:
                    try:
                        c.close()
                    except OSError:
                        pass
                self._clients.clear()
            if self._thread is not None:
                self._thread.join(timeout=2.0)
                self._thread = None
            try:
                if os.path.exists(self.sock_path):
                    os.unlink(self.sock_path)
            except OSError:
                pass
            self._started = False

    def has_client(self) -> bool:
        with self._clients_lock:
            return bool(self._clients)

    def next_id(self) -> int:
        with self._id_lock:
            self._id += 1
            return self._id

    def _serve(self) -> None:
        assert self._server is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    break
                continue
            conn.settimeout(0.5)
            with self._clients_lock:
                self._clients.append(conn)
            t = threading.Thread(
                target=self._read_client, args=(conn,), daemon=True
            )
            t.start()

    def _read_client(self, conn: socket.socket) -> None:
        buf = b""
        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while True:
                    try:
                        msg, buf = decode_frame(buf)
                    except ValueError:
                        break
                    self._on_message(msg)
        finally:
            with self._clients_lock:
                if conn in self._clients:
                    self._clients.remove(conn)
            try:
                conn.close()
            except OSError:
                pass

    def _on_message(self, msg: dict) -> None:
        mid = msg.get("id")
        if mid is None:
            return
        with self._pending_lock:
            self._results[mid] = msg
            ev = self._pending.get(mid)
            if ev is not None:
                ev.set()

    def _broadcast(self, data: bytes) -> bool:
        with self._clients_lock:
            clients = list(self._clients)
        if not clients:
            return False
        alive = []
        sent = False
        for c in clients:
            try:
                c.sendall(data)
                alive.append(c)
                sent = True
            except OSError:
                try:
                    c.close()
                except OSError:
                    pass
        with self._clients_lock:
            self._clients = [c for c in self._clients if c in alive]
        return sent

    def request(
        self,
        action: str,
        params: dict | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
        cancel_event: threading.Event | None = None,
    ) -> dict:
        self.start()
        # Give a freshly-spawned host a moment to reconnect after we started
        # listening (host retries every ~1s).
        deadline_connect = time.monotonic() + min(5.0, timeout)
        while not self.has_client() and time.monotonic() < deadline_connect:
            if cancel_event is not None and cancel_event.is_set():
                return {"ok": False, "error": "(cancelled)"}
            time.sleep(0.1)
        if not self.has_client():
            return {
                "ok": False,
                "error": (
                    "extension not connected: the Aanya Bridge extension is not "
                    "talking to the native host. Load the unpacked extension "
                    f"from {_EXTENSION_DIR} (chrome://extensions → Developer "
                    "mode → Load unpacked), then open the Connect popup or "
                    f"{connect_url()}. If Chrome is not running, call "
                    "action=launch_chrome first."
                ),
            }

        mid = self.next_id()
        payload = {"id": mid, "action": action, "params": params or {}}
        ev = threading.Event()
        with self._pending_lock:
            self._pending[mid] = ev
            self._results.pop(mid, None)

        if not self._broadcast(encode_frame(payload)):
            with self._pending_lock:
                self._pending.pop(mid, None)
            return {
                "ok": False,
                "error": "extension not connected: native host dropped mid-send",
            }

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                with self._pending_lock:
                    self._pending.pop(mid, None)
                    self._results.pop(mid, None)
                return {"ok": False, "error": "(cancelled)"}
            remaining = max(0.05, min(0.25, deadline - time.monotonic()))
            if ev.wait(timeout=remaining):
                with self._pending_lock:
                    self._pending.pop(mid, None)
                    return self._results.pop(mid, {"ok": False, "error": "missing result"})
        with self._pending_lock:
            self._pending.pop(mid, None)
            self._results.pop(mid, None)
        return {
            "ok": False,
            "error": f"timed out after {timeout:.0f}s waiting for action={action!r}",
        }


_bridge = _Bridge()
try:
    _bridge.start()
except Exception as e:  # noqa: BLE001 — import must never crash
    _log.warning("browse_chrome bridge failed to start at import: %s", e)


def _get_bridge() -> _Bridge:
    return _bridge


def _set_bridge_for_tests(bridge: _Bridge | None) -> None:
    """Test hook: replace the process-wide bridge (or restore with None)."""
    global _bridge
    if bridge is None:
        _bridge = _Bridge()
    else:
        _bridge = bridge


# ---------------------------------------------------------------------------
# Local helpers
# ---------------------------------------------------------------------------

def _chrome_running() -> bool:
    try:
        r = subprocess.run(
            ["pgrep", "-x", "Google Chrome"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return r.returncode == 0 and bool(r.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        return False


def _format_result(resp: dict) -> str:
    if resp.get("error") == "(cancelled)":
        return "(cancelled)"
    if not resp.get("ok", False):
        err = resp.get("error") or "unknown error"
        return f"error: {err}"
    result = resp.get("result", {})
    if isinstance(result, (dict, list)):
        return json.dumps(result, ensure_ascii=False, indent=2)
    return str(result)


def _require(value: Any, name: str) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return f"error: {name} is required"
    return None


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def _verify_setup() -> str:
    lines: list[str] = ["Aanya Bridge setup report", ""]
    ok = True

    # Extension folder
    if _EXTENSION_DIR.is_dir() and (_EXTENSION_DIR / "manifest.json").is_file():
        lines.append(f"[ok] extension folder: {_EXTENSION_DIR}")
        lines.append(f"     unpacked extension id: {extension_id()}")
        lines.append(f"     connect URL: {connect_url()}")
    else:
        ok = False
        lines.append(f"[MISSING] extension folder: {_EXTENSION_DIR}")

    # native_host.py
    if _NATIVE_HOST_PATH.is_file():
        executable = os.access(_NATIVE_HOST_PATH, os.X_OK)
        lines.append(
            f"[{'ok' if executable else 'WARN'}] native host: {_NATIVE_HOST_PATH}"
            + ("" if executable else " (not executable — run chmod +x)")
        )
        if not executable:
            ok = False
    else:
        ok = False
        lines.append(f"[MISSING] native host: {_NATIVE_HOST_PATH}")

    # Host manifests — one per Chromium-family browser that exists on disk
    browsers = discovered_browser_roots()
    want_origin = f"chrome-extension://{extension_id()}/"
    if not browsers:
        ok = False
        lines.append(
            f"[MISSING] no Chromium-family browser under {_APP_SUPPORT}"
        )
    else:
        lines.append("native-host manifests (per browser):")
        any_good = False
        any_bad = False
        for label, browser_root in browsers:
            dest = native_messaging_manifest_path(browser_root)
            match_ok, detail = _manifest_matches(
                dest, want_host=_NATIVE_HOST_PATH, want_origin=want_origin
            )
            if match_ok:
                any_good = True
                lines.append(f"  [ok] {label}: {dest}")
            else:
                any_bad = True
                tag = "MISSING" if detail == "missing" else "BAD"
                lines.append(f"  [{tag}] {label}: {dest}")
                if detail != "missing":
                    lines.append(f"         {detail}")
        if any_bad:
            ok = False
            lines.append("  Fix: call action=register_host (writes every browser above)")
        if not any_good and not any_bad:
            ok = False

    # Which browsers actually have the unpacked extension loaded
    loaded = _browsers_with_extension_loaded()
    if loaded:
        lines.append(
            "[ok] extension loaded in: " + ", ".join(loaded)
        )
    else:
        lines.append(
            "[WARN] extension not detected in any browser profile "
            "(Load unpacked from the extension folder, then reconnect)"
        )

    # Chrome process — informational only; the extension may live in Opera GX /
    # Edge / Brave / etc., so Chrome-not-running is not a hard failure.
    chrome = _chrome_running()
    lines.append(
        f"[info] Google Chrome running: {chrome}"
        + (
            ""
            if chrome
            else " (not required if the extension is in another Chromium browser)"
        )
    )

    # Live ping
    connected = False
    ping_detail = ""
    try:
        _get_bridge().start()
        # Brief wait for an already-running host to attach.
        for _ in range(20):
            if _get_bridge().has_client():
                break
            time.sleep(0.1)
        if _get_bridge().has_client():
            resp = _get_bridge().request("ping", {}, timeout=3.0)
            if resp.get("ok"):
                connected = True
                ping_detail = json.dumps(resp.get("result"))
            else:
                ping_detail = str(resp.get("error"))
        else:
            ping_detail = "no native-host client on the socket yet"
    except Exception as e:
        ping_detail = str(e)

    lines.append(f"[{'ok' if connected else 'MISSING'}] extension connected: {connected}")
    if ping_detail:
        lines.append(f"     detail: {ping_detail}")

    if not connected:
        ok = False
        lines.append("")
        lines.append("ONE-TIME SETUP — load the unpacked extension:")
        target = loaded[0] if loaded else "your Chromium browser (Chrome / Opera GX / Edge / Brave / …)"
        lines.append(f"  1. Open the extensions page in {target}")
        lines.append("     (chrome://extensions, opera://extensions, edge://extensions, …)")
        lines.append("  2. Enable 'Developer mode' (top-right toggle)")
        lines.append("  3. Click 'Load unpacked'")
        lines.append(f"  4. Select this folder: {_EXTENSION_DIR}")
        lines.append("  5. The connect page should open and auto-close; if not,")
        lines.append(f"     open {connect_url()} or click Connect in the extension popup.")
        lines.append("  6. Re-run action=verify_setup to confirm.")
        lines.append(
            "  Note: after register_host, reload the extension (or restart the "
            "browser) so it re-reads the native-messaging host manifest."
        )

    lines.append("")
    lines.append("OVERALL: " + ("ready" if ok and connected else "not ready"))
    return "\n".join(lines)


def _register_host() -> str:
    try:
        if not _NATIVE_HOST_PATH.is_file():
            return f"error: native host missing: {_NATIVE_HOST_PATH}"
        # Ensure executable bit (browsers require an executable path).
        mode = _NATIVE_HOST_PATH.stat().st_mode
        os.chmod(_NATIVE_HOST_PATH, mode | 0o111)
        manifest = build_host_manifest()
        written = write_host_manifests()
        return json.dumps(
            {
                "registered": True,
                "manifests": written,
                "manifest_path": written[0]["path"] if written else None,
                "browsers": [w["browser"] for w in written],
                "host_path": manifest["path"],
                "extension_id": extension_id(),
                "allowed_origins": manifest["allowed_origins"],
                "connect_url": connect_url(),
            },
            indent=2,
        )
    except Exception as e:
        return f"error: register_host failed: {e}"


def _launch_chrome() -> str:
    if _chrome_running():
        return json.dumps({"already_running": True})
    try:
        subprocess.run(
            ["open", "-a", "Google Chrome"],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        # Brief settle so callers can immediately register/ping.
        for _ in range(20):
            if _chrome_running():
                break
            time.sleep(0.25)
        return json.dumps({"launched": True, "running": _chrome_running()})
    except Exception as e:
        return f"error: launch_chrome failed: {e}"


def _remote(
    action: str,
    params: dict | None = None,
    timeout: float = _DEFAULT_TIMEOUT,
    cancel_event: threading.Event | None = None,
) -> str:
    try:
        resp = _get_bridge().request(
            action, params or {}, timeout=timeout, cancel_event=cancel_event
        )
        return _format_result(resp)
    except Exception as e:
        return f"error: {e}"


def _screenshot(
    path: str | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    resp = _get_bridge().request(
        "screenshot", {}, timeout=_LONG_TIMEOUT, cancel_event=cancel_event
    )
    if resp.get("error") == "(cancelled)":
        return "(cancelled)"
    if not resp.get("ok"):
        return f"error: {resp.get('error') or 'screenshot failed'}"
    result = resp.get("result") or {}
    b64 = result.get("png_base64") or ""
    saved = None
    if path:
        try:
            p = Path(path).expanduser()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(base64.b64decode(b64))
            saved = str(p.resolve())
        except Exception as e:
            return f"error: screenshot captured but failed to save: {e}"
    out = {"mime": "image/png", "png_base64": b64, "bytes": len(base64.b64decode(b64)) if b64 else 0}
    if saved:
        out["saved_to"] = saved
    return json.dumps(out, indent=2)


def _disconnect() -> str:
    try:
        _get_bridge().stop()
        return json.dumps({"disconnected": True})
    except Exception as e:
        return f"error: disconnect failed: {e}"


# ---------------------------------------------------------------------------
# Public handler
# ---------------------------------------------------------------------------

def _browse_chrome(
    action: str,
    url: str | None = None,
    selector: str | None = None,
    text: str | None = None,
    index: int | None = None,
    url_substring: str | None = None,
    key: str | None = None,
    code: str | None = None,
    direction: str | None = None,
    amount: int | None = None,
    timeout_seconds: float | None = None,
    path: str | None = None,
    options: dict | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    """Dispatch a browse_chrome action. Always returns a string."""
    try:
        action = (action or "").strip()
        if action not in _ACTIONS:
            return (
                f"error: unknown action {action!r}. "
                f"Valid actions: {', '.join(_ACTIONS)}"
            )

        if action == "verify_setup":
            return _verify_setup()
        if action == "register_host":
            return _register_host()
        if action == "launch_chrome":
            return _launch_chrome()
        if action == "disconnect":
            return _disconnect()

        # Remote actions (need the extension).
        if action == "open_tab":
            err = _require(url, "url")
            if err:
                return err
            return _remote(
                "open_tab",
                {"url": url, "timeout_seconds": timeout_seconds or 30},
                timeout=float(timeout_seconds or 30) + 5,
                cancel_event=cancel_event,
            )
        if action == "navigate":
            err = _require(url, "url")
            if err:
                return err
            return _remote(
                "navigate",
                {"url": url, "timeout_seconds": timeout_seconds or 30},
                timeout=float(timeout_seconds or 30) + 5,
                cancel_event=cancel_event,
            )
        if action == "list_tabs":
            return _remote("list_tabs", cancel_event=cancel_event)
        if action == "switch_tab":
            params: dict[str, Any] = {}
            if index is not None:
                params["index"] = int(index)
            if url_substring:
                params["url_substring"] = url_substring
            if "index" not in params and "url_substring" not in params:
                return "error: switch_tab requires index or url_substring"
            return _remote("switch_tab", params, cancel_event=cancel_event)
        if action == "close_tab":
            if index is None:
                return "error: close_tab requires index"
            return _remote(
                "close_tab", {"index": int(index)}, cancel_event=cancel_event
            )
        if action == "click":
            err = _require(selector, "selector")
            if err:
                return err
            return _remote(
                "click",
                {"selector": selector, "index": int(index or 0)},
                cancel_event=cancel_event,
            )
        if action == "type":
            err = _require(selector, "selector")
            if err:
                return err
            if text is None:
                return "error: text is required"
            return _remote(
                "type",
                {
                    "selector": selector,
                    "text": text,
                    "index": int(index or 0),
                    "options": options or {},
                },
                cancel_event=cancel_event,
            )
        if action == "press_key":
            err = _require(key, "key")
            if err:
                return err
            return _remote("press_key", {"key": key}, cancel_event=cancel_event)
        if action == "extract_text":
            params = {}
            if selector:
                params["selector"] = selector
                params["index"] = int(index or 0)
            return _remote("extract_text", params, cancel_event=cancel_event)
        if action == "get_html":
            params = {}
            if selector:
                params["selector"] = selector
                params["index"] = int(index or 0)
            return _remote("get_html", params, cancel_event=cancel_event)
        if action == "get_url":
            return _remote("get_url", cancel_event=cancel_event)
        if action == "get_title":
            return _remote("get_title", cancel_event=cancel_event)
        if action == "wait_for":
            err = _require(selector, "selector")
            if err:
                return err
            t = float(timeout_seconds if timeout_seconds is not None else 10)
            return _remote(
                "wait_for",
                {"selector": selector, "timeout_seconds": t},
                timeout=t + 5,
                cancel_event=cancel_event,
            )
        if action == "eval_js":
            err = _require(code, "code")
            if err:
                return err
            return _remote(
                "eval_js",
                {"code": code},
                timeout=_LONG_TIMEOUT,
                cancel_event=cancel_event,
            )
        if action == "scroll":
            return _remote(
                "scroll",
                {
                    "direction": (direction or "down"),
                    "amount": int(amount if amount is not None else 600),
                    **({"selector": selector, "index": int(index or 0)} if selector else {}),
                },
                cancel_event=cancel_event,
            )
        if action == "scroll_to":
            err = _require(selector, "selector")
            if err:
                return err
            return _remote(
                "scroll_to",
                {"selector": selector, "index": int(index or 0)},
                cancel_event=cancel_event,
            )
        if action == "screenshot":
            return _screenshot(path=path, cancel_event=cancel_event)
        if action == "go_back":
            return _remote("go_back", cancel_event=cancel_event)
        if action == "reload":
            return _remote(
                "reload",
                {"timeout_seconds": timeout_seconds or 30},
                timeout=float(timeout_seconds or 30) + 5,
                cancel_event=cancel_event,
            )
        if action == "ping":
            return _remote("ping", timeout=5.0, cancel_event=cancel_event)

        return f"error: action {action!r} not implemented"
    except Exception as e:
        return f"error: {e}"


register(
    Tool(
        name="browse_chrome",
        description=(
            "Drive the user's real, visible Chromium browser (Chrome, Opera GX, "
            "Edge, Brave, …) via a companion extension + native messaging "
            "(Claude-in-Chrome style): open tabs, navigate, click, type, extract "
            "text/HTML, take screenshots, run JavaScript — all in the user's real "
            "logged-in browser with their real cookies and fingerprint, visible on "
            "screen. Use for any request that needs actual web browsing in a real "
            "browser, acting on logged-in sites, or reading rendered pages that a "
            "plain HTTP fetch can't see. First-time setup: action=register_host "
            "(writes the native-messaging host manifest for every Chromium browser "
            "on this Mac) then action=verify_setup (the report tells the user how "
            "to Load unpacked the extension). Limitation: cross-origin iframes are "
            "best-effort only."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(_ACTIONS),
                    "description": (
                        "Operation to perform. Setup: verify_setup, register_host, "
                        "launch_chrome, disconnect, ping. Tabs: open_tab, navigate, "
                        "list_tabs, switch_tab, close_tab, go_back, reload. Page: "
                        "click, type, press_key, extract_text, get_html, get_url, "
                        "get_title, wait_for, eval_js, scroll, scroll_to, screenshot."
                    ),
                },
                "url": {
                    "type": "string",
                    "description": "URL for open_tab / navigate.",
                },
                "selector": {
                    "type": "string",
                    "description": "CSS selector for click/type/extract/wait/scroll_to/etc.",
                },
                "text": {
                    "type": "string",
                    "description": "Text to type (action=type).",
                },
                "index": {
                    "type": "integer",
                    "description": (
                        "Tab index (switch_tab/close_tab) or match index among "
                        "selector results (default 0)."
                    ),
                },
                "url_substring": {
                    "type": "string",
                    "description": "Substring of a tab URL for switch_tab.",
                },
                "key": {
                    "type": "string",
                    "description": "Key name for press_key (Enter, Tab, Escape, ArrowDown, …).",
                },
                "code": {
                    "type": "string",
                    "description": "JavaScript source for eval_js (must be JSON-serializable result).",
                },
                "direction": {
                    "type": "string",
                    "enum": ["down", "up"],
                    "description": "Scroll direction (default down).",
                },
                "amount": {
                    "type": "integer",
                    "description": "Scroll pixel amount (default 600).",
                },
                "timeout_seconds": {
                    "type": "number",
                    "description": "Timeout for wait_for / page-load waits (seconds).",
                },
                "path": {
                    "type": "string",
                    "description": "Optional filesystem path to also save a screenshot PNG.",
                },
                "options": {
                    "type": "object",
                    "description": (
                        "Options for type: {clear: bool (default true), "
                        "submit: bool (default false)}."
                    ),
                },
            },
            "required": ["action"],
        },
        handler=_browse_chrome,
        # Exclusive resource: one Chrome + one socket bridge.
        parallel_safe=False,
    )
)
