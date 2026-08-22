"""orchestrator.mcp_client against a real stdio MCP server (the tiny fake in
_fake_mcp_server.py, spawned with this venv's interpreter).

The property under test is the bridge itself — sync callers on arbitrary
threads, one private asyncio loop owning the subprocess — so a mock of the
`mcp` SDK would prove nothing. Everything here is hermetic: no network, no
browser, no npx.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

from orchestrator import mcp_client

FAKE = Path(__file__).with_name("_fake_mcp_server.py")


@pytest.fixture
def server():
    srv = mcp_client.MCPServer("fake", sys.executable, [str(FAKE)], call_timeout=10)
    yield srv
    srv.stop()


def test_lists_tools_and_round_trips_a_call(server):
    names = {t.name for t in server.tools()}
    assert {"echo", "boom", "slow", "picture"} <= names
    echo = next(t for t in server.tools() if t.name == "echo")
    assert "text" in (echo.input_schema.get("properties") or {})

    out = server.call("echo", {"text": "hi"})
    assert out.is_error is False
    assert out.text == "echo: hi"


def test_server_side_failure_is_an_error_result_not_an_exception(server):
    out = server.call("boom")
    assert out.is_error is True
    assert out.text.startswith("error")
    assert "kaboom" in out.text
    # ...and the session is still usable afterwards.
    assert server.call("echo", {"text": "still alive"}).text == "echo: still alive"


def test_call_timeout_is_enforced_and_does_not_wedge_the_server(server):
    out = server.call("slow", {"seconds": 5}, timeout=0.5)
    assert out.is_error is True
    assert "timed out" in out.text
    assert server.call("echo", {"text": "after timeout"}).text == "echo: after timeout"


def test_image_blocks_are_saved_to_disk_and_referenced_by_path(server):
    out = server.call("picture")
    assert out.is_error is False
    assert len(out.files) == 1
    path = Path(out.files[0])
    assert path.is_file() and path.suffix == ".png"
    assert path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert str(path) in out.text
    path.unlink()


def test_lazy_start_then_restart_after_stop(server):
    assert server.running is False          # nothing spawned yet
    assert server.call("echo", {"text": "1"}).text == "echo: 1"
    assert server.running is True
    server.stop()
    assert server.running is False
    # A call after stop() transparently brings it back.
    assert server.call("echo", {"text": "2"}).text == "echo: 2"
    assert server.running is True


def test_calls_from_many_threads_serialize_through_one_session(server):
    results: dict[int, str] = {}
    errors: list[BaseException] = []

    def work(i: int) -> None:
        try:
            results[i] = server.call("echo", {"text": str(i)}).text
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors
    assert results == {i: f"echo: {i}" for i in range(8)}


def test_unstartable_server_raises_a_clear_error_and_never_hangs():
    srv = mcp_client.MCPServer("broken", "/definitely/not/a/real/binary", [], call_timeout=5)
    try:
        with pytest.raises(mcp_client.MCPServerError) as ei:
            srv.call("echo", {"text": "x"})
        assert "broken" in str(ei.value)
    finally:
        srv.stop()
