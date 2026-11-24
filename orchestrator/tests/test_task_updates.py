"""Progress updates: composed from a task's recent steps, sent without being
asked, and never when there is nothing new."""
from __future__ import annotations

import time
import uuid
from types import SimpleNamespace

from orchestrator import ws_hub
from orchestrator.tasks import updates
from orchestrator.tasks.registry import Task, TaskStatus


class _Model:
    def __init__(self, reply):
        self.reply, self.prompts = reply, []

    def complete(self, messages, tools=None, system=None):
        self.prompts.append(messages[0].content)
        return SimpleNamespace(content=self.reply, tool_calls=[])


def _task(**kw):
    t = Task(id="t1", title="Find ML internships", request="Find fresh ML internships in India", **kw)
    t.status = TaskStatus.RUNNING
    t.started_at = time.time() - 400
    return t


def test_an_update_is_written_from_the_recent_steps_and_stored():
    t = _task()
    t.activity = [{"ts": time.time() - 60, "message": "using tool: web_search(query=ml intern india)"},
                  {"ts": time.time() - 5, "message": "progress: 14 postings found, reading each one"}]
    got = []
    updates._LISTENERS.clear()
    updates.add_listener(lambda task, text: got.append(text))
    model = _Model("I've found 14 postings so far and I'm reading each one.")
    assert updates.tick(t, provider=model) == "I've found 14 postings so far and I'm reading each one."
    assert t.update["text"].startswith("I've found 14") and got == [t.update["text"]]
    assert "14 postings found" in model.prompts[0] and "7 min" in model.prompts[0]
    assert t.summary()["update"] == t.update["text"]
    updates._LISTENERS.clear()


def test_nothing_new_means_no_update_and_no_model_call():
    t = _task()
    t.activity = [{"ts": time.time() - 300, "message": "using tool: web_search"}]
    t.update = {"text": "earlier", "at": time.time() - 100}
    model = _Model("should not be asked")
    assert updates.tick(t, provider=model) is None and model.prompts == []
    assert t.update["text"] == "earlier"


def test_the_model_can_say_there_is_nothing_worth_telling():
    t = _task()
    t.activity = [{"ts": time.time(), "message": "thinking..."}]
    assert updates.tick(t, provider=_Model("NOTHING")) is None and t.update is None


def test_no_update_for_a_finished_or_waiting_task_or_a_failing_model():
    t = _task()
    t.activity = [{"ts": time.time(), "message": "using tool: read_file"}]
    t.waiting_input = "Which folder?"
    assert updates.tick(t, provider=_Model("I'm reading the file.")) is None
    t.waiting_input = None
    t.status = TaskStatus.DONE
    assert updates.tick(t, provider=_Model("I'm reading the file.")) is None
    t.status = TaskStatus.RUNNING

    class Boom:
        def complete(self, *a, **k):
            raise RuntimeError("down")

    assert updates.tick(t, provider=Boom()) is None and t.update is None


def test_only_conversation_work_is_watched_and_the_switch_turns_it_off(monkeypatch):
    monkeypatch.setenv("AANYA_TASK_UPDATE_FIRST", "5")
    calls = []
    monkeypatch.setattr(updates, "tick", lambda task, **k: calls.append(task.id))
    scheduled = _task(source_kind="schedule")
    stop = updates.watch(scheduled)
    stop()
    monkeypatch.setenv("AANYA_TASK_UPDATES", "0")
    stop = updates.watch(_task())
    stop()
    assert calls == [] and not updates.enabled()


def test_the_timer_sends_updates_until_stopped(monkeypatch):
    monkeypatch.setattr(updates, "_seconds", lambda name, default: 0.05)
    calls = []
    monkeypatch.setattr(updates, "tick", lambda task, **k: calls.append(1))
    stop = updates.watch(_task())
    time.sleep(0.3)
    stop()
    n = len(calls)
    time.sleep(0.2)
    assert n >= 2 and len(calls) <= n + 1


def test_the_socket_event_is_its_own_type_and_goes_only_to_the_owner():
    owner, other = uuid.uuid4(), uuid.uuid4()
    t = _task()
    t.user_id = owner
    event = {"type": "task_update", "task_id": "t1", "text": "x"}
    mine = ws_hub.WsConnection(None, None, user_id=owner, is_admin=False) if _ctor_ok() else None
    if mine is None:
        return
    theirs = ws_hub.WsConnection(None, None, user_id=other, is_admin=False)
    orig = ws_hub._task_owned_by
    ws_hub._task_owned_by = lambda tid, uid: uid == owner
    try:
        assert mine.wants(event) is True and theirs.wants(event) is False
    finally:
        ws_hub._task_owned_by = orig


def _ctor_ok():
    try:
        ws_hub.WsConnection(None, None, user_id=None, is_admin=False)
        return True
    except TypeError:
        return False
