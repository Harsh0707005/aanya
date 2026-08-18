"""Tests for the teams_local tool.

The lower-level LevelDB/Snappy/V8-deserializer readers live in
`orchestrator/tools/_teams_local/` and are exercised indirectly here by
faking the seam right above them (`snapshot.snapshot_and_read` +
`records.decode_record`) with hand-built IndexedDB key prefixes and plain
Python dicts standing in for successfully-decoded record values. This keeps
these tests hermetic (no dependency on a real local Teams installation)
while still exercising `teams_local.py`'s real classification/folding/
formatting logic end to end.
"""

from __future__ import annotations

import json

import pytest

from orchestrator.tools import registry
from orchestrator.tools import teams_local as tl
from orchestrator.tools._teams_local import records as rec


@pytest.fixture(autouse=True)
def _clear_cache():
    tl._CACHE.clear()
    yield
    tl._CACHE.clear()


# ---------------------------------------------------------------------------
# Small pure-function unit tests
# ---------------------------------------------------------------------------


def test_html_to_text_strips_tags_and_unescapes():
    assert tl._html_to_text("<p>Hello &amp; welcome</p>\r\n<p>bye</p>") == "Hello & welcome bye"


def test_html_to_text_non_string_returns_empty():
    assert tl._html_to_text(None) == ""
    assert tl._html_to_text(123) == ""


def test_fmt_ts_converts_epoch_ms():
    assert tl._fmt_ts(1700000000000) == "2023-11-14 22:13:20 UTC"


def test_fmt_ts_handles_bad_input():
    assert tl._fmt_ts(None) is None
    assert tl._fmt_ts(0) is None
    assert tl._fmt_ts("not-a-number") is None


def test_looks_like_email():
    assert tl._looks_like_email("a@b.com") is True
    assert tl._looks_like_email("not-an-email") is False
    assert tl._looks_like_email(None) is False


def test_looks_like_person_mri_filters_thread_ids():
    assert tl._looks_like_person_mri("8:orgid:abc") is True
    assert tl._looks_like_person_mri("28:bot-id") is True
    assert tl._looks_like_person_mri("19:xyz@thread.v2") is False
    assert tl._looks_like_person_mri("19:a_b@unq.gbl.spaces") is False
    assert tl._looks_like_person_mri(None) is False
    assert tl._looks_like_person_mri("") is False


def test_person_from_record_extracts_email_and_upn():
    d = {
        "mri": "8:orgid:xyz",
        "displayName": "Jane Doe",
        "$$email": "jane@example.com",
        "userPrincipalName": "jane@example.com",
        "type": "ADUser",
    }
    p = tl._person_from_record(d)
    assert p == {
        "mri": "8:orgid:xyz",
        "name": "Jane Doe",
        "email": "jane@example.com",
        "upn": "jane@example.com",
        "type": "ADUser",
    }


def test_person_from_record_requires_mri_and_name():
    assert tl._person_from_record({"displayName": "No MRI"}) is None
    assert tl._person_from_record({"mri": "8:x"}) is None


def test_person_from_record_falls_back_to_upn_as_email():
    d = {"mri": "8:x", "displayName": "Bob", "userPrincipalName": "bob@example.com"}
    p = tl._person_from_record(d)
    assert p["email"] == "bob@example.com"


def test_people_from_avatar_info_filters_non_person_entries():
    avatar_info = {
        "0": {"mri": "8:orgid:a", "displayName": "Alice", "email": "alice@example.com", "type": "ADUser"},
        "1": {"mri": "19:thread@thread.v2", "displayName": "not a person", "email": None},
    }
    people = tl._people_from_avatar_info(avatar_info)
    assert len(people) == 1
    assert people[0]["mri"] == "8:orgid:a"
    assert people[0]["email"] == "alice@example.com"


def test_people_from_avatar_info_non_dict_returns_empty():
    assert tl._people_from_avatar_info(None) == []
    assert tl._people_from_avatar_info("nope") == []


def test_conversation_from_thread_record_string_title():
    d = {
        "id": "19:conv@thread.v2",
        "lastMessageTimeUtc": 1700000000000,
        "chatTitle": "Team Chat",
        "members": {"0": {"id": "8:orgid:a"}, "1": {"id": "19:conv@thread.v2"}},
    }
    result = tl._conversation_from_thread_record(d)
    assert result is not None
    conv, people = result
    assert conv.title == "Team Chat"
    assert conv.participant_mris == {"8:orgid:a"}  # thread-id-shaped member filtered out
    assert people == []


