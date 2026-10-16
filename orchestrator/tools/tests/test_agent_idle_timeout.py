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


@pytest.fixture(autouse=True)
def _own_sessions_file(monkeypatch, tmp_path):
    """Keep the per-folder session store out of the real ~/.aanya."""
    monkeypatch.setattr(claude_code, "_SESSIONS_FILE", tmp_path / "claude_sessions.json")
    monkeypatch.setattr(cursor_agent, "_SESSIONS_FILE", tmp_path / "cursor_sessions.json")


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


def _session_proc(seen, sid="0f5eb927-aaaa-bbbb-cccc-123456789abc", missing=False):
    def fake_popen(argv, **kw):
        seen.append(argv)
        if missing and "--resume" in argv:
            lines = ["No conversation found with session ID: " + argv[argv.index("--resume") + 1],
                     '{"type":"result","subtype":"error_during_execution","is_error":true,"num_turns":0}']
        else:
            lines = ['{"type":"system","subtype":"init","session_id":"%s"}' % sid,
                     '{"type":"result","result":"done","is_error":false}']
        return _FakeProc(lines, [0.0] * len(lines), hangs_after=False)
    return fake_popen


def test_claude_code_continues_the_folders_recent_session(monkeypatch, tmp_path):
    """Follow-ups in a project used to start cold and re-read everything. The
    folder's session from the last 6 hours is now continued on its own."""
    seen = []
    monkeypatch.setattr(claude_code.subprocess, "Popen", _session_proc(seen))
    proj = tmp_path / "proj"
    proj.mkdir()
    first = claude_code._claude_code("build it", workspace=str(proj))
    assert first.startswith("done") and "--resume" not in seen[0]
    second = claude_code._claude_code("now also add tests", workspace=str(proj))
    assert seen[1][seen[1].index("--resume") + 1] == "0f5eb927-aaaa-bbbb-cccc-123456789abc"
    assert second.startswith("[continued this folder's Claude Code session")
    claude_code._claude_code("unrelated", workspace=str(proj), fresh_session=True)
    assert "--resume" not in seen[2]


