"""Hermetic tests for browse_chrome — framing, ID algorithm, manifest, bridge.

Full end-to-end (extension loaded in real Chrome) cannot be tested here; that
requires the user to Load unpacked once. verify_setup covers that path.
These tests never open Chrome and never touch the user's Chrome profile.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import os
import socket
import struct
import threading
import time
from pathlib import Path

import pytest

from orchestrator.tools import browse_chrome as bc
from orchestrator.tools.browse_chrome import _browse_chrome


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_EXT_DIR = Path(bc.__file__).resolve().parent / "browse_chrome" / "extension"
_HOST_PATH = Path(bc.__file__).resolve().parent / "browse_chrome" / "native_host.py"


def _load_native_host():
    spec = importlib.util.spec_from_file_location("aanya_native_host", _HOST_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _chrome_id(path: str) -> str:
    """Reference implementation of Chromium GenerateIdForPath (macOS/Linux)."""
    h = hashlib.sha256(path.encode("utf-8")).hexdigest()
    return "".join(chr(int(c, 16) + ord("a")) for c in h[:32])


class _FakeBridge:
    """In-process stand-in for the Unix-socket bridge.

    Maps action -> canned response so concrete requests can be exercised
    without Chrome or the extension.
    """

    def __init__(self, handlers: dict | None = None) -> None:
        self.handlers = handlers or {}
        self.calls: list[tuple[str, dict]] = []
        self._started = False

    def start(self) -> None:
        self._started = True

    def stop(self) -> None:
        self._started = False

    def has_client(self) -> bool:
        return True

    def request(
        self,
        action: str,
        params: dict | None = None,
        timeout: float = 30.0,
        cancel_event: threading.Event | None = None,
    ) -> dict:
        params = params or {}
        self.calls.append((action, params))
        if cancel_event is not None and cancel_event.is_set():
            return {"ok": False, "error": "(cancelled)"}
        handler = self.handlers.get(action)
        if handler is None:
            return {"ok": False, "error": f"no fake handler for {action}"}
        result = handler(params) if callable(handler) else handler
        if isinstance(result, dict) and "ok" in result:
            return result
        return {"ok": True, "result": result}


# ---------------------------------------------------------------------------
# Extension ID algorithm
# ---------------------------------------------------------------------------

def test_extension_id_matches_chromium_known_values():
    # Known vectors: SHA-256 of path → first 32 hex chars mapped 0-f → a-p.
    cases = {
        "/tmp/foo": "ocobnmncipokgebiaoemnifjlcjjmogh",
        "/Users/test/ext": "nhhkeceilldfjfnjddcpbhjnddodehhk",
    }
    for path, expected in cases.items():
        assert _chrome_id(path) == expected
        # Resolve may change /tmp on macOS (symlink to /private/tmp) — test
        # the raw algorithm helper against the absolute string the caller
        # would pass after resolve, by hashing the same string.
        # extension_id_for_path resolves; compare against resolved form.
        resolved = str(Path(path).resolve())
        assert bc.extension_id_for_path(path) == _chrome_id(resolved)


def test_extension_id_stable_for_real_extension_folder():
    eid = bc.extension_id()
    assert len(eid) == 32
    assert all("a" <= c <= "p" for c in eid)
    assert eid == _chrome_id(str(_EXT_DIR.resolve()))
    assert bc.connect_url().startswith(f"chrome-extension://{eid}/")


# ---------------------------------------------------------------------------
# Manifest / extension folder
# ---------------------------------------------------------------------------

def test_extension_manifest_is_valid_mv3():
    manifest_path = _EXT_DIR / "manifest.json"
    assert manifest_path.is_file()
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert data["manifest_version"] == 3
    assert data["name"] == "Aanya Bridge"
    for perm in ("nativeMessaging", "tabs", "scripting", "storage"):
        assert perm in data["permissions"]
    assert "<all_urls>" in data["host_permissions"]
    assert data["background"]["service_worker"] == "background.js"
    assert any(
        "content.js" in (cs.get("js") or []) for cs in data["content_scripts"]
    )
    # Required companion files exist
    for name in (
        "background.js",
        "content.js",
        "connect.html",
        "connect.js",
        "popup.html",
        "popup.js",
    ):
        assert (_EXT_DIR / name).is_file(), name


def test_build_host_manifest_correctness():
    eid = "abcdefghijklmnopabcdefghijklmnop"
    host = Path("/tmp/fake_native_host.py")
    m = bc.build_host_manifest(host_path=host, ext_id=eid)
    assert m["name"] == "com.aanya.browse_chrome"
    assert m["type"] == "stdio"
    assert m["path"] == str(host.resolve())
    assert m["allowed_origins"] == [f"chrome-extension://{eid}/"]


def test_native_host_is_executable_with_shebang():
    assert _HOST_PATH.is_file()
    assert os.access(_HOST_PATH, os.X_OK)
    first = _HOST_PATH.read_text(encoding="utf-8").splitlines()[0]
    assert first.startswith("#!")
    assert "python" in first


# ---------------------------------------------------------------------------
# Framing round-trip
# ---------------------------------------------------------------------------

def test_encode_decode_frame_roundtrip():
    msg = {"id": 7, "action": "ping", "params": {}}
    framed = bc.encode_frame(msg)
    assert framed[:4] == struct.pack("<I", len(framed) - 4)
    decoded, rest = bc.decode_frame(framed)
    assert decoded == msg
    assert rest == b""


def test_native_host_framing_parse_write_roundtrip():
    nh = _load_native_host()
    msg = {"id": 1, "ok": True, "result": {"pong": True}}
    buf_out = io.BytesIO()
    nh.write_message(buf_out, msg)
    raw = buf_out.getvalue()
    buf_in = io.BytesIO(raw)
    got = nh.read_message(buf_in)
    assert got == msg
    assert nh.read_message(buf_in) is None  # EOF


# ---------------------------------------------------------------------------
# Socket server accept / relay
# ---------------------------------------------------------------------------

def test_bridge_socket_accept_and_request_response():
    # AF_UNIX paths have a ~104-byte limit on macOS; pytest's tmp_path is often too long.
    sock_path = f"/tmp/aanya_bc_test_{os.getpid()}_{time.time_ns()}.sock"
    bridge = bc._Bridge(sock_path=sock_path)
    bridge.start()
    try:
        # Fake native host: connect, echo responses matching id.
        def fake_host():
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            for _ in range(50):
                try:
                    s.connect(sock_path)
                    break
                except OSError:
                    time.sleep(0.05)
            else:
                return
            buf = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
                while True:
                    try:
                        msg, buf = bc.decode_frame(buf)
                    except ValueError:
                        break
                    reply = {
                        "id": msg["id"],
                        "ok": True,
                        "result": {"echo_action": msg["action"], "params": msg.get("params")},
                    }
                    s.sendall(bc.encode_frame(reply))
            s.close()

        t = threading.Thread(target=fake_host, daemon=True)
        t.start()
        # Wait until client attached
        for _ in range(50):
            if bridge.has_client():
                break
            time.sleep(0.05)
        assert bridge.has_client()

        resp = bridge.request("ping", {"x": 1}, timeout=5.0)
        assert resp["ok"] is True
        assert resp["result"]["echo_action"] == "ping"
        assert resp["result"]["params"] == {"x": 1}
    finally:
        bridge.stop()


def test_native_host_relay_chrome_to_socket():
    """Feed a length-prefixed JSON into the host's stdin; expect it on the sock."""
    nh = _load_native_host()
    sock_path = f"/tmp/aanya_bc_relay_{os.getpid()}_{time.time_ns()}.sock"

    # Tool-side listener
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    srv.listen(1)
    srv.settimeout(5.0)

    stdin = io.BytesIO()
    stdout = io.BytesIO()
    msg = {"id": 42, "ok": True, "result": {"hello": "world"}}
    nh.write_message(stdin, msg)
    stdin.seek(0)

    stop = threading.Event()
    host_thread = threading.Thread(
        target=nh.relay,
        kwargs={
            "stdin_buffer": stdin,
            "stdout_buffer": stdout,
            "sock_path": sock_path,
            "stop_event": stop,
        },
        daemon=True,
    )
    host_thread.start()

    conn, _ = srv.accept()
    conn.settimeout(5.0)
    raw = b""
    while len(raw) < 4 or len(raw) < 4 + struct.unpack("<I", raw[:4])[0]:
        chunk = conn.recv(4096)
        assert chunk, "host closed before delivering message"
        raw += chunk
    got, _ = bc.decode_frame(raw)
    assert got == msg

    stop.set()
    conn.close()
    srv.close()
    host_thread.join(timeout=2.0)


