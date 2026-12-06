"""Editing a message starts a new version; the old one stays switchable."""
import pytest

from orchestrator import conversations, logging_store


@pytest.fixture
def conv(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost:5432/agent_test")
    cid = conversations.create_conversation("edit test")
    if not cid:
        pytest.skip("no database")
    yield cid
    conversations.delete_conversation(cid)


def _log(cid, q, a="ok", source=None):
    return logging_store.log_exchange("p", "m", q, a, source=source, conversation_id=cid)


def _queries(cid):
    return [e["query"] for e in conversations.conversation_exchanges(cid) if not (e.get("source") or "").startswith("task:")]


def test_edit_hides_old_message_and_what_followed(conv):
    a = _log(conv, "first")
    b = _log(conv, "second")
    _log(conv, "third")
    assert _queries(conv) == ["first", "second", "third"]
    assert conversations.rewind_for_edit(conv, b)
    c2 = _log(conv, "second edited")
    assert _queries(conv) == ["first", "second edited"]
    ex = {e["id"]: e for e in conversations.conversation_exchanges(conv)}
    assert ex[c2]["version_ids"] == [b, c2] and ex[c2]["version_index"] == 2
    # switch back to the original version, with its later turns
    assert conversations.switch_version(conv, b)
    assert _queries(conv) == ["first", "second", "third"]
    # a new message continues the version being shown
    _log(conv, "fourth")
    assert _queries(conv) == ["first", "second", "third", "fourth"]
    assert a


def test_edit_first_message_and_helpers_follow_their_version(conv):
    a = _log(conv, "first")
    _log(conv, "dispatch", source=None)
    conversations.rewind_for_edit(conv, a)
    _log(conv, "first v2")
    assert _queries(conv) == ["first v2"]
    assert not conversations.rewind_for_edit(conv, 999999999)
