"""A message from the person ends a long wait at once instead of queuing behind it."""
import time

from orchestrator.tasks import live_thoughts
from orchestrator.tools import wait_for as wf
from orchestrator.terminal import sessions


def _bind(flag):
    return live_thoughts.bind(live_thoughts.Inbox(pending=lambda: flag["on"], drain=lambda: ["yes"]))


def test_wait_for_returns_when_a_message_arrives(monkeypatch):
    flag = {"on": False}
    tok = _bind(flag)
    try:
        import threading
        threading.Timer(0.6, lambda: flag.update(on=True)).start()
        t0 = time.monotonic()
        out = wf._wait_for(check="false", timeout_seconds=60, interval_seconds=20) \
            if hasattr(wf, "_wait_for") else wf.wait_for(check="false", timeout_seconds=60, interval_seconds=20)
        assert time.monotonic() - t0 < 10
        assert "message" in str(out).lower()
    finally:
        live_thoughts.reset(tok)


def test_blocking_terminal_run_returns_when_a_message_arrives():
    flag = {"on": False}
    tok = _bind(flag)
    try:
        import threading
        threading.Timer(0.8, lambda: flag.update(on=True)).start()
        t0 = time.monotonic()
        res = sessions.run_in_session("t-msg", "sleep 30", blocking=True, timeout_seconds=60)
        assert time.monotonic() - t0 < 15
        assert res["status"] == "running"
    finally:
        live_thoughts.reset(tok)
        try:
            sessions.close_session("t-msg")
        except Exception:
            pass
