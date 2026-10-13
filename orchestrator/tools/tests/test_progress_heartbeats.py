""""It does something and I have no way to know until the long-running stuff
ends" — real complaint from live use. Three places blocked internally with
zero interim feedback: wait_for's poll loop, a blocking `terminal` run over
SSH (this session IS the remote connection), and aws_integration's
ssm_run_command. Each now prints a periodic status line while it waits,
matching the pattern cursor_agent/claude_code already used for their own
progress lines.

Heartbeats are cosmetic (stderr prints) and best-effort by design — a
heartbeat failure must never affect the actual wait/result, so these tests
check the PRINTED lines, not any change to return values.
"""

import io
import sys
import threading
import time

import pytest

from orchestrator.tasks import progress as task_progress
from orchestrator.terminal import sessions
from orchestrator.timeout_inspector import InspectionResult
from orchestrator.tools import wait_for as wait_for_mod


@pytest.fixture(autouse=True)
def _clean_sessions(monkeypatch):
    sessions.destroy_all()
    task_progress.set_current(None)
    # wait_for timeout tests must not call a live LLM / hang on PROGRESS.
    monkeypatch.setattr(
        wait_for_mod,
        "should_extend",
        lambda *a, **k: (False, InspectionResult(stuck=True, reason="test forced stuck")),
    )
    yield
    sessions.destroy_all()
    task_progress.set_current(None)


def _capture_stderr(monkeypatch):
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", buf)
    return buf


# --------------------------------------------------------------- wait_for

def test_wait_for_prints_a_heartbeat_with_the_real_check_output(monkeypatch):
    buf = _capture_stderr(monkeypatch)
    out = wait_for_mod._wait_for(
        check="echo not-ready-yet", expect="never-matches-this",
        timeout_seconds=1.2, interval_seconds=0.5,
    )
    assert "error: condition not met" in out
    lines = buf.getvalue()
    assert "waiting (" in lines
    assert "not-ready-yet" in lines  # the real check output, not a generic message


def test_wait_for_heartbeat_does_not_print_once_satisfied(monkeypatch):
    """The condition being met returns immediately — no need for a heartbeat
    line on the call that actually succeeds."""
    buf = _capture_stderr(monkeypatch)
    out = wait_for_mod._wait_for(check="true", timeout_seconds=5, interval_seconds=1)
    assert out.startswith("condition met")
    assert "waiting (" not in buf.getvalue()


