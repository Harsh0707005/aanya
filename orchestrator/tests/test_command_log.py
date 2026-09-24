"""command_log: in-memory behaviour (no database required).

DATABASE_URL is removed for every test so record/tail/subscribe go through the
ring buffer + subscriber path only, and never touch a real Postgres.
"""

from __future__ import annotations

import uuid

import pytest

from orchestrator import command_log, user_scope


@pytest.fixture(autouse=True)
def _no_db(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    command_log._ring.clear()
    yield
    command_log._ring.clear()


A = uuid.uuid4()
B = uuid.uuid4()


def test_record_then_tail_roundtrips_in_memory():
    command_log.record(scope="device", tool="run_shell", args_preview="command=ls", user_id=A)
    command_log.record(scope="device", tool="read_file", user_id=A, status="error")
    rows = command_log.tail("device", user_id=A)
    assert [r["tool"] for r in rows] == ["run_shell", "read_file"]  # newest last
    assert rows[1]["status"] == "error"
    assert rows[0]["user_id"] == str(A)
    assert {"id", "created_at", "scope", "duration_ms", "device_id", "device_name",
            "source", "conversation_id", "args_preview", "message"} <= set(rows[0])


def test_device_rows_are_scoped_to_their_user():
    command_log.record(scope="device", tool="run_shell", user_id=A)
    assert command_log.tail("device", user_id=B) == []
    assert len(command_log.tail("device", user_id=A)) == 1


def test_scope_is_separated():
    command_log.record(scope="server", tool="x", user_id=A)
    assert command_log.tail("device", user_id=A) == []
    assert len(command_log.tail("server", user_id=A)) == 1


def test_all_users_sees_everyone():
    command_log.record(scope="server", tool="a", user_id=A)
    command_log.record(scope="server", tool="b", user_id=B)
    assert len(command_log.tail("server", all_users=True)) == 2


def test_owner_scope_includes_null_user_rows_others_do_not():
    owner = user_scope.OWNER_USER_ID
    command_log.record(scope="device", tool="legacy", user_id=None)  # stamps effective (owner)
    command_log._ring[-1]["user_id"] = None  # simulate a pre-scoping row
    assert len(command_log.tail("device", user_id=owner)) == 1
    assert command_log.tail("device", user_id=A) == []


def test_default_user_is_effective_user():
    with user_scope.acting_as(A):
        command_log.record(scope="device", tool="t")
    assert command_log.tail("device", user_id=A)[0]["user_id"] == str(A)


def test_after_id_and_limit():
    for i in range(5):
        command_log.record(scope="device", tool=f"t{i}", user_id=A)
    rows = command_log.tail("device", user_id=A)
    assert len(command_log.tail("device", user_id=A, limit=2)) == 2
    assert command_log.tail("device", user_id=A, limit=2)[-1]["tool"] == "t4"
    later = command_log.tail("device", user_id=A, after_id=rows[2]["id"])
    assert [r["tool"] for r in later] == ["t3", "t4"]


def test_ids_strictly_increase():
    for _ in range(20):
        command_log.record(scope="device", user_id=A)
    ids = [r["id"] for r in command_log.tail("device", user_id=A)]
    assert ids == sorted(set(ids))


def test_subscribe_delivers_only_own_rows():
    with command_log.subscribe("device", user_id=A) as q:
        command_log.record(scope="device", tool="mine", user_id=A)
        command_log.record(scope="device", tool="theirs", user_id=B)
        command_log.record(scope="server", tool="server-side", user_id=A)
        got = []
        while not q.empty():
            got.append(q.get_nowait())
    assert [r["tool"] for r in got] == ["mine"]
    # unsubscribed afterwards
    assert command_log._subscribers == []


def test_admin_subscribe_all_users():
    with command_log.subscribe("server", all_users=True) as q:
        command_log.record(scope="server", tool="a", user_id=A)
        command_log.record(scope="server", tool="b", user_id=B)
        assert q.qsize() == 2


def test_args_are_redacted_and_truncated():
    secret = "supersecretvalue1234567890"
    command_log.record(scope="device", tool="t", user_id=A, args_preview=f"url=x, token={secret}")
    row = command_log.tail("device", user_id=A)[0]
    assert secret not in row["args_preview"]
    assert "[redacted]" in row["args_preview"]
    command_log.record(scope="device", tool="t", user_id=A, args_preview="a" * 1000)
    assert len(command_log.tail("device", user_id=A)[-1]["args_preview"]) == 300


def test_info_line():
    command_log.info("aanya-server started")
    row = command_log.tail("server", all_users=True)[0]
    assert row["tool"] is None and row["status"] == "info"
    assert row["message"] == "aanya-server started"


def test_record_never_raises(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://127.0.0.1:1/none")
    command_log.record(scope="device", tool="t", user_id=A)
    command_log.record(scope="bogus", tool="t")  # unknown scope: ignored, not raised
    monkeypatch.setattr(command_log, "_publish", lambda row: 1 / 0)
    command_log.record(scope="device", tool="t", user_id=A)


def test_full_write_queue_drops_silently(monkeypatch):
    import queue

    class Full:
        def put_nowait(self, _):
            raise queue.Full

    monkeypatch.setenv("DATABASE_URL", "postgresql://127.0.0.1:1/none")
    monkeypatch.setattr(command_log, "_writer_started", True)  # don't spawn a thread
    monkeypatch.setattr(command_log, "_write_q", Full())
    command_log.record(scope="device", tool="t", user_id=A)  # must not raise or block


# ------------------------------------------------ registry::execute hook


def _register(monkeypatch, name, runs_on, handler):
    from orchestrator.tools import registry
    from orchestrator.tools.base import Tool

    monkeypatch.setitem(
        registry._REGISTRY,
        name,
        Tool(
            name=name,
            description="t",
            parameters={"type": "object", "properties": {"x": {"type": "string"}}},
            handler=handler,
            runs_on=runs_on,
        ),
    )
    return registry


def test_execute_logs_server_scope_for_a_server_tool(monkeypatch):
    monkeypatch.setenv("AANYA_HEADLESS", "1")
    registry = _register(monkeypatch, "cl_server_tool", "server", lambda x="": f"did {x}")
    with user_scope.acting_as(A):
        assert registry.execute("cl_server_tool", {"x": "hi"}) == "did hi"
        assert registry.execute("cl_server_tool", {"x": "hi"}) == "did hi"
    assert command_log.tail("device", user_id=A) == []
    rows = command_log.tail("server", user_id=A)
    assert [r["tool"] for r in rows] == ["cl_server_tool"] * 2
    assert rows[0]["status"] == "ok" and rows[0]["args_preview"] == "x=hi"
    assert rows[0]["duration_ms"] is not None


def test_execute_logs_error_status(monkeypatch):
    monkeypatch.setenv("AANYA_HEADLESS", "1")
    registry = _register(monkeypatch, "cl_err_tool", "server", lambda x="": "error: nope")
    with user_scope.acting_as(A):
        registry.execute("cl_err_tool", {})
    assert command_log.tail("server", user_id=A)[0]["status"] == "error"


def test_device_refusal_is_visible_in_the_users_device_log(monkeypatch):
    """No device connected: the call is refused (exact string unchanged, handler
    never runs) AND the user still sees it in THEIR device log."""
    from orchestrator import device_routing

    monkeypatch.setenv("AANYA_HEADLESS", "1")
    ran = []
    registry = _register(monkeypatch, "cl_mac_tool", "device", lambda x="": ran.append(1) or "ran")
    with user_scope.acting_as(A):
        out = registry.execute("cl_mac_tool", {"x": "1"})
    assert out == device_routing._NO_DEVICE_REFUSAL.format(tool="cl_mac_tool")
    assert ran == []
    rows = command_log.tail("device", user_id=A)
    assert [r["tool"] for r in rows] == ["cl_mac_tool"]
    assert rows[0]["status"] == "refused"
    assert command_log.tail("server", user_id=A) == []
    assert command_log.tail("device", user_id=B) == []


def test_bookkeeping_and_unknown_tools_are_not_logged(monkeypatch):
    from orchestrator.tools import registry

    monkeypatch.setenv("AANYA_HEADLESS", "1")
    assert registry.execute("no_such_tool_xyz", {}) == "error: unknown tool 'no_such_tool_xyz'"
    registry = _register(monkeypatch, "get_tool_schema", "server", lambda x="": "schema")
    registry.execute("get_tool_schema", {})
    assert command_log.tail("server", all_users=True) == []


def test_a_broken_logger_never_breaks_a_tool_call(monkeypatch):
    monkeypatch.setenv("AANYA_HEADLESS", "1")
    registry = _register(monkeypatch, "cl_ok_tool", "server", lambda x="": "fine")
    monkeypatch.setattr(command_log, "record", lambda **k: 1 / 0)
    assert registry.execute("cl_ok_tool", {}) == "fine"
