"""cursor_agent / claude_code used to kill at a flat 900s regardless of
whether the subprocess was still working.

Real incident: claude-code was mid-`editing .env.example` — genuinely
producing output — when the clock ran out and the call was reported as
"failed". Replaced with an IDLE timeout (killed only after a stretch with NO
new output at all) plus a generous absolute ceiling as a safety net against
something that keeps printing forever without ever finishing.

Hitting idle/total now asks the default LLM whether the process looks stuck
before killing (see timeout_inspector). These tests force a STUCK verdict so
they exercise the kill path without a live provider call.
"""

import threading
import time

import pytest

import orchestrator.tools.claude_code as claude_code
import orchestrator.tools.cursor_agent as cursor_agent
from orchestrator.timeout_inspector import InspectionResult


class _FakeProc:
    """Stands in for subprocess.Popen's return value. Emits `lines`, each
    after its matching `delays` entry (seconds).

    If `hangs_after=True` (the default), the fake process is still "running"
    once all scripted lines are sent, and only exits when kill()ed — this is
    what a genuinely hung/idle subprocess looks like, and is what should
    trigger a timeout.

    If `hangs_after=False`, the generator returns (closing stdout, exactly
    like a real process exiting) right after its last scripted line — this is
    what a subprocess that FINISHED normally looks like, and must NOT trigger
    a timeout just because nothing more ever arrives on stdout.
    """

    def __init__(self, lines, delays, hangs_after=True):
        self._lines = lines
        self._delays = delays
        self._hangs_after = hangs_after
        self._killed = threading.Event()
        self._exited = threading.Event()
        self.returncode = None
        self.stdout = self._iter_stdout()

    def _iter_stdout(self):
        for line, delay in zip(self._lines, self._delays):
            end = time.monotonic() + delay
            while time.monotonic() < end:
                if self._killed.is_set():
                    return
                time.sleep(0.02)
            yield line
        if not self._hangs_after:
            self.returncode = 0
            self._exited.set()
            return
        while not self._killed.is_set():
            time.sleep(0.02)

    def poll(self):
        if self._killed.is_set() or self._exited.is_set():
            return self.returncode
        return None

    def kill(self):
        self.returncode = -9
        self._killed.set()

    def wait(self):
        while not (self._killed.is_set() or self._exited.is_set()):
            time.sleep(0.01)


# (module, handler, popen_target, result_event_shape)
_TARGETS = [
    (cursor_agent, cursor_agent._cursor_agent, '{"type":"result","result":"done","is_error":false}'),
    (claude_code, claude_code._claude_code, '{"type":"result","result":"done","is_error":false}'),
]


def _stuck(_ctx, provider=None, llm_timeout_seconds=45.0):
    return False, InspectionResult(stuck=True, reason="test forced stuck")


def _progress(_ctx, provider=None, llm_timeout_seconds=45.0):
    return True, InspectionResult(stuck=False, reason="test forced progress")


def _patch(monkeypatch, mod, lines, delays, idle=1.0, total=10.0, hangs_after=True, inspector=_stuck):
    monkeypatch.setattr(mod, "_IDLE_TIMEOUT_SECONDS", idle)
    monkeypatch.setattr(mod, "_MAX_TOTAL_SECONDS", total)
    monkeypatch.setattr(
        mod.subprocess, "Popen", lambda *a, **kw: _FakeProc(lines, delays, hangs_after=hangs_after)
    )
    monkeypatch.setattr(mod, "_resolve_workspace", lambda ws: (".", None))
    monkeypatch.setattr(mod, "should_extend", inspector)


@pytest.mark.parametrize("mod,handler,result_line", _TARGETS)
def test_idle_kill_fires_when_output_genuinely_stops(monkeypatch, mod, handler, result_line):
    """One line, then genuine silence past the idle window (the process is
    still 'running' but never sends more) — must be killed and labelled as an
    idle timeout, not a generic one."""
    _patch(
        monkeypatch, mod,
        lines=['{"type":"assistant","message":{"content":[]}}'], delays=[0.0],
        idle=0.6, total=10.0, hangs_after=True,
    )
    out = handler("do something")
    assert "produced no output for" in out
    assert "inspector judged it stuck" in out


@pytest.mark.parametrize("mod,handler,result_line", _TARGETS)
def test_continuous_activity_survives_past_the_old_flat_timeout(monkeypatch, mod, handler, result_line):
    """The actual point of the fix: steady output for LONGER than the idle
    window must NOT be killed — it must reach the real result. The process
    exits normally (closes stdout) right after its last line, exactly like a
    real subprocess finishing — so reaching the result must not then ALSO
    need an idle timeout to end the call."""
    n = 8
    lines = ['{"type":"assistant","message":{"content":[]}}'] * n + [result_line]
    delays = [0.15] * n + [0.15]  # each gap well under the 0.6s idle window
    _patch(monkeypatch, mod, lines=lines, delays=delays, idle=0.6, total=10.0, hangs_after=False)
    out = handler("do something")
    assert out == "done", f"a genuinely active run was killed instead of finishing: {out!r}"


