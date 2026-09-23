"""App-native outbound device link (WS /device/ws) — server half.

Covers the protocol handshake, per-user isolation, capability gating,
sync call-from-worker-thread round trips, disconnect mid-call, and
silence expiry. The Electron half is a separate change; these tests
drive fake websocket clients against the real FastAPI endpoint.
"""

from __future__ import annotations

import os
import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from orchestrator import auth_store, device_link, device_routing, user_scope
from orchestrator.device_registry import registry as global_registry
from orchestrator.tools.base import Tool
from orchestrator.tools.registry import execute, register
from orchestrator.user_scope import OWNER_USER_ID

TOKEN = "device-link-master-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}
USER = str(OWNER_USER_ID)

_EPHEMERAL_TOOLS: set[str] = set()


def _db_available() -> bool:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return False
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        return True
    except Exception:
        return False


requires_db = pytest.mark.skipif(
    not _db_available(), reason="DATABASE_URL not usable"
)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    global_registry.clear()
    device_link.hub.clear()
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    monkeypatch.setenv("AANYA_DEVICE_ROUTING", "1")
    monkeypatch.setenv("AANYA_HEADLESS", "1")
    from orchestrator import server as srv

    with srv._lock:
        srv._auth_failures.clear()
        srv._locked_until.clear()
    yield
    global_registry.clear()
    device_link.hub.clear()
    from orchestrator.tools import registry as reg_mod

    for name in list(_EPHEMERAL_TOOLS):
        reg_mod._REGISTRY.pop(name, None)
    _EPHEMERAL_TOOLS.clear()


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    from orchestrator import server as srv

    return TestClient(srv.app)


@pytest.fixture
def created_emails():
    emails: list[str] = []
    yield emails
    if not emails or not _db_available():
        return
    import psycopg

    try:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM users WHERE lower(email) = ANY(%s)",
                    ([e.lower() for e in emails],),
                )
            conn.commit()
    except Exception:
        pass


def _fresh_email(tag: str = "") -> str:
    return f"devlink-{tag}{uuid.uuid4().hex[:10]}@example.com"


def _make_user(emails: list[str], tag: str) -> tuple[str, str]:
    email = _fresh_email(tag)
    emails.append(email)
    user = auth_store.create_user(email, "hunter2222", display_name=f"User {tag}")
    uid = user["id"]
    assert auth_store.set_user_status(uid, "active") is not None
    session = auth_store.create_session(uid)
    assert session is not None
    raw_token, _ = session
    return str(uid), raw_token


def _hello(
    ws,
    *,
    device_id: str = "mac-1",
    name: str = "Test Mac",
    platform: str = "darwin",
    capabilities: list[str] | None = None,
):
    caps = capabilities if capabilities is not None else ["run_shell", "terminal"]
    ws.send_json(
        {
            "type": "hello",
            "device_id": device_id,
            "name": name,
            "platform": platform,
            "capabilities": caps,
            "version": "1.0.13",
        }
    )
    ack = ws.receive_json()
    assert ack["type"] == "hello_ack"
    assert ack["device_id"] == device_id
    return ack


def _register_fake_device_tool(*, name: str, bridgeable: bool = False):
    calls: list[dict] = []

    def handler(**kwargs):
        calls.append(kwargs)
        return "handler-ran-locally"

    tool = Tool(
        name=name,
        description="test-only",
        parameters={"type": "object", "properties": {}, "required": []},
        handler=handler,
        runs_on="device",
        bridgeable=bridgeable,
    )
    register(tool)
    _EPHEMERAL_TOOLS.add(name)
    return tool, calls