def test_conversation_from_thread_record_rich_chat_title():
    d = {
        "id": "19:conv@thread.v2",
        "lastMessageTimeUtc": 1700000000000,
        "chatTitle": {
            "shortTitle": "Alice and Bob",
            "avatarUsersInfo": {
                "0": {"mri": "8:orgid:a", "displayName": "Alice", "email": "alice@x.com", "type": "ADUser"}
            },
        },
    }
    conv, people = tl._conversation_from_thread_record(d)
    assert conv.title == "Alice and Bob"
    assert "8:orgid:a" in conv.participant_mris
    assert people[0]["email"] == "alice@x.com"


def test_conversation_from_thread_record_falls_back_to_topic():
    d = {
        "id": "19:conv@thread.v2",
        "lastMessageTimeUtc": 1700000000000,
        "threadProperties": {"topic": "Project X"},
    }
    conv, _ = tl._conversation_from_thread_record(d)
    assert conv.title == "Project X"


def test_conversation_from_thread_record_returns_none_for_non_thread_shape():
    assert tl._conversation_from_thread_record({"foo": "bar"}) is None
    assert tl._conversation_from_thread_record({"id": "x"}) is None  # missing lastMessageTimeUtc


def test_messages_from_reply_chain_extracts_messages():
    d = {
        "conversationId": "19:conv@thread.v2",
        "replyChainId": "rc1",
        "messageMap": {
            "key1": {
                "id": "msg1",
                "sequenceId": 5,
                "originalArrivalTime": 1700000000000,
                "creator": "8:orgid:a",
                "imDisplayName": "Alice",
                "content": "<p>hello <b>world</b></p>",
                "messageType": "RichText/Html",
                "isSentByCurrentUser": True,
            }
        },
    }
    msgs = tl._messages_from_reply_chain(d)
    assert len(msgs) == 1
    m = msgs[0]
    assert m.conversation_id == "19:conv@thread.v2"
    assert m.message_id == "msg1"
    assert m.sender_name == "Alice"
    assert m.content_text == "hello world"
    assert m.is_self is True
    assert m.reply_chain_id == "rc1"


def test_messages_from_reply_chain_requires_conversation_id_and_map():
    assert tl._messages_from_reply_chain({"conversationId": "x"}) == []
    assert tl._messages_from_reply_chain({"messageMap": {}}) == []


def test_conversation_title_prefers_explicit_title():
    conv = tl._Conversation(conversation_id="c1", title="Explicit")
    assert tl._conversation_title(conv, {}, None) == "Explicit"


def test_conversation_title_falls_back_to_participant_names():
    conv = tl._Conversation(conversation_id="c1", participant_mris={"8:a", "8:b"})
    people = {"8:a": {"name": "Alice", "email": None}, "8:b": {"name": "Bob", "email": None}}
    title = tl._conversation_title(conv, people, self_mri=None)
    assert title == "Alice, Bob"


def test_conversation_title_excludes_self():
    conv = tl._Conversation(conversation_id="c1", participant_mris={"8:a", "8:self"})
    people = {"8:a": {"name": "Alice", "email": None}}
    title = tl._conversation_title(conv, people, self_mri="8:self")
    assert title == "Alice"


def test_conversation_title_no_participants():
    conv = tl._Conversation(conversation_id="c1")
    assert tl._conversation_title(conv, {}, None) == "(unnamed conversation)"


def test_conversation_title_truncates_large_groups():
    conv = tl._Conversation(conversation_id="c1", participant_mris={"8:a", "8:b", "8:c", "8:d"})
    people = {m: {"name": m, "email": None} for m in conv.participant_mris}
    title = tl._conversation_title(conv, people, None)
    assert "+1 more" in title


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def test_discover_profiles_filters_by_origin(tmp_path, monkeypatch):
    base = tmp_path / "EBWebView"
    good = base / "WV2Profile_tfw" / "IndexedDB" / "https_teams.microsoft.com_0.indexeddb.leveldb"
    bad = base / "WV2Profile_tfw" / "IndexedDB" / "https_example.sharepoint.com_0.indexeddb.leveldb"
    good.mkdir(parents=True)
    bad.mkdir(parents=True)
    pattern = str(base / "WV2Profile_*" / "IndexedDB" / "*.indexeddb.leveldb")
    monkeypatch.setattr(tl, "_CONTAINER_GLOBS", [pattern])

    profiles = tl._discover_profiles()

    assert len(profiles) == 1
    assert profiles[0].origin_host == "teams.microsoft.com"
    assert profiles[0].label == "WV2Profile_tfw"


def test_discover_profiles_empty_when_none_found(tmp_path, monkeypatch):
    monkeypatch.setattr(tl, "_CONTAINER_GLOBS", [str(tmp_path / "nope" / "*")])
    assert tl._discover_profiles() == []


# ---------------------------------------------------------------------------
# End-to-end action tests against a faked LevelDB/decode seam
# ---------------------------------------------------------------------------