def test_wait_for_heartbeat_failure_cannot_break_the_wait(monkeypatch):
    """Best-effort: if printing itself somehow raises, the real wait result
    must still come back correctly."""
    import orchestrator.ui as ui_mod

    monkeypatch.setattr(ui_mod, "sub_status_line", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    out = wait_for_mod._wait_for(check="echo x", expect="nope", timeout_seconds=1.0, interval_seconds=0.4)
    assert "error: condition not met" in out


# --------------------------------------------------------------- terminal sessions

def test_blocking_terminal_run_shows_a_heartbeat_with_live_output(monkeypatch):
    """The literal SSH case: a long-running remote command over a persistent
    session must surface SOMETHING while still blocked, not just at the end."""
    monkeypatch.setattr(sessions, "_HEARTBEAT_INTERVAL", 0.3)
    buf = _capture_stderr(monkeypatch)
    session = sessions._manager.get_or_create("test-owner", shell="/bin/bash")
    try:
        # Streams output over ~1s, well past two heartbeat intervals.
        result = session.run(
            "for i in 1 2 3 4; do echo tick-$i; sleep 0.25; done",
            timeout_seconds=3,
        )
        assert result["status"] == "done"
        lines = buf.getvalue()
        assert "still running" in lines
        assert "tick-" in lines  # real streamed output, not a placeholder
    finally:
        sessions.destroy_all()


def test_nonblocking_run_never_heartbeats():
    """A non-blocking call returns almost immediately by design — it must
    not sit around emitting heartbeats for a wait it isn't actually doing."""
    buf = io.StringIO()
    real_stderr = sys.stderr
    sys.stderr = buf
    try:
        session = sessions._manager.get_or_create("test-owner", shell="/bin/bash")
        result = session.run("sleep 2", blocking=False, timeout_seconds=2)
        assert result["status"] == "running"
    finally:
        sys.stderr = real_stderr
        sessions.destroy_all()
    assert "still running" not in buf.getvalue()


def test_heartbeat_failure_cannot_break_a_blocking_run(monkeypatch):
    monkeypatch.setattr(sessions, "_HEARTBEAT_INTERVAL", 0.2)
    monkeypatch.setattr(
        sessions.ui, "sub_status_line",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    session = sessions._manager.get_or_create("test-owner", shell="/bin/bash")
    try:
        result = session.run("sleep 0.6 && echo ok", timeout_seconds=3)
        assert result["status"] == "done"
        assert "ok" in result["output"]
    finally:
        sessions.destroy_all()


# --------------------------------------------------------------- ssm_run_command

class _FakeSsmClient:
    """Scripts a still-InProgress command that eventually succeeds, so the
    real polling loop in _ssm_run runs for real against controlled responses."""

    def __init__(self, in_progress_polls, final_output="done"):
        self._remaining = in_progress_polls
        self._final_output = final_output
        self.send_command_calls = 0

    def send_command(self, **kwargs):
        self.send_command_calls += 1
        return {"Command": {"CommandId": "cmd-1234-5678"}}

    def list_command_invocations(self, **kwargs):
        if self._remaining > 0:
            self._remaining -= 1
            return {"CommandInvocations": [{"Status": "InProgress", "CommandPlugins": [{"Output": "partial output so far"}]}]}
        return {
            "CommandInvocations": [
                {
                    "Status": "Success",
                    "CommandPlugins": [{"Output": self._final_output, "StandardErrorContent": ""}],
                }
            ]
        }


def test_ssm_run_command_heartbeats_while_still_in_progress(monkeypatch):
    import orchestrator.tools.aws_integration as awsi

    monkeypatch.setattr(awsi, "_SSM_HEARTBEAT_INTERVAL", 0.05)
    _real_sleep = time.sleep
    monkeypatch.setattr(awsi.time, "sleep", lambda s: _real_sleep(min(s, 0.05)))  # speed up the 3s poll cadence
    buf = io.StringIO()
    real_stderr = sys.stderr
    sys.stderr = buf
    try:
        client = _FakeSsmClient(in_progress_polls=6)
        result = awsi._ssm_run(client, "i-fake", ["echo hi"], "AWS-RunShellScript", timeout=30)
    finally:
        sys.stderr = real_stderr
    assert result["status"] == "Success"
    assert result["output"] == "done"
    lines = buf.getvalue()
    assert "still running" in lines
    assert "InProgress" in lines
    assert "partial output so far" in lines  # real partial content, when SSM offers it


def test_ssm_run_command_never_heartbeats_when_it_finishes_before_the_interval(monkeypatch):
    import orchestrator.tools.aws_integration as awsi

    monkeypatch.setattr(awsi, "_SSM_HEARTBEAT_INTERVAL", 30.0)
    monkeypatch.setattr(awsi.time, "sleep", lambda s: None)
    buf = io.StringIO()
    real_stderr = sys.stderr
    sys.stderr = buf
    try:
        client = _FakeSsmClient(in_progress_polls=1)
        awsi._ssm_run(client, "i-fake", ["echo hi"], "AWS-RunShellScript", timeout=30)
    finally:
        sys.stderr = real_stderr
    assert "still running" not in buf.getvalue()


def test_ssm_heartbeat_failure_cannot_break_the_poll(monkeypatch):
    import orchestrator.tools.aws_integration as awsi

    monkeypatch.setattr(awsi, "_SSM_HEARTBEAT_INTERVAL", 0.05)
    _real_sleep = time.sleep
    monkeypatch.setattr(awsi.time, "sleep", lambda s: _real_sleep(min(s, 0.05)))
    monkeypatch.setattr(
        awsi, "_emit_ssm_heartbeat",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    client = _FakeSsmClient(in_progress_polls=4)
    result = awsi._ssm_run(client, "i-fake", ["echo hi"], "AWS-RunShellScript", timeout=30)
    assert result["status"] == "Success"
    assert result["output"] == "done"


def test_ssm_heartbeat_backs_off_on_long_waits():
    from orchestrator.tools import aws_integration as awsi

    assert awsi._ssm_heartbeat_gap(0) == awsi._SSM_HEARTBEAT_INTERVAL
    assert awsi._ssm_heartbeat_gap(120) == 30
    assert awsi._ssm_heartbeat_gap(1200) == awsi._SSM_HEARTBEAT_MAX_INTERVAL
    assert awsi._ssm_heartbeat_gap(3600) == awsi._SSM_HEARTBEAT_MAX_INTERVAL