def _drain_until_call(ws, timeout: float = 5.0) -> dict:
    """Skip pings/heartbeats until a call frame arrives."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = max(0.05, deadline - time.monotonic())
        # TestClient receive_json blocks; use a short overall budget via
        # thread + join so a silent socket doesn't hang the suite.
        box: dict = {}

        def _recv():
            try:
                box["frame"] = ws.receive_json()
            except Exception as exc:
                box["err"] = exc

        t = threading.Thread(target=_recv, daemon=True)
        t.start()
        t.join(timeout=remaining)
        if t.is_alive():
            break
        if "err" in box:
            raise box["err"]
        frame = box.get("frame")
        if not isinstance(frame, dict):
            continue
        if frame.get("type") == "call":
            return frame
        # ping / other — keep waiting
    raise AssertionError("timed out waiting for call frame")


# ------------------------------------------------------------------ auth


def test_device_ws_rejects_missing_token(client):
    with client.websocket_connect("/device/ws") as ws:
        msg = ws.receive_json()
        assert msg["type"] == "error"


def test_device_ws_rejects_empty_device_id(client):
    with client.websocket_connect("/device/ws", headers=GOOD) as ws:
        ws.send_json({"type": "hello", "device_id": "", "name": "x"})
        msg = ws.receive_json()
        assert msg["type"] == "error"
        assert "device_id" in msg["error"]


def test_device_ws_hello_registers_ws_device(client):
    with client.websocket_connect("/device/ws", headers=GOOD) as ws:
        _hello(ws, device_id="mac-hello", capabilities=["run_shell"])
        live = global_registry.list_live(USER)
        assert len(live) == 1
        assert live[0].transport == "ws"
        assert live[0].bridge_port == 0
        assert live[0].capabilities == ("run_shell",)
    # Disconnect unregisters.
    assert global_registry.list_live(USER) == []


# ------------------------------------------------------------------ e2e round trip


def test_ws_round_trip_run_shell_from_worker_thread(client, monkeypatch):
    """Real WS: hello → worker-thread execute(run_shell) → call frame on
    the right socket → result formatted as a device-labelled shell result;
    local handler never invoked."""
    from orchestrator.tools import registry as reg_mod

    tool = reg_mod._REGISTRY["run_shell"]
    local_calls: list = []
    real = tool.handler

    def spy(**kwargs):
        local_calls.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(tool, "handler", spy)

    results: dict = {}

    with client.websocket_connect("/device/ws", headers=GOOD) as ws:
        _hello(
            ws,
            device_id="mac-rt",
            name="RoundTrip Mac",
            capabilities=["run_shell", "terminal"],
        )

        def worker():
            results["out"] = execute(
                "run_shell", {"command": "echo from-link"}
            )

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        call = _drain_until_call(ws)
        assert call["tool"] == "run_shell"
        assert "from-link" in (call.get("args") or {}).get("command", "")
        ws.send_json(
            {
                "type": "result",
                "id": call["id"],
                "ok": True,
                "payload": {
                    "exit_code": 0,
                    "stdout": "from-link\n",
                    "stderr": "",
                    "timed_out": False,
                },
            }
        )
        t.join(timeout=5)
        assert not t.is_alive()

    assert local_calls == [], "local handler must NOT run when routed over link"
    out = results["out"]
    assert "from-link" in out
    assert "exit_code=0" in out
    assert "ran on" in out
    assert "not on the server" in out


# ------------------------------------------------------------------ capabilities


def test_capability_gating_run_shell_ok_other_refused(client):
    """ws device advertising only run_shell → run_shell routes; a
    device-purposed tool it does not advertise → loud refusal, handler
    never invoked."""
    _tool, calls = _register_fake_device_tool(
        name="ax_only_ws", bridgeable=False
    )

    with client.websocket_connect("/device/ws", headers=GOOD) as ws:
        _hello(ws, device_id="mac-caps", capabilities=["run_shell"])

        # Non-advertised device tool → refuse, no call frame.
        refused = execute("ax_only_ws", {})
        assert refused.startswith("error:")
        assert "Nothing was run on the server" in refused
        assert calls == []

        # run_shell is advertised → call arrives.
        box: dict = {}

        def worker():
            box["out"] = execute("run_shell", {"command": "echo caps-ok"})

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        call = _drain_until_call(ws)
        assert call["tool"] == "run_shell"
        ws.send_json(
            {
                "type": "result",
                "id": call["id"],
                "ok": True,
                "payload": {
                    "exit_code": 0,
                    "stdout": "caps-ok\n",
                    "stderr": "",
                    "timed_out": False,
                },
            }
        )
        t.join(timeout=5)
        assert "caps-ok" in box["out"]


def test_capability_mac_notification_text_payload(client):
    """ws device advertising mac_notification → that tool is routed and
    its {"text":...} payload is returned verbatim."""
    _tool, calls = _register_fake_device_tool(
        name="mac_notification_probe", bridgeable=False
    )
    # Re-register under the real name the routing layer looks up — use a
    # disposable name and advertise THAT name as a capability.
    # (mac_notification may already be registered in this env; we use a
    # probe name so the suite stays hermetic.)

    with client.websocket_connect("/device/ws", headers=GOOD) as ws:
        _hello(
            ws,
            device_id="mac-notif",
            capabilities=["mac_notification_probe"],
        )
        box: dict = {}

        def worker():
            box["out"] = execute("mac_notification_probe", {})

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        call = _drain_until_call(ws)
        assert call["tool"] == "mac_notification_probe"
        ws.send_json(
            {
                "type": "result",
                "id": call["id"],
                "ok": True,
                "payload": {"text": "notification posted"},
            }
        )
        t.join(timeout=5)
        assert box["out"] == "notification posted"
        assert calls == []


# ------------------------------------------------------------------ isolation


@requires_db
def test_user_isolation_call_never_reaches_other_user(
    client, created_emails, monkeypatch
):
    """A's device registered; B has none → B's list_live empty, B's
    device-intent call refuses, and A's websocket never sees a call frame."""
    uid_a, tok_a = _make_user(created_emails, "a")
    uid_b, _tok_b = _make_user(created_emails, "b")
    headers_a = {"Authorization": f"Bearer {tok_a}"}

    _tool, calls = _register_fake_device_tool(
        name="iso_mac_tool", bridgeable=True
    )

    received_on_a: list = []

    with client.websocket_connect("/device/ws", headers=headers_a) as ws_a:
        _hello(ws_a, device_id="mac-a", capabilities=["iso_mac_tool", "run_shell"])
        assert global_registry.list_live(uid_a)
        assert global_registry.list_live(uid_b) == []

        # B's device-intent call must refuse and never deliver to A.
        with user_scope.acting_as(uuid.UUID(uid_b)):
            result = execute("iso_mac_tool", {})
        assert result.startswith(
            "error: this needs to run on the user's own Mac, and no device "
            "is connected for this user"
        )
        assert "Nothing was run on the server" in result
        assert calls == []

        # Give any stray delivery a moment, then confirm A got no call.
        time.sleep(0.3)
        # Drain any pings that arrived; a call would be a failure.
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            box: dict = {}

            def _recv():
                try:
                    box["f"] = ws_a.receive_json()
                except Exception as exc:
                    box["e"] = exc

            t = threading.Thread(target=_recv, daemon=True)
            t.start()
            t.join(timeout=0.2)
            if t.is_alive() or "e" in box:
                break
            frame = box.get("f")
            if isinstance(frame, dict) and frame.get("type") == "call":
                received_on_a.append(frame)
                break
            # ping — ignore

    assert received_on_a == [], "A must not receive B's (refused) call"