def _make_key(db_id: int, os_id: int, idx_id: int, remainder: bytes = b"\x01") -> bytes:
    """Build a KeyPrefix-encoded IndexedDB user key matching
    indexeddb_keys.decode_key_prefix's real packed-width descriptor scheme."""

    def _min_bytes(n: int) -> bytes:
        length = max(1, (n.bit_length() + 7) // 8)
        return n.to_bytes(length, "big")

    db_bytes = _min_bytes(db_id)
    os_bytes = _min_bytes(os_id)
    idx_bytes = _min_bytes(idx_id)
    first = ((len(db_bytes) - 1) << 5) | ((len(os_bytes) - 1) << 2) | (len(idx_bytes) - 1)
    return bytes([first]) + db_bytes + os_bytes + idx_bytes + remainder


class _FakeSnapshot:
    def __init__(self, live: dict[bytes, bytes]):
        self.live = live
        self.error = None
        self.temp_dir = None


_THREAD_RECORD = {
    "id": "19:conv@thread.v2",
    "lastMessageTimeUtc": 1700000000000,
    "chatTitle": "Team Chat",
    "members": {"0": {"id": "8:orgid:a"}},
}
_MESSAGE_RECORD = {
    "conversationId": "19:conv@thread.v2",
    "replyChainId": "rc1",
    "messageMap": {
        "k": {
            "id": "msg1",
            "sequenceId": 1,
            "originalArrivalTime": 1700000000000,
            "creator": "8:orgid:a",
            "imDisplayName": "Alice",
            "content": "<p>hi there</p>",
            "messageType": "RichText/Html",
            "isSentByCurrentUser": True,
        }
    },
}
_PEOPLE_RECORD = {"mri": "8:orgid:a", "displayName": "Alice", "$$email": "alice@x.com", "type": "ADUser"}

_PAYLOADS = [_THREAD_RECORD, _MESSAGE_RECORD, _PEOPLE_RECORD]


def _sample_live() -> dict[bytes, bytes]:
    return {
        _make_key(1, 1, 1): b"0",
        _make_key(1, 2, 1): b"1",
        _make_key(1, 3, 1): b"2",
        # index_id != 1 (not object-store data) — must be skipped before
        # decode_record is ever called, since its payload index is bogus.
        _make_key(1, 4, 0): b"999",
    }


def _install_fake_backend(monkeypatch, live: dict[bytes, bytes], payloads: list[dict]) -> None:
    def fake_decode_record(user_key: bytes, value: bytes) -> rec.DecodedRecord:
        kp = tl.decode_key_prefix(user_key)
        idx = int(value)
        structured = payloads[idx] if idx < len(payloads) else None
        return rec.DecodedRecord(key_prefix=kp, structured=structured, decode_ok=structured is not None)

    monkeypatch.setattr(tl.snap_mod, "snapshot_and_read", lambda path: _FakeSnapshot(live))
    monkeypatch.setattr(tl.rec, "decode_record", fake_decode_record)


def _sample_profile(path: str = "/fake/profile") -> tl._Profile:
    return tl._Profile(label="WV2Profile_tfw", origin_host="teams.microsoft.com", path=path)


def test_parse_profile_end_to_end(monkeypatch):
    _install_fake_backend(monkeypatch, _sample_live(), _PAYLOADS)

    parsed = tl._parse_profile(_sample_profile())

    assert parsed.error is None
    assert "19:conv@thread.v2" in parsed.conversations
    conv = parsed.conversations["19:conv@thread.v2"]
    assert conv.title == "Team Chat"
    assert conv.message_count == 1
    assert parsed.self_mri == "8:orgid:a"
    assert parsed.self_name == "Alice"
    assert parsed.self_email == "alice@x.com"
    assert len(parsed.messages) == 1
    assert parsed.messages[0].content_text == "hi there"


def test_list_chats_end_to_end(monkeypatch):
    _install_fake_backend(monkeypatch, _sample_live(), _PAYLOADS)
    monkeypatch.setattr(tl, "_discover_profiles", lambda: [_sample_profile()])

    out = tl._teams_local(action="list_chats")
    data = json.loads(out)

    assert data["conversation_count"] == 1
    conv = data["conversations"][0]
    assert conv["title"] == "Team Chat"
    assert conv["message_count"] == 1
    assert conv["conversation_id"] == "19:conv@thread.v2"


def test_get_chat_history_by_conversation_id(monkeypatch):
    _install_fake_backend(monkeypatch, _sample_live(), _PAYLOADS)
    monkeypatch.setattr(tl, "_discover_profiles", lambda: [_sample_profile()])

    out = tl._teams_local(action="get_chat_history", conversation_id="19:conv@thread.v2")
    data = json.loads(out)

    assert data["message_count_returned"] == 1
    msg = data["messages"][0]
    assert msg["content"] == "hi there"
    assert msg["sender_name"] == "Alice"
    assert msg["sender_email"] == "alice@x.com"
    assert msg["is_self"] is True


def test_get_chat_history_by_participant_name(monkeypatch):
    _install_fake_backend(monkeypatch, _sample_live(), _PAYLOADS)
    monkeypatch.setattr(tl, "_discover_profiles", lambda: [_sample_profile()])

    out = tl._teams_local(action="get_chat_history", participant_name="alice")
    data = json.loads(out)

    assert data["conversation"]["conversation_id"] == "19:conv@thread.v2"
    assert data["messages"][0]["content"] == "hi there"


def test_get_chat_history_requires_one_argument(monkeypatch):
    out = tl._teams_local(action="get_chat_history")
    assert out.startswith("error:")


def test_get_chat_history_no_match(monkeypatch):
    _install_fake_backend(monkeypatch, _sample_live(), _PAYLOADS)
    monkeypatch.setattr(tl, "_discover_profiles", lambda: [_sample_profile()])

    out = tl._teams_local(action="get_chat_history", conversation_id="19:does-not-exist@thread.v2")
    data = json.loads(out)

    assert "error" in data


def test_search_messages_end_to_end(monkeypatch):
    _install_fake_backend(monkeypatch, _sample_live(), _PAYLOADS)
    monkeypatch.setattr(tl, "_discover_profiles", lambda: [_sample_profile()])

    out = tl._teams_local(action="search_messages", query="hi there")
    data = json.loads(out)

    assert data["match_count"] == 1
    assert data["matches"][0]["conversation_title"] == "Team Chat"
    assert data["matches"][0]["sender_name"] == "Alice"


def test_search_messages_no_match(monkeypatch):
    _install_fake_backend(monkeypatch, _sample_live(), _PAYLOADS)
    monkeypatch.setattr(tl, "_discover_profiles", lambda: [_sample_profile()])

    out = tl._teams_local(action="search_messages", query="nothing matches this")
    data = json.loads(out)

    assert data["match_count"] == 0


def test_search_messages_requires_query(monkeypatch):
    out = tl._teams_local(action="search_messages", query="")
    assert out.startswith("error:")


def test_get_status_end_to_end(monkeypatch):
    _install_fake_backend(monkeypatch, _sample_live(), _PAYLOADS)
    monkeypatch.setattr(tl, "_discover_profiles", lambda: [_sample_profile()])

    out = tl._teams_local(action="get_status")
    data = json.loads(out)

    assert data["profiles_found"] == 1
    profile_entry = data["profiles"][0]
    assert profile_entry["signed_in_as"]["email"] == "alice@x.com"
    assert profile_entry["message_count"] == 1
    assert profile_entry["conversation_count"] == 1
    assert profile_entry["account_type"] == "work/school"


def test_get_status_reports_snapshot_errors(monkeypatch):
    class _ErrorSnapshot:
        live: dict = {}
        error = "directory not found"
        temp_dir = None

    monkeypatch.setattr(tl.snap_mod, "snapshot_and_read", lambda path: _ErrorSnapshot())
    monkeypatch.setattr(tl, "_discover_profiles", lambda: [_sample_profile()])

    out = tl._teams_local(action="get_status")
    data = json.loads(out)

    assert data["profiles"][0]["error"] == "directory not found"


def test_unknown_action():
    out = tl._teams_local(action="bogus")
    assert out.startswith("error: unknown action")


def test_no_profiles_found(monkeypatch):
    monkeypatch.setattr(tl, "_discover_profiles", lambda: [])
    out = tl._teams_local(action="list_chats")
    data = json.loads(out)
    assert "error" in data


def test_account_filter_no_match(monkeypatch):
    _install_fake_backend(monkeypatch, _sample_live(), _PAYLOADS)
    monkeypatch.setattr(tl, "_discover_profiles", lambda: [_sample_profile()])

    out = tl._teams_local(action="list_chats", account="nonexistent-account-xyz")
    data = json.loads(out)

    assert "error" in data


def test_account_filter_matches_resolved_email(monkeypatch):
    _install_fake_backend(monkeypatch, _sample_live(), _PAYLOADS)
    monkeypatch.setattr(tl, "_discover_profiles", lambda: [_sample_profile()])

    out = tl._teams_local(action="list_chats", account="alice@x.com")
    data = json.loads(out)

    assert data["conversation_count"] == 1


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_tool_is_registered():
    assert "teams_local" in registry.registered_names()
    schema = registry.get_schemas(["teams_local"])[0]
    assert schema["name"] == "teams_local"
    assert schema["parameters"]["required"] == ["action"]
    props = schema["parameters"]["properties"]
    for key in ("conversation_id", "participant_name", "query", "account", "limit"):
        assert key in props
