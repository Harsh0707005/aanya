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
    monkeypatch.delenv("AANYA_WHATSAPP_PUBLIC", raising=False)  # invite-only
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


class _SyncThread:
    """A threading.Thread stand-in that runs the target immediately on start()."""
    def __init__(self, target=None, args=(), **kw):
        self._t, self._a = target, args

    def start(self):
        if self._t:
            self._t(*self._a)


def test_public_mode_provisions_an_account_and_runs_the_turn(monkeypatch):
    monkeypatch.setenv("AANYA_WHATSAPP_PUBLIC", "1")
    monkeypatch.setattr(agent.whatsapp_links, "user_for_number", lambda n: None)
    prov = {}
    monkeypatch.setattr(agent.whatsapp_links, "provision", lambda n: (UID, True))
    monkeypatch.setattr(agent.auth_store, "provision_user", lambda uid, email, *a, **k: prov.setdefault("email", email) or True)
    ran = {}
    monkeypatch.setattr(agent, "_run_turn", lambda uid, msg: ran.setdefault("uid", str(uid)))
    monkeypatch.setattr(agent.threading, "Thread", _SyncThread)

    agent.handle_inbound(_inbound())

    assert ran["uid"] == UID                       # the turn ran as the provisioned account
    assert prov["email"] == "wa.15551230000@whatsapp.aanya"  # account row created (best-effort)


def test_public_first_contact_welcomes_and_skips_the_brain(monkeypatch, sent):
    import orchestrator.core as core
    monkeypatch.setattr(agent.whatsapp_links, "get_link",
                        lambda uid: {"origin": "whatsapp", "welcomed": False, "onboarded": False})
    marked = {}
    monkeypatch.setattr(agent.whatsapp_links, "mark_welcomed", lambda uid: marked.setdefault("v", True))
    monkeypatch.setattr(core, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("brain must not run on welcome")))

    agent._run_turn(UID, _inbound(body="hi there"))

    assert marked.get("v") is True
    assert len(sent) == 1 and "I'm aanya" in sent[0][1] and "email" in sent[0][1].lower()


def test_onboarding_context_until_details_captured(monkeypatch, sent):
    import orchestrator.core as core
    import orchestrator.server as server
    calls = {}
    monkeypatch.setattr(core, "run", lambda q, **k: calls.update(k) or "ok")
    monkeypatch.setattr(server, "headless_excluded_tools", lambda *a, **k: set())
    monkeypatch.setattr(agent.conversations, "create_conversation", lambda *a, **k: "c1")
    monkeypatch.setattr(agent.whatsapp_links, "set_conversation_id", lambda *a, **k: None)

    # welcomed, not onboarded → onboarding context is passed, names the save tool
    monkeypatch.setattr(agent.whatsapp_links, "get_link",
                        lambda uid: {"origin": "whatsapp", "welcomed": True, "onboarded": False,
                                     "conversation_id": "c1", "contact_name": None, "contact_email": None})
    agent._run_turn(UID, _inbound(body="my name is Sam"))
    assert calls["extra_context"] and "whatsapp_contact" in calls["extra_context"]

    # onboarded → no onboarding context
    calls.clear()
    monkeypatch.setattr(agent.whatsapp_links, "get_link",
                        lambda uid: {"origin": "whatsapp", "welcomed": True, "onboarded": True,
                                     "conversation_id": "c1", "contact_name": "Sam", "contact_email": "s@x.com"})
    agent._run_turn(UID, _inbound(body="what's the weather"))
    assert calls["extra_context"] is None