def test_claude_code_session_reuse_window_and_home(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(claude_code.subprocess, "Popen", _session_proc(seen))
    proj = tmp_path / "proj"
    proj.mkdir()
    claude_code._claude_code("a", workspace=str(proj))
    # Older than the window: fresh.
    data = claude_code._load_sessions()
    for v in data.values():
        v["updated_at"] -= 7 * 3600
    claude_code._SESSIONS_FILE.write_text(__import__("json").dumps(data))
    claude_code._claude_code("b", workspace=str(proj))
    assert "--resume" not in seen[1]
    # Switched off.
    monkeypatch.setenv("AANYA_CLAUDE_SESSION_REUSE_HOURS", "0")
    claude_code._claude_code("c", workspace=str(proj))
    assert "--resume" not in seen[2]
    monkeypatch.delenv("AANYA_CLAUDE_SESSION_REUSE_HOURS")
    # The home directory is never treated as one project.
    monkeypatch.setattr(claude_code, "_resolve_workspace", lambda ws: (str(claude_code.Path.home()), None))
    claude_code._claude_code("d")
    claude_code._claude_code("e")
    assert "--resume" not in seen[4]


def test_claude_code_missing_session_falls_back_to_fresh(monkeypatch, tmp_path):
    seen = []
    proj = tmp_path / "proj"
    proj.mkdir()
    claude_code._remember_session(str(proj), "deadbeef-0000-0000-0000-000000000000")
    monkeypatch.setattr(claude_code.subprocess, "Popen", _session_proc(seen, missing=True))
    out = claude_code._claude_code("go", workspace=str(proj))
    assert out.startswith("done")
    assert "--resume" in seen[0] and "--resume" not in seen[1]
    # An explicit id that is gone is reported, not silently replaced.
    out = claude_code._claude_code("go", workspace=str(proj), resume_session="deadbeef-0000-0000-0000-000000000001")
    assert out.startswith("error:") and "no session" in out
    assert claude_code._claude_code("x", resume_session="; rm -rf /").startswith("error:")


def test_claude_code_does_not_share_a_session_already_in_use(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(claude_code.subprocess, "Popen", _session_proc(seen))
    proj = tmp_path / "proj"
    proj.mkdir()
    claude_code._claude_code("a", workspace=str(proj))
    claude_code._IN_USE.add("0f5eb927-aaaa-bbbb-cccc-123456789abc")
    try:
        claude_code._claude_code("b", workspace=str(proj))
    finally:
        claude_code._IN_USE.clear()
    assert "--resume" not in seen[1]


# ------------------------------------------------- Cursor chat reuse
def test_cursor_continues_the_folders_recent_chat(monkeypatch, tmp_path):
    """Every Cursor call used to start a new chat and re-read the project.
    `cursor-agent -p --resume <id>` continues one; the id comes from the
    stream's init event."""
    seen = []
    monkeypatch.setattr(cursor_agent.subprocess, "Popen", _session_proc(seen))
    proj = tmp_path / "proj"
    proj.mkdir()
    first = cursor_agent._cursor_agent("build it", workspace=str(proj))
    assert first.startswith("done") and "--resume" not in seen[0]
    assert "cursor chat 0f5eb927-aaaa-bbbb-cccc-123456789abc" in first
    second = cursor_agent._cursor_agent("now also add tests", workspace=str(proj))
    assert seen[1][seen[1].index("--resume") + 1] == "0f5eb927-aaaa-bbbb-cccc-123456789abc"
    assert second.startswith("[continued this folder's Cursor chat")
    cursor_agent._cursor_agent("unrelated", workspace=str(proj), fresh_session=True)
    assert "--resume" not in seen[2]
    # An explicit id is passed through as-is; a malformed one is refused.
    cursor_agent._cursor_agent("go", workspace=str(proj), resume_session="11111111-2222-3333-4444-555555555555")
    assert seen[3][seen[3].index("--resume") + 1] == "11111111-2222-3333-4444-555555555555"
    assert cursor_agent._cursor_agent("x", resume_session="; rm -rf /").startswith("error:")


def test_cursor_chat_reuse_window_home_and_off_switch(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(cursor_agent.subprocess, "Popen", _session_proc(seen))
    proj = tmp_path / "proj"
    proj.mkdir()
    cursor_agent._cursor_agent("a", workspace=str(proj))
    data = cursor_agent._load_sessions()
    for v in data.values():
        v["updated_at"] -= 7 * 3600
    cursor_agent._SESSIONS_FILE.write_text(__import__("json").dumps(data))
    cursor_agent._cursor_agent("b", workspace=str(proj))
    assert "--resume" not in seen[1]  # older than the window: fresh
    monkeypatch.setenv("AANYA_CURSOR_SESSION_REUSE_HOURS", "0")
    cursor_agent._cursor_agent("c", workspace=str(proj))
    assert "--resume" not in seen[2]  # switched off
    monkeypatch.delenv("AANYA_CURSOR_SESSION_REUSE_HOURS")
    monkeypatch.setattr(cursor_agent, "_resolve_workspace", lambda ws: (str(cursor_agent.Path.home()), None))
    cursor_agent._cursor_agent("d")
    cursor_agent._cursor_agent("e")
    assert "--resume" not in seen[4]  # home is never one project


def test_cursor_does_not_share_a_chat_already_in_use(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(cursor_agent.subprocess, "Popen", _session_proc(seen))
    proj = tmp_path / "proj"
    proj.mkdir()
    cursor_agent._cursor_agent("a", workspace=str(proj))
    cursor_agent._IN_USE.add("0f5eb927-aaaa-bbbb-cccc-123456789abc")
    try:
        cursor_agent._cursor_agent("b", workspace=str(proj))
    finally:
        cursor_agent._IN_USE.clear()
    assert "--resume" not in seen[1]


@pytest.mark.parametrize("mod,handler", [(cursor_agent, cursor_agent._cursor_agent), (claude_code, claude_code._claude_code)])
def test_message_mid_run_reaches_the_agent_now(monkeypatch, tmp_path, mod, handler):
    """A message sent while the agent runs used to wait until it finished (one
    long step), and the work then had to be redone. Now the agent is stopped
    and the same session resumed with the message straight away."""
    from orchestrator.tasks import live_thoughts

    sid = "0f5eb927-aaaa-bbbb-cccc-123456789abc"
    seen = []

    def fake_popen(argv, **kw):
        seen.append(argv)
        init = '{"type":"system","subtype":"init","session_id":"%s"}' % sid
        if "--resume" in argv:  # the resumed run finishes
            lines = [init, '{"type":"result","result":"done with the change","is_error":false}']
            return _FakeProc(lines, [0.0, 0.0], hangs_after=False)
        return _FakeProc([init], [0.0], hangs_after=True)  # first run: still working

    monkeypatch.setattr(mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(mod, "_resolve_workspace", lambda ws: (str(tmp_path), None))
    inbox = {"items": []}
    token = live_thoughts.bind(live_thoughts.Inbox(
        pending=lambda: bool(inbox["items"]),
        drain=lambda: [inbox["items"].pop(0)] if inbox["items"] else [],
    ))
    try:
        threading.Timer(0.4, lambda: inbox["items"].append("use port 8080, not 3000")).start()
        start = time.monotonic()
        out = handler("build the server", workspace=str(tmp_path), fresh_session=True)
    finally:
        live_thoughts.reset(token)
    assert time.monotonic() - start < 5
    assert len(seen) == 2
    assert seen[1][seen[1].index("--resume") + 1] == sid
    prompt = seen[1][seen[1].index("-p") + 1]
    assert "use port 8080, not 3000" in prompt
    assert "done with the change" in out and "use port 8080, not 3000" in out


def test_no_inbox_means_no_interruption(monkeypatch, tmp_path):
    """Outside a task (or with no message) the agent runs to the end as before."""
    seen = []
    monkeypatch.setattr(cursor_agent.subprocess, "Popen", _session_proc(seen))
    out = cursor_agent._cursor_agent("build it", workspace=str(tmp_path), fresh_session=True)
    assert out.startswith("done") and len(seen) == 1