# ---------------------------------------------------------------------------
# Handler: setup actions (no Chrome)
# ---------------------------------------------------------------------------

def test_verify_setup_mentions_load_unpacked():
    # Don't require the extension to be connected — just that the report is
    # actionable and names the real extension folder.
    out = _browse_chrome(action="verify_setup")
    assert "Aanya Bridge setup report" in out
    assert "Load unpacked" in out or "ready" in out.lower()
    assert str(_EXT_DIR) in out
    assert "chrome://extensions" in out or "OVERALL" in out


def test_register_host_writes_manifest(tmp_path, monkeypatch):
    # Redirect Application Support into a temp tree with a few fake browser
    # roots — never touch the user's real NativeMessagingHosts during tests.
    app = tmp_path / "Application Support"
    chrome = app / "Google" / "Chrome"
    opera_gx = app / "com.operasoftware.OperaGX"
    missing = app / "Opera"  # listed but absent — must NOT be created
    chrome.mkdir(parents=True)
    opera_gx.mkdir(parents=True)

    monkeypatch.setattr(bc, "_APP_SUPPORT", app)
    # Legacy aliases (still used by older call sites / docs).
    monkeypatch.setattr(
        bc, "_NMH_DIR", chrome / "NativeMessagingHosts"
    )
    monkeypatch.setattr(
        bc,
        "_NMH_MANIFEST",
        chrome / "NativeMessagingHosts" / "com.aanya.browse_chrome.json",
    )

    out = _browse_chrome(action="register_host")
    assert not out.startswith("error:"), out
    data = json.loads(out)
    assert data["registered"] is True
    assert set(data["browsers"]) == {
        "Google/Chrome",
        "com.operasoftware.OperaGX",
    }
    assert not missing.exists()

    for entry in data["manifests"]:
        on_disk = json.loads(Path(entry["path"]).read_text(encoding="utf-8"))
        assert on_disk["name"] == "com.aanya.browse_chrome"
        assert on_disk["path"] == str(_HOST_PATH.resolve())
        assert on_disk["allowed_origins"] == [
            f"chrome-extension://{bc.extension_id()}/"
        ]