def test_link_by_email_links_a_regular_account(monkeypatch):
    import orchestrator.account_merge as am
    monkeypatch.setattr(agent.whatsapp_links, "get_link", lambda uid: {"origin": "whatsapp"})
    monkeypatch.setattr(agent.auth_store, "find_user_by_email",
                        lambda e: {"id": "11111111-0000-0000-0000-000000000000",
                                   "display_name": "Parva", "is_admin": False})
    monkeypatch.setattr(agent.user_scope, "is_owner", lambda uid: False)
    linked = {}
    monkeypatch.setattr(agent.whatsapp_links, "link_to_account",
                        lambda g, t: linked.setdefault("link", (str(g), str(t))))
    monkeypatch.setattr(am, "merge_data", lambda g, t: linked.setdefault("merge", (str(g), str(t))) or {})

    status, detail = agent.link_guest_by_email(UID, "parva@example.com")
    assert status == "linked" and detail == "Parva"
    assert linked["link"][1] == "11111111-0000-0000-0000-000000000000"
    assert linked["merge"][1] == "11111111-0000-0000-0000-000000000000"


def test_link_by_email_refuses_owner_or_admin(monkeypatch):
    import orchestrator.account_merge as am
    monkeypatch.setattr(agent.whatsapp_links, "get_link", lambda uid: {"origin": "whatsapp"})
    calls = {"linked": 0}
    monkeypatch.setattr(agent.whatsapp_links, "link_to_account", lambda g, t: calls.__setitem__("linked", calls["linked"] + 1))
    monkeypatch.setattr(am, "merge_data", lambda g, t: calls.__setitem__("linked", calls["linked"] + 1) or {})

    # admin account
    monkeypatch.setattr(agent.auth_store, "find_user_by_email",
                        lambda e: {"id": "22222222-0000-0000-0000-000000000000", "is_admin": True})
    monkeypatch.setattr(agent.user_scope, "is_owner", lambda uid: False)
    assert agent.link_guest_by_email(UID, "admin@x.com")[0] == "blocked"

    # owner account
    monkeypatch.setattr(agent.auth_store, "find_user_by_email",
                        lambda e: {"id": "33333333-0000-0000-0000-000000000000", "is_admin": False})
    monkeypatch.setattr(agent.user_scope, "is_owner", lambda uid: True)
    assert agent.link_guest_by_email(UID, "owner@x.com")[0] == "blocked"

    assert calls["linked"] == 0  # never linked/merged into a protected account


def test_link_by_email_noop_when_no_account_or_not_guest(monkeypatch):
    monkeypatch.setattr(agent.whatsapp_links, "get_link", lambda uid: {"origin": "whatsapp"})
    monkeypatch.setattr(agent.auth_store, "find_user_by_email", lambda e: None)
    assert agent.link_guest_by_email(UID, "nobody@x.com") == ("none", "")
    # already a real/app account → nothing to unify
    monkeypatch.setattr(agent.whatsapp_links, "get_link", lambda uid: {"origin": "app"})
    assert agent.link_guest_by_email(UID, "whoever@x.com") == ("none", "")


def test_connect_link_is_preserved_verbatim():
    links: list[str] = []
    # web-search URLs are ignored; only connect/sign-in links are captured.
    agent._collect_connect_links('see https://example.com/news and more', links)
    assert links == []
    agent._collect_connect_links(
        '{"link": "https://connect.composio.dev/link/lk_YehgH1QhUnYJ"}', links)
    assert links == ["https://connect.composio.dev/link/lk_YehgH1QhUnYJ"]

    real = "https://connect.composio.dev/link/lk_YehgH1QhUnYJ"
    # Model garbled the domain ("composio" -> "the app connection"), TWICE:
    # both are repaired in place to the real URL; the mangled form is gone.
    mangled = ("Here's your link:\n\nhttps://connect.the app connection.dev/link/lk_YehgH1QhUnYJ\n\n"
               "Open it exactly:\nhttps://connect.the app connection.dev/link/lk_YehgH1QhUnYJ")
    fixed = agent._ensure_connect_link(mangled, links)
    assert "the app connection" not in fixed
    assert fixed.count(real) == 2

    # Model got it right: unchanged (no duplicate, no extra append).
    good = "Open this: " + real + " — done?"
    assert agent._ensure_connect_link(good, links) == good

    # Link omitted entirely → appended.
    none_ = "Open the link I just gave you and sign in."
    assert real in agent._ensure_connect_link(none_, links)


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
