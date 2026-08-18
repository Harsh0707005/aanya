"""Hermetic tests for the whatsapp_local offline chat reader.

Uses a mock ChatStorage.sqlite with the macOS Core Data table layout — no
real WhatsApp install is required. Verifies each action plus the safety
contract (copy sqlite+wal to /tmp, open mode=ro, refuse write SQL).
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from orchestrator.tools import registry
from orchestrator.tools import whatsapp_local as wa

# Cocoa timestamp for 2023-11-14 22:13:20 UTC (unix 1700000000).
_COCOA_A = 1700000000 - wa._COCOA_EPOCH  # 721692800
_COCOA_B = _COCOA_A + 3600
_COCOA_C = _COCOA_A + 7200


def _parse(raw: str) -> dict:
    assert not raw.startswith("error:"), raw
    return json.loads(raw)


def _wa_home(tmp_path: Path) -> Path:
    shared = (
        tmp_path
        / "Library"
        / "Group Containers"
        / "group.net.whatsapp.WhatsApp.shared"
    )
    shared.mkdir(parents=True)
    return tmp_path


def _create_schema(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE ZWACHATSESSION (
            Z_PK INTEGER PRIMARY KEY,
            ZARCHIVED INTEGER,
            ZHIDDEN INTEGER,
            ZMESSAGECOUNTER INTEGER,
            ZREMOVED INTEGER,
            ZSESSIONTYPE INTEGER,
            ZUNREADCOUNT INTEGER,
            ZGROUPINFO INTEGER,
            ZLASTMESSAGEDATE TIMESTAMP,
            ZCONTACTJID VARCHAR,
            ZLASTMESSAGETEXT VARCHAR,
            ZPARTNERNAME VARCHAR
        );
        CREATE TABLE ZWAMESSAGE (
            Z_PK INTEGER PRIMARY KEY,
            ZISFROMME INTEGER,
            ZMESSAGETYPE INTEGER,
            ZCHATSESSION INTEGER,
            ZGROUPMEMBER INTEGER,
            ZMEDIAITEM INTEGER,
            ZMESSAGEDATE TIMESTAMP,
            ZFROMJID VARCHAR,
            ZPUSHNAME VARCHAR,
            ZTEXT VARCHAR,
            ZTOJID VARCHAR
        );
        CREATE TABLE ZWAPROFILEPUSHNAME (
            Z_PK INTEGER PRIMARY KEY,
            ZJID VARCHAR,
            ZPUSHNAME VARCHAR
        );
        CREATE TABLE ZWAGROUPMEMBER (
            Z_PK INTEGER PRIMARY KEY,
            ZCHATSESSION INTEGER,
            ZCONTACTNAME VARCHAR,
            ZMEMBERJID VARCHAR
        );
        CREATE TABLE ZWAMEDIAITEM (
            Z_PK INTEGER PRIMARY KEY,
            ZMESSAGE INTEGER,
            ZMEDIALOCALPATH VARCHAR,
            ZTITLE VARCHAR
        );
        CREATE TABLE ZWAADDRESSBOOKCONTACT (
            Z_PK INTEGER PRIMARY KEY,
            ZWHATSAPPID VARCHAR,
            ZFULLNAME VARCHAR
        );
        """
    )