def test_write_host_manifests_only_existing_browsers(tmp_path):
    app = tmp_path / "Application Support"
    (app / "Chromium").mkdir(parents=True)
    (app / "BraveSoftware" / "Brave-Browser").mkdir(parents=True)
    # Google/Chrome intentionally absent

    written = bc.write_host_manifests(app_support=app)
    labels = [w["browser"] for w in written]
    assert labels == ["Chromium", "BraveSoftware/Brave-Browser"]
    for w in written:
        assert Path(w["path"]).is_file()
        body = json.loads(Path(w["path"]).read_text(encoding="utf-8"))
        assert body["name"] == "com.aanya.browse_chrome"
    assert not (app / "Google" / "Chrome").exists()


def test_discovered_browser_roots_skips_missing(tmp_path):
    app = tmp_path / "Application Support"
    (app / "Microsoft Edge").mkdir(parents=True)
    found = bc.discovered_browser_roots(app_support=app)
    assert [label for label, _ in found] == ["Microsoft Edge"]


def test_verify_setup_reports_per_browser_manifests(tmp_path, monkeypatch):
    app = tmp_path / "Application Support"
    chrome = app / "Google" / "Chrome"
    opera = app / "com.operasoftware.OperaGX"
    chrome.mkdir(parents=True)
    opera.mkdir(parents=True)
    monkeypatch.setattr(bc, "_APP_SUPPORT", app)

    # No manifests yet
    out = _browse_chrome(action="verify_setup")
    assert "native-host manifests (per browser)" in out
    assert "Google/Chrome" in out
    assert "com.operasoftware.OperaGX" in out
    assert "[MISSING]" in out or "[BAD]" in out
    assert "[info] Google Chrome running" in out
    # Chrome-not-running must not be framed as a hard Fix: launch_chrome
    assert "Fix: call action=launch_chrome" not in out

    # After register, both should be ok
    reg = _browse_chrome(action="register_host")
    assert not reg.startswith("error:"), reg
    out2 = _browse_chrome(action="verify_setup")
    assert "[ok] Google/Chrome:" in out2
    assert "[ok] com.operasoftware.OperaGX:" in out2


