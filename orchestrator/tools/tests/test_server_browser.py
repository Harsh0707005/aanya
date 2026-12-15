"""The server browser tools: mounting, one-run-at-a-time, cleanup, classification."""
import threading
import time

import pytest

from orchestrator.tools import server_browser as sb
from orchestrator.tools import policy, registry


@pytest.fixture(autouse=True)
def _no_real_browser(monkeypatch):
    calls = []
    monkeypatch.setattr(sb, "reset_browser", lambda: calls.append("reset"))
    sb._LEASE = sb._Lease()
    return calls


def test_off_without_an_address(monkeypatch):
    monkeypatch.delenv("AANYA_SERVER_BROWSER_CDP", raising=False)
    assert sb.enabled() is False


def test_mounts_platform_tools_without_file_access(monkeypatch):
    monkeypatch.setenv("AANYA_SERVER_BROWSER_CDP", "http://10.0.0.1:9300")
    names = sb.mount()
    assert "server_browser_navigate" in names and "server_browser_snapshot" in names
    assert "server_browser_done" in names
    assert not any("file_upload" in n or "screenshot" in n for n in names)
    t = registry._REGISTRY["server_browser_navigate"]
    assert t.runs_on == "server" and t.parallel_safe is False
    assert policy.classify(t) == policy.PLATFORM


def test_another_run_waits_then_gets_a_clean_browser(_no_real_browser):
    assert sb._LEASE.acquire("run-a")
    got = {}

    def other():
        got["ok"] = sb._LEASE.acquire("run-b", wait=5)

    th = threading.Thread(target=other)
    th.start()
    time.sleep(0.4)
    assert "ok" not in got            # still waiting while run-a holds it
    sb._LEASE.release("run-a")
    th.join(3)
    assert got["ok"] is True
    assert _no_real_browser.count("reset") >= 3   # start of a, end of a, start of b


def test_busy_answer_when_it_never_frees():
    assert sb._LEASE.acquire("run-a")
    assert sb._LEASE.acquire("run-b", wait=0.3) is False


def test_a_quiet_run_loses_the_lease():
    assert sb._LEASE.acquire("run-a")
    assert sb._LEASE.acquire("run-b", wait=2, lease=0.0) is True


def test_same_run_keeps_it_across_calls():
    assert sb._LEASE.acquire("run-a")
    assert sb._LEASE.acquire("run-a", wait=0.1)


def test_new_tab_refused_at_the_cap(monkeypatch):
    monkeypatch.setenv("AANYA_SERVER_BROWSER_CDP", "http://10.0.0.1:9300")
    sb.mount()
    monkeypatch.setattr(sb, "open_tabs", lambda: sb._MAX_TABS)
    out = registry._REGISTRY["server_browser_tabs"].handler(action="new")
    assert out.startswith("error:") and "Close one" in out