# ------------------------------------------------------------------ no-device


def test_no_device_refusal_handler_never_invoked(monkeypatch):
    """Critical property, re-asserted for the ws path: no link → refuse,
    handler never invoked, no subprocess."""
    import subprocess

    _tool, calls = _register_fake_device_tool(
        name="crit_ws_tool", bridgeable=True
    )
    spawned: list = []
    real_run = subprocess.run

    def spy_run(*args, **kwargs):
        spawned.append((args, kwargs))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy_run)
    result = execute("crit_ws_tool", {})
    assert result.startswith(
        "error: this needs to run on the user's own Mac, and no device "
        "is connected for this user"
    )
    assert "Nothing was run on the server" in result
    assert calls == []
    assert spawned == []


# ------------------------------------------------------------------ disconnect mid-call


def test_disconnect_mid_call_fails_pending(client):
    """Pending call fails with a clear error rather than hanging; after
    disconnect the device is gone from list_live."""
    results: dict = {}

    with client.websocket_connect("/device/ws", headers=GOOD) as ws:
        _hello(ws, device_id="mac-disc", capabilities=["run_shell"])
        assert global_registry.list_live(USER)

        def worker():
            results["out"] = execute(
                "run_shell", {"command": "echo never"}
            )

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        call = _drain_until_call(ws)
        assert call["tool"] == "run_shell"
        # Close without sending a result — the endpoint finally block must
        # fail the pending future.
        ws.close()
        t.join(timeout=5)
        assert not t.is_alive(), "pending call hung after disconnect"

    assert global_registry.list_live(USER) == []
    out = results.get("out", "")
    assert out.startswith("error:")
    assert "disconnect" in out.lower() or "unregistered" in out.lower()