def _seed(con: sqlite3.Connection) -> None:
    con.execute(
        "INSERT INTO ZWACHATSESSION VALUES (1,0,0,3,0,0,2,NULL,?,?, 'hello last', 'Alice Smith')",
        (_COCOA_C, "15551230000@s.whatsapp.net"),
    )
    con.execute(
        "INSERT INTO ZWACHATSESSION VALUES (2,0,0,2,0,1,0,10,?,?, 'group ping', 'Weekend Plans')",
        (_COCOA_B, "120363000000000001@g.us"),
    )
    con.execute(
        "INSERT INTO ZWACHATSESSION VALUES (3,1,0,1,0,0,0,NULL,?,?, 'old', 'Bob Jones')",
        (_COCOA_A, "15551239999@s.whatsapp.net"),
    )
    con.executemany(
        "INSERT INTO ZWAMESSAGE "
        "(Z_PK,ZISFROMME,ZMESSAGETYPE,ZCHATSESSION,ZGROUPMEMBER,ZMEDIAITEM,"
        "ZMESSAGEDATE,ZFROMJID,ZPUSHNAME,ZTEXT,ZTOJID) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            (1, 0, 0, 1, None, None, _COCOA_A, "15551230000@s.whatsapp.net", "Alice", "hey there", None),
            (2, 1, 0, 1, None, None, _COCOA_B, None, None, "hello Alice", "15551230000@s.whatsapp.net"),
            (3, 0, 0, 1, None, None, _COCOA_C, "15551230000@s.whatsapp.net", "Alice", "see you at 5", None),
            (4, 0, 0, 2, 1, None, _COCOA_A, "15550001111@s.whatsapp.net", None, "who's bringing snacks", None),
            (5, 1, 1, 2, None, 1, _COCOA_B, None, None, None, None),
            (6, 0, 0, 3, None, None, _COCOA_A, "15551239999@s.whatsapp.net", "Bob", "archived hello", None),
        ],
    )
    con.execute(
        "INSERT INTO ZWAGROUPMEMBER (Z_PK, ZCHATSESSION, ZCONTACTNAME, ZMEMBERJID) "
        "VALUES (1, 2, 'Charlie', '15550001111@s.whatsapp.net')"
    )
    con.execute(
        "INSERT INTO ZWAMEDIAITEM (Z_PK, ZMESSAGE, ZMEDIALOCALPATH, ZTITLE) "
        "VALUES (1, 5, 'Media/photo.jpg', NULL)"
    )
    con.execute(
        "INSERT INTO ZWAPROFILEPUSHNAME (Z_PK, ZJID, ZPUSHNAME) "
        "VALUES (1, '15551230000@s.whatsapp.net', 'Alice')"
    )
    con.execute(
        "INSERT INTO ZWAADDRESSBOOKCONTACT (Z_PK, ZWHATSAPPID, ZFULLNAME) "
        "VALUES (1, '15551239999@s.whatsapp.net', 'Robert Jones')"
    )
    con.commit()


@pytest.fixture
def wa_db(tmp_path: Path, monkeypatch):
    home = _wa_home(tmp_path)
    db = (
        home
        / "Library"
        / "Group Containers"
        / "group.net.whatsapp.WhatsApp.shared"
        / "ChatStorage.sqlite"
    )
    con = sqlite3.connect(db)
    con.execute("PRAGMA journal_mode=WAL")
    _create_schema(con)
    _seed(con)
    con.close()
    for suffix, blob in (("-wal", b""), ("-shm", b"")):
        sidecar = Path(str(db) + suffix)
        if not sidecar.exists():
            sidecar.write_bytes(blob)
    monkeypatch.setattr(wa, "_HOME_OVERRIDE", home)
    return db


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_cocoa_to_iso_known_instant():
    assert wa.cocoa_to_iso(_COCOA_A) == "2023-11-14T22:13:20Z"


def test_cocoa_to_iso_rejects_garbage():
    assert wa.cocoa_to_iso(None) is None
    assert wa.cocoa_to_iso(0) is None
    assert wa.cocoa_to_iso(-1) is None
    assert wa.cocoa_to_iso("nope") is None
    assert wa.cocoa_to_iso(284012568000) is None  # observed status-chat overflow


def test_assert_readonly_sql_allows_select_and_cte():
    wa._assert_readonly_sql("SELECT 1")
    wa._assert_readonly_sql("  select name FROM sqlite_master")
    wa._assert_readonly_sql("WITH x AS (SELECT 1) SELECT * FROM x")


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE ZWAMESSAGE SET ZTEXT='x'",
        "DELETE FROM ZWAMESSAGE",
        "INSERT INTO ZWAMESSAGE (Z_PK) VALUES (1)",
        "VACUUM",
        "PRAGMA journal_mode=WAL",
        "PRAGMA wal_checkpoint",
        "DROP TABLE ZWAMESSAGE",
        "ALTER TABLE ZWAMESSAGE ADD COLUMN z INT",
    ],
)
def test_assert_readonly_sql_blocks_writes(sql):
    with pytest.raises(RuntimeError, match="refused"):
        wa._assert_readonly_sql(sql)