def test_unknown_action_errors():
    out = _browse_chrome(action="not_a_real_action")
    assert out.startswith("error: unknown action")


def test_disconnect():
    out = _browse_chrome(action="disconnect")
    assert "disconnected" in out


# ---------------------------------------------------------------------------
# Concrete requests (mocked bridge — no Chrome)
# ---------------------------------------------------------------------------

def test_concrete_1_browse_site_extract_content(monkeypatch):
    """Browse this website… open in real Chrome and grab the content."""
    fake = _FakeBridge(
        {
            "open_tab": {
                "title": "Example Domain",
                "url": "https://example.com",
                "tabId": 1,
            },
            "extract_text": {
                "text": "Example Domain\nThis domain is for use in illustrative examples."
            },
        }
    )
    monkeypatch.setattr(bc, "_bridge", fake)

    opened = _browse_chrome(action="open_tab", url="https://example.com")
    assert "example.com" in opened.lower() or "Example Domain" in opened

    text = _browse_chrome(action="extract_text")
    assert "Example Domain" in text
    assert any(a == "open_tab" for a, _ in fake.calls)
    assert any(a == "extract_text" for a, _ in fake.calls)


def test_concrete_2_dashboard_extract_and_screenshot(tmp_path, monkeypatch):
    """Open logged-in dashboard, extract data, take screenshot."""
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    b64 = base64.b64encode(png_bytes).decode("ascii")
    shot_path = tmp_path / "dash.png"

    fake = _FakeBridge(
        {
            "open_tab": {
                "title": "My Dashboard",
                "url": "https://app.example.com/dashboard",
                "tabId": 2,
            },
            "extract_text": {"text": "Balance: $1,234.56\nOrders: 12"},
            "screenshot": {"png_base64": b64, "mime": "image/png"},
        }
    )
    monkeypatch.setattr(bc, "_bridge", fake)

    _browse_chrome(action="open_tab", url="https://app.example.com/dashboard")
    data = _browse_chrome(action="extract_text")
    assert "Balance" in data
    shot = _browse_chrome(action="screenshot", path=str(shot_path))
    assert not shot.startswith("error:"), shot
    parsed = json.loads(shot)
    assert parsed["png_base64"] == b64
    assert shot_path.is_file()
    assert shot_path.read_bytes().startswith(b"\x89PNG")


def test_concrete_3_article_scroll_and_full_text(monkeypatch):
    """Go to article, scroll down, pull out the full text."""
    fake = _FakeBridge(
        {
            "navigate": {
                "title": "Long Article",
                "url": "https://news.example.com/article/1",
                "tabId": 3,
            },
            "scroll": {"scrolled": 600},
            "extract_text": {
                "text": "Paragraph one.\nParagraph two.\nParagraph three — the end."
            },
        }
    )
    monkeypatch.setattr(bc, "_bridge", fake)

    nav = _browse_chrome(
        action="navigate", url="https://news.example.com/article/1"
    )
    assert "article" in nav.lower() or "Long Article" in nav
    scrolled = _browse_chrome(action="scroll", direction="down", amount=600)
    assert "600" in scrolled or "scrolled" in scrolled
    text = _browse_chrome(action="extract_text")
    assert "Paragraph one" in text
    assert "the end" in text


