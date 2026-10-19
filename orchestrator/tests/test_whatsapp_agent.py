"""WhatsApp → brain orchestration (no network, no DB).

Everything the agent touches (account lookup, send, the agent loop, device
exclusion) is monkeypatched, so these assert the wiring: unknown numbers get
exactly one notice, a known number runs AS that user through core.run and the
answer is sent back, and task-progress banners are forwarded only to the
WhatsApp user who started that task.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from orchestrator import whatsapp_agent as agent
from orchestrator import whatsapp_cloud as wa
from orchestrator.tasks.registry import TaskStatus

UID = "00000000-0000-0000-0000-0000000000aa"


@pytest.fixture
def sent(monkeypatch):
    """Capture every outbound WhatsApp send; make store_outbound a no-op."""
    out = []
    monkeypatch.setattr(wa, "send_text", lambda to, body: (out.append((wa._normalize_msisdn(to), body)) or {"messages": [{"id": "wamid.OUT"}]}))
    monkeypatch.setattr(wa, "store_outbound", lambda **k: None)
    return out


def _inbound(from_number="15551230000", body="hi"):
    return wa.InboundMessage(
        wa_message_id="wamid.IN1", from_number=from_number, timestamp="1",
        msg_type="text", body=body, raw={}, to_number="",
    )


def test_unknown_number_gets_exactly_one_notice(monkeypatch, sent):
    monkeypatch.setattr(agent.whatsapp_links, "user_for_number", lambda n: None)
    notified: set[str] = set()
    monkeypatch.setattr(agent.whatsapp_links, "was_notified", lambda n: agent.whatsapp_links.normalize(n) in notified)
    monkeypatch.setattr(agent.whatsapp_links, "mark_notified", lambda n: notified.add(agent.whatsapp_links.normalize(n)))

    agent.handle_inbound(_inbound())
    agent.handle_inbound(_inbound())  # second time: already notified

    assert len(sent) == 1
    assert sent[0][0] == "15551230000"
    assert "isn't linked" in sent[0][1]


def test_known_number_runs_as_user_and_replies(monkeypatch, sent):
    import orchestrator.core as core
    import orchestrator.server as server

    calls = {}

    def fake_run(query, **kw):
        calls["query"] = query
        calls.update(kw)
        return "  here is your answer  "

    monkeypatch.setattr(core, "run", fake_run)
    monkeypatch.setattr(server, "headless_excluded_tools", lambda *a, **k: {"screen_capture"})
    # No real conversation store: pretend none exists, then one is created.
    monkeypatch.setattr(agent.whatsapp_links, "get_link", lambda uid: {"conversation_id": None})
    monkeypatch.setattr(agent.whatsapp_links, "set_conversation_id", lambda uid, cid: None)
    monkeypatch.setattr(agent.conversations, "create_conversation", lambda title, source="tui": "conv-wa-1")

    agent._run_turn(UID, _inbound(body="what's up"))

    assert calls["query"] == "what's up"
    assert calls["manager"] is True
    assert calls["source"] == f"whatsapp:{UID}"
    assert calls["conversation_id"] == "conv-wa-1"
    assert calls["exclude_tools"] == {"screen_capture"}
    # The (stripped) answer is sent back to the sender.
    assert sent == [("15551230000", "here is your answer")]


def test_task_progress_forwarded_only_for_whatsapp_turns(monkeypatch, sent):
    monkeypatch.setattr(
        agent.whatsapp_links, "get_link",
        lambda uid: {"phone": "15551230000", "conversation_id": "conv-wa-1"},
    )
    monkeypatch.setattr(agent.manager, "format_announcement",
                        lambda kind, task, detail="": f"[{kind}] {task.title}")

    done = SimpleNamespace(user_id=UID, conversation_id="conv-wa-1",
                           status=TaskStatus.DONE, title="deploy", result="ok", error=None)
    agent._on_task_event("done", done)
    # A task from a DIFFERENT conversation (desktop/voice) must not ping WhatsApp.
    other = SimpleNamespace(user_id=UID, conversation_id="some-desktop-convo",
                            status=TaskStatus.DONE, title="other", result="ok", error=None)
    agent._on_task_event("done", other)

    assert sent == [("15551230000", "[done] deploy")]


def test_stale_slow_after_terminal_is_dropped(monkeypatch, sent):
    monkeypatch.setattr(
        agent.whatsapp_links, "get_link",
        lambda uid: {"phone": "15551230000", "conversation_id": "c1"},
    )
    monkeypatch.setattr(agent.manager, "format_announcement",
                        lambda kind, task, detail="": "still working")
    task = SimpleNamespace(user_id=UID, conversation_id="c1",
                           status=TaskStatus.DONE, title="t", result="ok", error=None)
    agent._on_task_event("slow", task)  # task already done → drop
    assert sent == []


def test_webhook_routes_to_registered_handler(monkeypatch):
    # No DB → store_inbound returns True (treated as newly inserted).
    monkeypatch.delenv("DATABASE_URL", raising=False)
    got = []
    wa.set_message_handler(lambda msg: got.append(msg))
    try:
        payload = {
            "entry": [{"changes": [{"value": {
                "messages": [{"from": "15551230000", "id": "wamid.X", "timestamp": "1",
                              "type": "text", "text": {"body": "hey"}}],
            }}]}]
        }
        summary = wa.handle_webhook(payload)
    finally:
        wa.set_message_handler(None)
    assert len(got) == 1 and got[0].body == "hey"
    assert summary["replies_queued"] == 1
