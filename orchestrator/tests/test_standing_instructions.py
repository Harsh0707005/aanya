"""What the person says mid-work reaches the work, and a reviewer recheck
doesn't throw the work away.

From a real run: the person said "I'm going AFK, take decisions yourself",
then a supervisor-started worker stopped 40 minutes to ask a question; the
person had approved deleting a server a worker's brief protected, the
reviewer flagged the deletion, and the recheck's short reply about it
replaced the whole benchmark report.
"""

from datetime import datetime, timedelta, timezone

from orchestrator import conversations
from orchestrator.memory import history

T0 = datetime(2026, 10, 17, 3, 17, tzinfo=timezone.utc)


def _rows():
    return [
        {"query": "build the swarm POC", "source": "api", "created_at": T0},
        {"query": "delete msp-server, not needed", "source": "api", "created_at": T0 + timedelta(minutes=32)},
        {"query": "I'm going AFK, decide yourself", "source": "api", "created_at": T0 + timedelta(minutes=40)},
        {"query": "worker brief", "source": "task:t1:build", "created_at": T0 + timedelta(hours=5)},
    ]


def test_user_messages_since_skips_work_rows_and_older_messages(monkeypatch):
    monkeypatch.setattr(conversations, "conversation_exchanges", lambda cid: _rows())
    since = (T0 + timedelta(minutes=1)).timestamp()
    assert history.user_messages_since("c1", since) == [
        "delete msp-server, not needed", "I'm going AFK, decide yourself"]
    assert history.user_messages_since(None, 0) == []


def test_question_check_sees_the_persons_own_messages_when_the_window_is_full(monkeypatch):
    from orchestrator import user_input
    from orchestrator.memory import retrieval
    from orchestrator.providers.base import Message

    notes = [Message(role="assistant", content=f"[Background task {i} completed: long result]") for i in range(8)]
    monkeypatch.setattr(history, "turns_for_conversation", lambda cid: notes)
    monkeypatch.setattr(conversations, "conversation_exchanges", lambda cid: _rows())
    monkeypatch.setattr(retrieval, "relevant_memories", lambda *a, **k: "")
    ctx = user_input._context_for("which credential should I use?", "c1")
    assert "Earlier, the person said:" in ctx
    assert "I'm going AFK, decide yourself" in ctx


def test_a_worker_question_check_gets_longer(monkeypatch):
    from orchestrator import user_input
    from orchestrator.memory import scratchpad
    from orchestrator.tools import ask_user

    seen = {}

    def fake_needs(payload, cid, timeout_s=8.0):
        seen["timeout"] = timeout_s
        return False, "the obvious default"

    monkeypatch.setattr(user_input, "needs_person", fake_needs)
    monkeypatch.setattr(user_input, "pending", lambda cid: [])
    tok = scratchpad._current_key.set("task:t3:rebench")
    try:
        out = ask_user._ask_user("Which credential?", options=["a", "b"])
    finally:
        scratchpad._current_key.reset(tok)
    assert "Not asked" in out and seen["timeout"] == 30.0


def test_recheck_note_keeps_the_report():
    from orchestrator.tasks.review import _keep_report

    report = "## Verdict\n" + "measured numbers " * 200
    kept = _keep_report("The concern doesn't apply: the person asked for that deletion.", report)
    assert kept.startswith("The concern doesn't apply")
    assert report.strip() in kept
    full = "corrected report " * 150
    assert _keep_report(full, report) == full.strip()
    assert _keep_report("", report) == report
    assert _keep_report("(cancelled)", report) == report


def test_reviewer_is_told_what_the_person_said_after_the_task_started(monkeypatch):
    from orchestrator import core
    from orchestrator.tasks import review, runner

    reviewed = []

    def fake_core_run(query, **kw):
        kw["on_tool_start"]("claude_code")
        return "done"

    monkeypatch.setattr(core, "run", fake_core_run)
    monkeypatch.setattr(runner, "_worker_attachments", lambda s, c: [])
    monkeypatch.setattr(runner, "_persist", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_persist_chat_trail", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_emit", lambda *a, **k: None)
    monkeypatch.setattr(review, "review", lambda req, res: reviewed.append(req) or ("ok", "", ""))
    monkeypatch.setattr(history, "user_messages_since", lambda cid, since, limit=10: ["delete msp-server, not needed"])
    task = runner._registry.create("swarm", "build it; never touch msp-server", conversation_id="c1")
    runner._run_task_body(task, voice=False)
    assert "delete msp-server, not needed" in reviewed[0]
    assert "overrides the brief" in reviewed[0]


def test_supervisor_snapshot_carries_later_instructions(monkeypatch):
    from orchestrator.tasks import supervisor

    monkeypatch.setattr(conversations, "conversation_exchanges", lambda cid: _rows())
    m = supervisor.Mission(id="m1", request="build the swarm POC", conversation_id="c1",
                           user_id=None, started=T0.timestamp())
    snap = supervisor._snapshot(m, [])
    assert "What the user said after the request" in snap
    assert "I'm going AFK, decide yourself" in snap
    assert "  - build the swarm POC" not in snap
    assert "Carry the user's standing" in supervisor._SYSTEM