def test_name_score_substring_and_fuzzy():
    assert wa._name_score("alice", "Alice Smith") > 0.9
    assert wa._name_score("Alce Smth", "Alice Smith") >= wa._FUZZY_FLOOR
    assert wa._name_score("zzzz", "Alice Smith") < wa._FUZZY_FLOOR


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def test_find_primary_path(wa_db: Path):
    found = wa.find_chat_storage()
    assert found == wa_db


def test_find_fallback_when_primary_missing(tmp_path: Path, monkeypatch):
    home = tmp_path
    alt = (
        home
        / "Library"
        / "Containers"
        / "net.whatsapp.WhatsApp"
        / "Data"
        / "ChatStorage.sqlite"
    )
    alt.parent.mkdir(parents=True)
    alt.write_bytes(b"x")
    monkeypatch.setattr(wa, "_HOME_OVERRIDE", home)
    assert wa.find_chat_storage() == alt


def test_missing_db_returns_error(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(wa, "_HOME_OVERRIDE", tmp_path)
    out = wa._whatsapp_local(action="get_status")
    assert out.startswith("error: no local WhatsApp")


# ---------------------------------------------------------------------------
# Safety: copy + mode=ro, never touch the original for writes
# ---------------------------------------------------------------------------


def test_snapshot_copies_wal_shm_and_opens_readonly(wa_db: Path):
    copied = []
    uris = []
    real_copy2 = wa.shutil.copy2
    real_connect = sqlite3.connect

    def spy_copy2(src, dst, *a, **k):
        copied.append((Path(src).name, Path(dst)))
        return real_copy2(src, dst, *a, **k)

    def spy_connect(dsn, *a, **k):
        uris.append((dsn, k.get("uri")))
        return real_connect(dsn, *a, **k)

    orig_mtime = wa_db.stat().st_mtime
    orig_size = wa_db.stat().st_size

    with patch.object(wa.shutil, "copy2", spy_copy2), patch.object(sqlite3, "connect", spy_connect):
        with wa.open_snapshot(wa_db) as con:
            n = con.execute("SELECT COUNT(*) FROM ZWACHATSESSION").fetchone()[0]
            assert n == 3
            dest = Path(copied[0][1]).parent
            assert dest.as_posix().startswith("/tmp/")
            names = {name for name, _ in copied}
            assert "ChatStorage.sqlite" in names
            assert "ChatStorage.sqlite-wal" in names
            assert "ChatStorage.sqlite-shm" in names

    assert any(str(dsn).startswith("file:") and "mode=ro" in str(dsn) and uri is True for dsn, uri in uris)
    assert wa_db.stat().st_mtime == orig_mtime
    assert wa_db.stat().st_size == orig_size
    # Original was never the connect target.
    assert all(str(wa_db) not in str(dsn) for dsn, _ in uris)


def test_readonly_connection_blocks_update(wa_db: Path):
    with wa.open_snapshot(wa_db) as con:
        with pytest.raises(RuntimeError, match="refused"):
            con.execute("UPDATE ZWAMESSAGE SET ZTEXT='hacked'")


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------


def test_list_chats(wa_db: Path):
    data = _parse(wa._whatsapp_local(action="list_chats", limit=10))
    assert data["chat_count"] == 3
    names = [c["partner_name"] for c in data["chats"]]
    assert names[0] == "Alice Smith"  # most recent
    alice = data["chats"][0]
    assert alice["jid"] == "15551230000@s.whatsapp.net"
    assert alice["kind"] == "direct"
    assert alice["unread_count"] == 2
    assert alice["message_count"] == 3
    assert alice["last_message_date"] == "2023-11-15T00:13:20Z"
    weekend = next(c for c in data["chats"] if c["kind"] == "group")
    assert weekend["partner_name"] == "Weekend Plans"
    assert weekend["jid"].endswith("@g.us")


def test_list_chats_respects_limit(wa_db: Path):
    data = _parse(wa._whatsapp_local(action="list_chats", limit=1))
    assert len(data["chats"]) == 1
    assert data["chats"][0]["partner_name"] == "Alice Smith"


def test_get_chat_history_by_jid(wa_db: Path):
    data = _parse(
        wa._whatsapp_local(
            action="get_chat_history",
            chat_jid="15551230000@s.whatsapp.net",
            limit=20,
        )
    )
    assert data["chat"]["partner_name"] == "Alice Smith"
    texts = [m["text"] for m in data["messages"]]
    assert texts == ["hey there", "hello Alice", "see you at 5"]
    assert data["messages"][0]["is_from_me"] is False
    assert data["messages"][0]["sender"] == "Alice"
    assert data["messages"][1]["is_from_me"] is True
    assert data["messages"][1]["sender"] == "me"
    assert data["messages"][0]["timestamp"] == "2023-11-14T22:13:20Z"
    assert data["messages"][0]["message_type"] == "text"


def test_get_chat_history_fuzzy_name(wa_db: Path):
    data = _parse(
        wa._whatsapp_local(action="get_chat_history", contact_name="alic smth", limit=5)
    )
    assert data["chat"]["jid"] == "15551230000@s.whatsapp.net"


def test_get_chat_history_group_sender_and_media(wa_db: Path):
    data = _parse(
        wa._whatsapp_local(action="get_chat_history", contact_name="Weekend Plans")
    )
    assert data["chat"]["kind"] == "group"
    senders = {m["sender"] for m in data["messages"]}
    assert "Charlie" in senders
    assert "me" in senders
    media = next(m for m in data["messages"] if m["message_type"] == "image")
    assert "photo.jpg" in media["text"]
    assert media["media_path"] == "Media/photo.jpg"


def test_get_chat_history_requires_target(wa_db: Path):
    out = wa._whatsapp_local(action="get_chat_history")
    assert out.startswith("error: provide either")


def test_get_chat_history_unknown_contact(wa_db: Path):
    data = json.loads(wa._whatsapp_local(action="get_chat_history", contact_name="no-such-person-xyz"))
    assert "error" in data


def test_search_messages(wa_db: Path):
    data = _parse(wa._whatsapp_local(action="search_messages", query="hello", limit=20))
    texts = [m["text"] for m in data["matches"]]
    assert "hello Alice" in texts
    assert "archived hello" in texts
    assert data["match_count"] == 2


def test_search_messages_case_insensitive_and_limit(wa_db: Path):
    data = _parse(wa._whatsapp_local(action="search_messages", query="HELLO", limit=1))
    assert len(data["matches"]) == 1


def test_search_messages_requires_query(wa_db: Path):
    out = wa._whatsapp_local(action="search_messages", query="  ")
    assert out.startswith("error: query is required")


def test_get_status(wa_db: Path):
    data = _parse(wa._whatsapp_local(action="get_status"))
    assert data["database_path"] == str(wa_db)
    assert data["total_chats"] == 3
    assert data["total_messages"] == 6
    assert data["last_message_date"] == "2023-11-15T00:13:20Z"
    assert "ZWAMESSAGE" in data["tables_present"]
    assert "copied" in data["snapshot"]


def test_unknown_action(wa_db: Path):
    out = wa._whatsapp_local(action="send_message")
    assert out.startswith("error: unknown action")


def test_tool_is_registered():
    assert "whatsapp_local" in registry.registered_names()
    schema = registry.get_schemas(["whatsapp_local"])[0]
    assert schema["parameters"]["required"] == ["action"]
    props = schema["parameters"]["properties"]
    for key in ("action", "chat_jid", "contact_name", "query", "limit"):
        assert key in props
