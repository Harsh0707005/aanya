"""A background task reports only into its own conversation's /ask/stream.

Before: a worker conversation 1 started reported into conversation 2's stream
whenever conversation 2's reply was open, and the desktop app then showed
conversation 1's result inside conversation 2.
"""
from types import SimpleNamespace

from orchestrator import activity, server


def _session(conv, noted=()):
    s = activity.ActivitySession()
    s.conversation_id = conv
    for t in noted:
        s.note_task(t)
    return s


def test_task_from_another_conversation_is_not_this_streams():
    task = SimpleNamespace(id="t1", conversation_id="conv-1")
    assert server._task_for_stream(task, _session("conv-1")) is True
    assert server._task_for_stream(task, _session("conv-2")) is False


def test_task_without_a_conversation_only_if_this_request_noted_it():
    task = SimpleNamespace(id="t9", conversation_id=None)
    assert server._task_for_stream(task, _session("conv-2")) is False
    assert server._task_for_stream(task, _session("conv-2", noted=["t9"])) is True


def test_stream_without_a_conversation_keeps_old_behaviour():
    task = SimpleNamespace(id="t1", conversation_id="conv-1")
    assert server._task_for_stream(task, _session(None)) is True