# ------------------------------------------------------------------ expiry / keepalive


def test_silent_link_is_dropped(client, monkeypatch):
    """A link that goes silent is dropped rather than staying live."""
    monkeypatch.setattr(device_link, "_SILENCE_TIMEOUT_S", 0.4)
    monkeypatch.setattr(device_link, "_PING_INTERVAL_S", 0.15)

    with client.websocket_connect("/device/ws", headers=GOOD) as ws:
        _hello(ws, device_id="mac-silent", capabilities=["run_shell"])
        assert global_registry.list_live(USER)
        # Do not send heartbeats; wait past silence timeout. Drain pings
        # so the writer isn't blocked, but never reply with anything that
        # would refresh last_recv... actually receiving a ping from the
        # server doesn't refresh last_recv — only inbound client frames do.
        # So just wait.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if not global_registry.list_live(USER):
                break
            # Drain outbound pings so the server's writer keeps moving.
            box: dict = {}

            def _recv():
                try:
                    box["f"] = ws.receive_json()
                except Exception as exc:
                    box["e"] = exc

            t = threading.Thread(target=_recv, daemon=True)
            t.start()
            t.join(timeout=0.2)
            if "e" in box:
                break
            time.sleep(0.05)

    # After the server drops the link, the device must be gone.
    assert global_registry.list_live(USER) == []


# ------------------------------------------------------------------ registry helpers


def test_ws_register_port_zero_and_port_conflicts_ignore_ws():
    a = global_registry.register(
        USER, "ws-a", 0, "A", transport="ws", capabilities=["run_shell"]
    )
    b = global_registry.register(
        "other-user", "ws-b", 0, "B", transport="ws", capabilities=["run_shell"]
    )
    assert a.bridge_port == 0 and a.transport == "ws"
    assert b.bridge_port == 0
    assert global_registry.port_conflicts() == []


def test_ssh_register_still_rejects_bad_port():
    with pytest.raises(ValueError, match="bridge_port"):
        global_registry.register(USER, "bad", 0, "Nope")
    with pytest.raises(ValueError, match="bridge_port"):
        global_registry.register(USER, "bad", 99999, "Nope")


def test_device_can_carry_rules():
    ssh = global_registry.register(USER, "ssh-1", 43210, "SSH Mac")
    ws = global_registry.register(
        USER,
        "ws-1",
        0,
        "WS Mac",
        transport="ws",
        capabilities=["run_shell", "mac_notification"],
    )

    class _T:
        def __init__(self, name, bridgeable):
            self.name = name
            self.bridgeable = bridgeable

    assert device_routing.device_can_carry(ssh, _T("run_shell", True))
    assert not device_routing.device_can_carry(ssh, _T("mac_notification", False))
    assert device_routing.device_can_carry(ws, _T("run_shell", False))
    assert device_routing.device_can_carry(ws, _T("mac_notification", False))
    assert not device_routing.device_can_carry(ws, _T("desktop_control", False))
