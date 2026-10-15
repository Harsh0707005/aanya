"""aanya hands focus back to the user's app after a background action."""
from orchestrator import macos_focus


def test_focus_is_handed_back_when_an_action_steals_it(monkeypatch):
    reads = iter([501, 777])
    activated = []
    monkeypatch.setattr(macos_focus, "_enabled", lambda: True)
    monkeypatch.setattr(macos_focus, "frontmost_pid", lambda: next(reads))
    monkeypatch.setattr(macos_focus, "activate_pid", activated.append)
    with macos_focus.user_keeps_focus(culprit=lambda pid: pid == 777):
        pass
    assert activated == [501]


def test_a_switch_the_user_made_during_the_step_is_left_alone(monkeypatch):
    # aanya (501) was in front when a slow page load started; the user moved to
    # Safari (900) meanwhile. That is not aanya's browser: nothing is undone.
    reads = iter([501, 900])
    activated = []
    monkeypatch.setattr(macos_focus, "_enabled", lambda: True)
    monkeypatch.setattr(macos_focus, "frontmost_pid", lambda: next(reads))
    monkeypatch.setattr(macos_focus, "activate_pid", activated.append)
    with macos_focus.user_keeps_focus(culprit=lambda pid: pid == 777):
        pass
    assert activated == []


def test_nothing_happens_when_focus_did_not_move(monkeypatch):
    activated = []
    monkeypatch.setattr(macos_focus, "_enabled", lambda: True)
    monkeypatch.setattr(macos_focus, "frontmost_pid", lambda: 501)
    monkeypatch.setattr(macos_focus, "activate_pid", activated.append)
    with macos_focus.user_keeps_focus(culprit=lambda pid: True):
        pass
    assert activated == []


def test_opt_out_and_bad_pid(monkeypatch):
    monkeypatch.setenv("AANYA_BROWSER_FOREGROUND", "1")
    assert macos_focus._enabled() is False
    ran = []
    monkeypatch.setattr(macos_focus, "_run", ran.append)
    macos_focus.activate_pid("1; rm -rf /")
    assert ran == []


def test_launch_app_leaves_a_running_app_in_the_background(monkeypatch):
    from orchestrator.tools import desktop_control as dc

    monkeypatch.setattr(dc, "_require_frameworks", lambda: None)
    monkeypatch.setattr(dc, "_resolve_app", lambda name: {"name": "Slack", "pid": 42})
    called = []
    monkeypatch.setattr(dc, "_activate_pid", lambda pid: called.append(pid) or True)
    out = dc._act_launch_app(app_name="Slack")
    assert "left in the background" in out
    assert called == []
