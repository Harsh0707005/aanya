"""After repeated ssm_run_command calls on one box, aanya is told once to open a
persistent terminal session instead (core._RemoteSessionNudge), and the manager
prompt tells it to brief workers that way."""
from orchestrator import core
from orchestrator.providers.base import ToolCall
from orchestrator.system_prompt import load_system_prompt


def _ssm(instance="i-abc", action="ssm_run_command"):
    return ToolCall(id="x", name="aws_integration",
                    arguments={"action": action, "instance_id": instance, "commands": ["uptime"]})


def test_nudges_once_after_threshold_per_instance():
    n = core._RemoteSessionNudge()
    for _ in range(core._SSM_CALLS_BEFORE_NUDGE - 1):
        n.note(_ssm())
        assert n.take() is None
    n.note(_ssm())
    note = n.take()
    assert note and "ssm_session_command" in note and "terminal" in note and "i-abc" in note
    for _ in range(5):
        n.note(_ssm())
        assert n.take() is None  # once per instance
    for _ in range(core._SSM_CALLS_BEFORE_NUDGE):
        n.note(_ssm("i-other"))
    assert "i-other" in (n.take() or "")


def test_other_calls_do_not_count():
    n = core._RemoteSessionNudge()
    for _ in range(10):
        n.note(_ssm(action="ssm_session_command"))
        n.note(_ssm(action="ec2_list_instances"))
        n.note(ToolCall(id="y", name="run_shell", arguments={"command": "ls"}))
    assert n.take() is None


def test_manager_prompt_steers_briefs_to_a_persistent_session():
    text = load_system_prompt(manager=True)
    assert "ONE persistent shell" in text and "ssm_session_command" in text