@pytest.mark.parametrize("mod,handler,result_line", _TARGETS)
def test_absolute_ceiling_still_fires_despite_continuous_activity(monkeypatch, mod, handler, result_line):
    """The safety net: something that never goes idle but also never
    finishes must still be stopped eventually — after the inspector says stuck."""
    lines = ['{"type":"assistant","message":{"content":[]}}'] * 100
    delays = [0.05] * 100  # keeps resetting the idle clock forever
    _patch(monkeypatch, mod, lines=lines, delays=delays, idle=5.0, total=0.6, hangs_after=True)
    started = time.monotonic()
    out = handler("do something")
    elapsed = time.monotonic() - started
    assert "ran past" in out
    assert "inspector judged it stuck" in out
    assert elapsed < 3.0, f"took {elapsed:.1f}s to enforce a 0.6s ceiling"


@pytest.mark.parametrize("mod,handler,result_line", _TARGETS)
def test_progress_verdict_extends_instead_of_killing(monkeypatch, mod, handler, result_line):
    """If the inspector says PROGRESS, the process must keep running and be
    allowed to finish after the original idle window."""
    lines = [
        '{"type":"assistant","message":{"content":[]}}',
        result_line,
    ]
    # First line immediate; result arrives after what WOULD have been an idle
    # kill (0.5s) if we hadn't extended — 0.9s total from start.
    delays = [0.0, 0.9]
    _patch(
        monkeypatch, mod,
        lines=lines, delays=delays,
        idle=0.5, total=10.0, hangs_after=False,
        inspector=_progress,
    )
    out = handler("do something")
    assert out == "done", f"progress extension should have let it finish: {out!r}"


@pytest.mark.parametrize("mod,handler,result_line", _TARGETS)
def test_cancel_still_takes_priority_over_the_new_timeouts(monkeypatch, mod, handler, result_line):
    _patch(
        monkeypatch, mod,
        lines=['{"type":"assistant","message":{"content":[]}}'], delays=[0.0],
        idle=5.0, total=10.0, hangs_after=True,
    )
    cancel_event = threading.Event()
    threading.Thread(target=lambda: (time.sleep(0.15), cancel_event.set()), daemon=True).start()
    out = handler("do something", cancel_event=cancel_event)
    assert out == "(cancelled)"


def test_idle_timeout_is_shorter_than_the_old_flat_kill_would_have_needed():
    """Sanity check on the actual configured values, not just the mechanism —
    a regression that quietly set idle back to 900 would defeat the fix even
    though the logic above still passes."""
    assert cursor_agent._IDLE_TIMEOUT_SECONDS < 900
    assert claude_code._IDLE_TIMEOUT_SECONDS < 900
    assert cursor_agent._MAX_TOTAL_SECONDS >= 900  # ceiling should be MORE forgiving than the old flat cap
    assert claude_code._MAX_TOTAL_SECONDS >= 900


def test_claude_code_waiting_on_its_background_task_is_not_killed(monkeypatch):
    """Real incidents (5 in two weeks, 15-65 min each): Claude Code backgrounded
    a long render, ended its turn "waiting for the completion notification",
    and printed nothing until the render finished. The idle check called that
    stuck and killed it, and aanya redid the work in a fresh session. While the
    stream says a background task is pending, silence is waiting, so the run
    must survive and return the result the CLI produces when the task ends."""
    lines = [
        '{"type":"system","subtype":"background_tasks_changed","tasks":[{"task_id":"b1"}]}',
        '{"type":"result","subtype":"success","result":"Running in background; I\'ll report when it finishes.","is_error":false}',
        '{"type":"system","subtype":"background_tasks_changed","tasks":[]}',
        '{"type":"result","subtype":"success","result":"render finished, all checks pass","is_error":false}',
    ]
    _patch(
        monkeypatch, claude_code, lines=lines, delays=[0.0, 0.0, 2.0, 0.0],
        idle=0.6, total=10.0, hangs_after=False,
    )
    assert claude_code._claude_code("render the film") == "render finished, all checks pass"


def test_claude_code_silence_after_background_task_ends_is_still_idle(monkeypatch):
    """Once the background list is empty again, ordinary idle rules apply."""
    lines = [
        '{"type":"system","subtype":"background_tasks_changed","tasks":[{"task_id":"b1"}]}',
        '{"type":"system","subtype":"background_tasks_changed","tasks":[]}',
    ]
    _patch(monkeypatch, claude_code, lines=lines, delays=[0.0, 0.0], idle=0.6, total=10.0, hangs_after=True)
    assert "produced no output for" in claude_code._claude_code("do something")


def test_claude_code_reports_its_session_and_can_resume_it(monkeypatch):
    """Follow-ups used to start a fresh session that re-read the brief and the
    project. The result now names the session, and resume_session continues it."""
    seen = {}

    def fake_popen(argv, **kw):
        seen["argv"] = argv
        return _FakeProc(
            ['{"type":"system","subtype":"init","session_id":"0f5eb927-aaaa-bbbb-cccc-123456789abc"}',
             '{"type":"result","result":"done","is_error":false}'],
            [0.0, 0.0], hangs_after=False,
        )

    monkeypatch.setattr(claude_code.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(claude_code, "_resolve_workspace", lambda ws: (".", None))
    out = claude_code._claude_code("build it")
    assert out.startswith("done")
    assert 'resume_session="0f5eb927-aaaa-bbbb-cccc-123456789abc"' in out
    assert "--resume" not in seen["argv"]

    claude_code._claude_code("finish the last step", resume_session="0f5eb927-aaaa-bbbb-cccc-123456789abc")
    i = seen["argv"].index("--resume")
    assert seen["argv"][i + 1] == "0f5eb927-aaaa-bbbb-cccc-123456789abc"
    assert claude_code._claude_code("x", resume_session="; rm -rf /").startswith("error:")
