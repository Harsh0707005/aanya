"""Phone notifications (push.py): the device store, the sender, and the tool."""
import os

import pytest

from orchestrator import push

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")

ACCOUNT = '{"project_id": "demo", "client_email": "x@demo.iam.gserviceaccount.com", "private_key": "k", "token_uri": "https://oauth2.example.test/token"}'


class _Res:
    def __init__(self, code, text=""):
        self.status_code, self.text = code, text


@pytest.fixture
def clean():
    keys = ("push-test-a", "push-test-b")
    yield keys
    for k in keys:
        for t in push.tokens_for(k):
            push.unregister(t)


def test_a_token_belongs_to_whoever_registered_it_last(clean):
    a, b = clean
    assert push.register("tok-aaaaaaaaaaaa-1", "android", user_key=a)
    assert push.tokens_for(a) == ["tok-aaaaaaaaaaaa-1"]
    assert push.register("tok-aaaaaaaaaaaa-1", "android", user_key=b)
    assert push.tokens_for(a) == [] and push.tokens_for(b) == ["tok-aaaaaaaaaaaa-1"]
    push.unregister("tok-aaaaaaaaaaaa-1", user_key=a)  # not theirs: stays
    assert push.tokens_for(b) == ["tok-aaaaaaaaaaaa-1"]


def test_nothing_is_sent_without_the_service_account(monkeypatch, clean):
    a, _ = clean
    push.register("tok-bbbbbbbbbbbb-1", user_key=a)
    monkeypatch.delenv("FIREBASE_SERVICE_ACCOUNT", raising=False)
    assert not push.configured()
    assert push.send_to_user(a, "Hi", "there") == 0


def test_send_reaches_each_phone_and_forgets_a_dead_one(monkeypatch, clean):
    a, _ = clean
    push.register("tok-live-0000000001", user_key=a)
    push.register("tok-dead-0000000002", user_key=a)
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", ACCOUNT)
    monkeypatch.setattr(push, "_access_token", lambda account: "access")
    seen = []

    def fake_post(account, access, message):
        seen.append(message)
        return _Res(404, "UNREGISTERED") if "dead" in message["token"] else _Res(200)

    monkeypatch.setattr(push, "_post", fake_post)
    sent = push.send_to_user(a, "**Flight** AI 128", "Lands at [04:20](https://example.test/x). " + "x" * 400, conversation_id="c1", kind="task")
    assert sent == 1 and len(seen) == 2
    note = seen[0]["notification"]
    assert note["title"] == "Flight AI 128"
    assert "https://" not in note["body"] and "[" not in note["body"] and len(note["body"]) <= 240
    assert seen[0]["data"] == {"kind": "task", "conversation_id": "c1"}
    assert seen[0]["android"]["notification"]["channel_id"] == "aanya"
    assert push.tokens_for(a) == ["tok-live-0000000001"]


def test_the_tool_says_so_when_there_is_nowhere_to_send(monkeypatch):
    from orchestrator.tools import notify_user

    assert notify_user._notify_user(body="").startswith("error:")
    monkeypatch.delenv("FIREBASE_SERVICE_ACCOUNT", raising=False)
    assert "not set up" in notify_user._notify_user(title="Reminder", body="Call the bank.")
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", ACCOUNT)
    monkeypatch.setattr(push, "tokens_for", lambda key: [])
    assert "No phone is registered" in notify_user._notify_user(title="Reminder", body="Call the bank.")
    monkeypatch.setattr(push, "tokens_for", lambda key: ["t"])
    monkeypatch.setattr(push, "send_to_user", lambda *a, **k: 1)
    assert notify_user._notify_user(title="Reminder", body="Call the bank.").startswith("Sent to their phone")