# ---------------------------------------------------------------------------
# Comprehensive action coverage (each extra action at least once)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "action,kwargs,expect_substr",
    [
        ("list_tabs", {}, "tabs"),
        ("switch_tab", {"index": 0}, "switched"),
        ("close_tab", {"index": 1}, "closed"),
        ("click", {"selector": "#go"}, "clicked"),
        ("type", {"selector": "input[name=q]", "text": "hello"}, "typed"),
        ("press_key", {"key": "Enter"}, "pressed"),
        ("get_html", {"selector": "h1"}, "<h1"),
        ("get_url", {}, "https://"),
        ("get_title", {}, "Title"),
        ("wait_for", {"selector": ".ready", "timeout_seconds": 1}, "found"),
        ("eval_js", {"code": "1+1"}, "2"),
        ("scroll_to", {"selector": "#footer"}, "scrolled_to"),
        ("go_back", {}, "went_back"),
        ("reload", {}, "Title"),
        ("ping", {}, "pong"),
    ],
)
def test_each_remote_action(action, kwargs, expect_substr, monkeypatch):
    canned = {
        "list_tabs": {"tabs": [{"index": 0, "title": "A", "url": "https://a.test"}]},
        "switch_tab": {"switched": True, "title": "A", "url": "https://a.test"},
        "close_tab": {"closed": True, "tabId": 9},
        "click": {"clicked": True, "tag": "BUTTON"},
        "type": {"typed": 5},
        "press_key": {"pressed": "Enter"},
        "get_html": {"html": "<h1>Hi</h1>"},
        "get_url": {"url": "https://example.com/page"},
        "get_title": {"title": "Title Here"},
        "wait_for": {"found": True, "count": 1, "waited_ms": 50},
        "eval_js": {"value": 2},
        "scroll_to": {"scrolled_to": True},
        "go_back": {"went_back": True},
        "reload": {"title": "Title", "url": "https://example.com"},
        "ping": {"pong": True, "extension": "Aanya Bridge"},
    }
    fake = _FakeBridge(canned)
    monkeypatch.setattr(bc, "_bridge", fake)
    out = _browse_chrome(action=action, **kwargs)
    assert not out.startswith("error:"), f"{action}: {out}"
    assert expect_substr.lower() in out.lower()


def test_missing_required_params():
    assert _browse_chrome(action="open_tab").startswith("error:")
    assert _browse_chrome(action="click").startswith("error:")
    assert _browse_chrome(action="type", selector="#x").startswith("error:")
    assert _browse_chrome(action="press_key").startswith("error:")
    assert _browse_chrome(action="wait_for").startswith("error:")
    assert _browse_chrome(action="eval_js").startswith("error:")
    assert _browse_chrome(action="scroll_to").startswith("error:")
    assert _browse_chrome(action="close_tab").startswith("error:")
    assert _browse_chrome(action="switch_tab").startswith("error:")


def test_extension_not_connected_message(monkeypatch):
    """When no native host is attached, remote actions return actionable help."""
    sock_path = f"/tmp/aanya_bc_empty_{os.getpid()}_{time.time_ns()}.sock"
    bridge = bc._Bridge(sock_path=sock_path)
    # Start listening but never accept a client.
    bridge.start()
    monkeypatch.setattr(bc, "_bridge", bridge)
    try:
        out = _browse_chrome(action="ping")
        assert out.startswith("error:")
        assert "Load unpacked" in out or "extension not connected" in out
    finally:
        bridge.stop()


def test_cancel_event_returns_cancelled(monkeypatch):
    class SlowBridge(_FakeBridge):
        def request(self, action, params=None, timeout=30.0, cancel_event=None):
            if cancel_event is not None and cancel_event.is_set():
                return {"ok": False, "error": "(cancelled)"}
            return super().request(action, params, timeout, cancel_event)

    fake = SlowBridge({"ping": {"pong": True}})
    monkeypatch.setattr(bc, "_bridge", fake)
    ev = threading.Event()
    ev.set()
    out = _browse_chrome(action="ping", cancel_event=ev)
    assert out == "(cancelled)"


def test_tool_registered():
    from orchestrator.tools.registry import registered_names

    # Re-import path already registered this module at collection time.
    assert "browse_chrome" in registered_names()
