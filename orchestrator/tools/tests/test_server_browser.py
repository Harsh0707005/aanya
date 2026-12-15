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


def test_runs_share_up_to_the_cap_each_with_its_own_slot(monkeypatch, _no_real_browser):
    monkeypatch.setattr(sb, "_MAX_RUNS", 2)
    monkeypatch.setattr(sb, "_new_server", lambda: object())
    assert sb._LEASE.acquire("a") and sb._LEASE.acquire("b")
    assert sb._LEASE.server("a") is not sb._LEASE.server("b")      # separate current tabs
    assert sb._LEASE.acquire("c", wait=0.3) is False                  # full
    assert _no_real_browser.count("reset") == 1                       # only the first cleaned


def test_browser_wiped_only_when_the_last_run_leaves(monkeypatch, _no_real_browser):
    monkeypatch.setattr(sb, "_new_server", lambda: object())
    sb._LEASE.acquire("a"); sb._LEASE.acquire("b")
    n = _no_real_browser.count("reset")
    sb._LEASE.release("a")
    assert _no_real_browser.count("reset") == n                       # b still working
    sb._LEASE.release("b")
    assert _no_real_browser.count("reset") == n + 1


def test_a_waiting_run_gets_in_when_one_leaves(monkeypatch):
    monkeypatch.setattr(sb, "_MAX_RUNS", 1)
    monkeypatch.setattr(sb, "_new_server", lambda: object())
    sb._LEASE.acquire("a")
    got = {}
    th = threading.Thread(target=lambda: got.update(ok=sb._LEASE.acquire("b", wait=5)))
    th.start(); time.sleep(0.4)
    assert "ok" not in got
    sb._LEASE.release("a"); th.join(3)
    assert got["ok"] is True


def test_a_quiet_run_loses_its_place(monkeypatch):
    monkeypatch.setattr(sb, "_MAX_RUNS", 1)
    sb._LEASE.acquire("a")
    assert sb._LEASE.acquire("b", wait=2, lease=0.0) is True


def test_same_run_keeps_it_across_calls():
    assert sb._LEASE.acquire("a") and sb._LEASE.acquire("a", wait=0.1)


def test_new_tab_refused_at_the_cap(monkeypatch):
    monkeypatch.setenv("AANYA_SERVER_BROWSER_CDP", "http://10.0.0.1:9300")
    sb.mount()
    monkeypatch.setattr(sb, "open_tabs", lambda: sb._MAX_TABS)
    out = registry._REGISTRY["server_browser_tabs"].handler(action="new")
    assert out.startswith("error:") and "Close one" in out
