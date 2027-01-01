"""Tests for contacts_integration — hermetic fake AddressBook + live Mac check.

Concrete requests covered:
1. what's meher's phone number          → search / get_contact
2. sync my contacts into memory        → sync_to_memory
3. find the ZENTRA people                 → search(query='ZENTRA')
4. who do I know from Bistro?           → search / list(organization='Bistro')
5. my contacts changed, update memory  → update_memory

Plus coverage actions: get_status, list, get_contact, list_organizations,
forget_memory.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from orchestrator.tools import contacts_integration as ci
from orchestrator.tools import registry


# ---------------------------------------------------------------------------
# Fake AddressBook helpers
# ---------------------------------------------------------------------------


def _ab_home(tmp_path: Path) -> Path:
    ab = tmp_path / "Library" / "Application Support" / "AddressBook"
    sources = ab / "Sources" / "AAAA-TEST"
    sources.mkdir(parents=True)
    return tmp_path


def _create_schema(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE ZABCDRECORD (
            Z_PK INTEGER PRIMARY KEY,
            Z_ENT INTEGER,
            ZNOTE INTEGER,
            ZMODIFICATIONDATE TIMESTAMP,
            ZUNIQUEID VARCHAR,
            ZFIRSTNAME VARCHAR,
            ZLASTNAME VARCHAR,
            ZNICKNAME VARCHAR,
            ZORGANIZATION VARCHAR,
            ZJOBTITLE VARCHAR,
            ZDEPARTMENT VARCHAR
        );
        CREATE TABLE ZABCDPHONENUMBER (
            Z_PK INTEGER PRIMARY KEY,
            ZISPRIMARY INTEGER,
            ZORDERINGINDEX INTEGER,
            ZOWNER INTEGER,
            ZFULLNUMBER VARCHAR,
            ZLABEL VARCHAR
        );
        CREATE TABLE ZABCDEMAILADDRESS (
            Z_PK INTEGER PRIMARY KEY,
            ZISPRIMARY INTEGER,
            ZORDERINGINDEX INTEGER,
            ZOWNER INTEGER,
            ZADDRESS VARCHAR,
            ZLABEL VARCHAR
        );
        CREATE TABLE ZABCDPOSTALADDRESS (
            Z_PK INTEGER PRIMARY KEY,
            ZISPRIMARY INTEGER,
            ZORDERINGINDEX INTEGER,
            ZOWNER INTEGER,
            ZSTREET VARCHAR,
            ZCITY VARCHAR,
            ZSTATE VARCHAR,
            ZZIPCODE VARCHAR,
            ZCOUNTRYNAME VARCHAR,
            ZCOUNTRYCODE VARCHAR,
            ZREGION VARCHAR,
            ZSUBLOCALITY VARCHAR,
            ZLABEL VARCHAR
        );
        CREATE TABLE ZABCDNOTE (
            Z_PK INTEGER PRIMARY KEY,
            ZCONTACT INTEGER,
            ZTEXT VARCHAR
        );
        """
    )


def _seed(con: sqlite3.Connection) -> None:
    # Meher — concrete request #1
    con.execute(
        "INSERT INTO ZABCDRECORD VALUES (1,22,NULL,100.0,'uid-meher','Meher',NULL,NULL,NULL,NULL,NULL)"
    )
    con.execute(
        "INSERT INTO ZABCDPHONENUMBER VALUES (1,1,0,1,'+91 90000 00001','_$!<Mobile>!$_')"
    )
    # ZENTRA people — concrete request #3
    con.execute(
        "INSERT INTO ZABCDRECORD VALUES (2,22,NULL,101.0,'uid-zentra1','Ada','ZENTRA',NULL,'ZENTRA',NULL,NULL)"
    )
    con.execute(
        "INSERT INTO ZABCDPHONENUMBER VALUES (2,1,0,2,'+1 555 0100','_$!<Work>!$_')"
    )
    con.execute(
        "INSERT INTO ZABCDRECORD VALUES (3,22,NULL,102.0,'uid-zentra2','Leo','Lee',NULL,'ZENTRA Labs','Engineer',NULL)"
    )
    con.execute(
        "INSERT INTO ZABCDPHONENUMBER VALUES (3,1,0,3,'+1 555 0101','Phone')"
    )
    con.execute(
        "INSERT INTO ZABCDEMAILADDRESS VALUES (1,1,0,3,'leo@zentra.example','_$!<Work>!$_')"
    )
    # Bistro people — concrete request #4 (company baked into first name, like real data)
    con.execute(
        "INSERT INTO ZABCDRECORD VALUES (4,22,NULL,103.0,'uid-bistro1','Anita Bistro',NULL,NULL,NULL,NULL,NULL)"
    )
    con.execute(
        "INSERT INTO ZABCDPHONENUMBER VALUES (4,1,0,4,'+919000000002',NULL)"
    )
    con.execute(
        "INSERT INTO ZABCDRECORD VALUES (5,22,NULL,104.0,'uid-bistro2','Dhruv Bistro',NULL,NULL,NULL,NULL,NULL)"
    )
    con.execute(
        "INSERT INTO ZABCDPHONENUMBER VALUES (5,1,0,5,'+919000000003',NULL)"
    )
    # Org-field company + note + address for get_contact coverage
    con.execute(
        "INSERT INTO ZABCDNOTE VALUES (10,6,'Met at conference')"
    )
    con.execute(
        "INSERT INTO ZABCDRECORD VALUES (6,22,10,105.0,'uid-apple','Jane','Doe',NULL,'Apple Inc.','PM','Hardware')"
    )
    con.execute(
        "INSERT INTO ZABCDPHONENUMBER VALUES (6,1,0,6,'+1 408 555 1000','_$!<Main>!$_')"
    )
    con.execute(
        "INSERT INTO ZABCDPHONENUMBER VALUES (7,0,1,6,'+1 408 555 1001','_$!<Mobile>!$_')"
    )
    con.execute(
        "INSERT INTO ZABCDEMAILADDRESS VALUES (2,1,0,6,'jane@apple.example','_$!<Work>!$_')"
    )
    con.execute(
        "INSERT INTO ZABCDPOSTALADDRESS VALUES "
        "(1,1,0,6,'1 Infinite Loop','Cupertino','CA','95014','United States',NULL,NULL,NULL,'_$!<Work>!$_')"
    )
    # No-phone contact
    con.execute(
        "INSERT INTO ZABCDRECORD VALUES (7,22,NULL,106.0,'uid-nophone','NoPhone','Person',NULL,NULL,NULL,NULL)"
    )
    # Non-person entity (group) — must be ignored when Z_ENT filter works
    con.execute(
        "INSERT INTO ZABCDRECORD VALUES (99,24,NULL,0,'uid-group','GroupName',NULL,NULL,NULL,NULL,NULL)"
    )
    con.commit()


def _build_fake(tmp_path: Path) -> Path:
    home = _ab_home(tmp_path)
    db_path = (
        home
        / "Library"
        / "Application Support"
        / "AddressBook"
        / "Sources"
        / "AAAA-TEST"
        / "AddressBook-v22.abcddb"
    )
    con = sqlite3.connect(db_path)
    _create_schema(con)
    _seed(con)
    con.close()
    return home


@pytest.fixture
def fake_contacts(tmp_path, monkeypatch):
    home = _build_fake(tmp_path)
    state_dir = tmp_path / "aanya_state"
    state_dir.mkdir()
    monkeypatch.setattr(ci, "_HOME_OVERRIDE", home)
    monkeypatch.setattr(ci, "_STATE_DIR_OVERRIDE", state_dir)
    return home


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_tool_registered():
    names = registry.registered_names()
    assert "contacts_integration" in names


# ---------------------------------------------------------------------------
# Concrete request #1 — what's meher's phone number
# ---------------------------------------------------------------------------


def test_search_mumi_phone(fake_contacts):
    out = ci._contacts_integration(action="search", query="meher")
    assert "Meher" in out
    assert "+91 90000 00001" in out
    assert "mobile" in out.lower()


def test_get_contact_mumi(fake_contacts):
    out = ci._contacts_integration(action="get_contact", query="Meher")
    assert "Meher" in out
    assert "+91 90000 00001" in out


# ---------------------------------------------------------------------------
# Concrete request #2 — sync my contacts into memory
# ---------------------------------------------------------------------------


def test_sync_to_memory(fake_contacts):
    fake_emb = [0.01] * 8
    inserted: list[tuple] = []

    def fake_insert(type_, content, embedding, confidence=0.7, source_exchange_id=None):
        mid = len(inserted) + 100
        inserted.append((mid, content))
        return mid

    with patch.object(ci, "embed", return_value=fake_emb), patch.object(
        ci.store, "insert_memory", side_effect=fake_insert
    ), patch.object(ci.store, "update_memory", return_value=True), patch.object(
        ci.store, "get_or_create_entity", return_value=1
    ), patch.object(ci.store, "link_memory_entity"):
        out = ci._contacts_integration(action="sync_to_memory")

    assert out.startswith("Synced ")
    assert "new" in out
    assert any("Meher" in c for _, c in inserted)
    assert any("[contacts-sync]" in c for _, c in inserted)
    assert any("ZENTRA" in c for _, c in inserted)
    assert any("Bistro" in c for _, c in inserted)

    state = json.loads(ci._state_path().read_text())
    assert state["last_sync_at"]
    assert "uid-meher" in state["contacts"]


def test_sync_idempotent_unchanged(fake_contacts):
    fake_emb = [0.02] * 8
    insert_calls: list[int] = []

    def fake_insert(*a, **k):
        mid = 500 + len(insert_calls)
        insert_calls.append(mid)
        return mid

    with patch.object(ci, "embed", return_value=fake_emb), patch.object(
        ci.store, "insert_memory", side_effect=fake_insert
    ), patch.object(ci.store, "update_memory", return_value=True), patch.object(
        ci.store, "get_or_create_entity", return_value=1
    ), patch.object(ci.store, "link_memory_entity"):
        first = ci._contacts_integration(action="sync_to_memory")
        second = ci._contacts_integration(action="sync_to_memory")

    assert "new" in first
    assert "unchanged" in second


# ---------------------------------------------------------------------------
# Concrete request #3 — find the ZENTRA people
# ---------------------------------------------------------------------------


def test_search_zentra_people(fake_contacts):
    out = ci._contacts_integration(action="search", query="ZENTRA")
    assert "Ada" in out
    assert "Leo" in out
    assert "+1 555 0100" in out


# ---------------------------------------------------------------------------
# Concrete request #4 — who do I know from Bistro?
# ---------------------------------------------------------------------------


def test_search_bistro(fake_contacts):
    out = ci._contacts_integration(action="search", query="Bistro")
    assert "Anita Bistro" in out
    assert "Dhruv Bistro" in out
    assert "+919000000002" in out


def test_list_bistro_organization_filter(fake_contacts):
    # Bistro is in the name, not ZORGANIZATION — filter must still match.
    out = ci._contacts_integration(action="list", organization="Bistro")
    assert "Anita Bistro" in out
    assert "Dhruv Bistro" in out
    assert "Meher" not in out


# ---------------------------------------------------------------------------
# Concrete request #5 — contacts changed, update what you remember
# ---------------------------------------------------------------------------


def test_update_memory_refreshes_changed(fake_contacts):
    fake_emb = [0.03] * 8
    ci._save_sync_state(
        {
            "last_sync_at": "2020-01-01T00:00:00Z",
            "contacts": {
                "uid-meher": {
                    "fingerprint": "uid-meher|1.0",  # stale
                    "memory_id": 42,
                    "name": "Meher",
                }
            },
        }
    )
    updates: list[tuple] = []

    def fake_update(mid, content, emb):
        updates.append((mid, content))
        return True

    with patch.object(ci, "embed", return_value=fake_emb), patch.object(
        ci.store, "insert_memory", return_value=99
    ), patch.object(ci.store, "update_memory", side_effect=fake_update), patch.object(
        ci.store, "get_or_create_entity", return_value=1
    ), patch.object(ci.store, "link_memory_entity"):
        out = ci._contacts_integration(action="update_memory")

    assert "updated" in out
    assert any(mid == 42 and "Meher" in content for mid, content in updates)


# ---------------------------------------------------------------------------
# Coverage actions
# ---------------------------------------------------------------------------


def test_get_status(fake_contacts):
    out = ci._contacts_integration(action="get_status")
    assert "Total unique contacts:" in out
    # 7 real people seeded (group entity 99 filtered by Z_ENT=22)
    assert "7" in out
    assert "With phone numbers:" in out
    assert "Memory sync: none yet" in out


def test_list_all(fake_contacts):
    out = ci._contacts_integration(action="list", limit=20)
    assert "Meher" in out
    assert "Jane Doe" in out


def test_get_contact_full_detail(fake_contacts):
    out = ci._contacts_integration(action="get_contact", query="Jane Doe")
    assert "Jane Doe" in out
    assert "Apple Inc." in out
    assert "+1 408 555 1000" in out
    assert "+1 408 555 1001" in out  # multiple phones
    assert "jane@apple.example" in out
    assert "1 Infinite Loop" in out
    assert "Met at conference" in out


def test_list_organizations(fake_contacts):
    out = ci._contacts_integration(action="list_organizations")
    assert "ZENTRA" in out
    assert "Apple Inc." in out


def test_forget_memory(fake_contacts):
    ci._save_sync_state(
        {
            "last_sync_at": "2024-01-01T00:00:00Z",
            "contacts": {
                "uid-meher": {"fingerprint": "x", "memory_id": 11, "name": "Meher"},
                "uid-zentra1": {"fingerprint": "y", "memory_id": 12, "name": "Ada"},
            },
        }
    )
    deleted: list[int] = []

    def fake_delete(mid):
        deleted.append(mid)
        return True

    with patch.object(ci.store, "delete_memory", side_effect=fake_delete), patch.object(
        ci.store, "all_memories", return_value=[]
    ):
        out = ci._contacts_integration(action="forget_memory")

    assert "Removed" in out
    assert 11 in deleted and 12 in deleted
    state = json.loads(ci._state_path().read_text())
    assert state["contacts"] == {}
    assert state["last_sync_at"] is None


def test_unknown_action(fake_contacts):
    out = ci._contacts_integration(action="explode")
    assert out.startswith("error:")


def test_search_no_match(fake_contacts):
    out = ci._contacts_integration(action="search", query="zzznobody")
    assert out.startswith("No contacts matching")


def test_missing_addressbook(tmp_path, monkeypatch):
    monkeypatch.setattr(ci, "_HOME_OVERRIDE", tmp_path / "empty_home")
    monkeypatch.setattr(ci, "_STATE_DIR_OVERRIDE", tmp_path / "state")
    out = ci._contacts_integration(action="get_status")
    assert out.startswith("error:")


def test_readonly_sql_guard(fake_contacts):
    paths = ci.find_abcddb_paths()
    assert paths
    with ci._open_copied(paths[0]) as con:
        with pytest.raises(RuntimeError, match="refused"):
            con.execute("DELETE FROM ZABCDRECORD")


def test_dedupe_across_stores(tmp_path, monkeypatch):
    home = _ab_home(tmp_path)
    ab = home / "Library" / "Application Support" / "AddressBook"
    db_a = ab / "Sources" / "AAAA-TEST" / "AddressBook-v22.abcddb"
    con = sqlite3.connect(db_a)
    _create_schema(con)
    con.execute(
        "INSERT INTO ZABCDRECORD VALUES (1,22,NULL,100.0,'uid-shared','Shared','Person',NULL,NULL,NULL,NULL)"
    )
    con.execute(
        "INSERT INTO ZABCDPHONENUMBER VALUES (1,1,0,1,'+1 111',NULL)"
    )
    con.commit()
    con.close()

    src_b = ab / "Sources" / "BBBB-TEST"
    src_b.mkdir(parents=True)
    db_b = src_b / "AddressBook-v22.abcddb"
    con = sqlite3.connect(db_b)
    _create_schema(con)
    con.execute(
        "INSERT INTO ZABCDRECORD VALUES (1,22,NULL,200.0,'uid-shared','Shared','Person',NULL,NULL,NULL,NULL)"
    )
    con.execute(
        "INSERT INTO ZABCDPHONENUMBER VALUES (1,1,0,1,'+1 222',NULL)"
    )
    con.commit()
    con.close()

    monkeypatch.setattr(ci, "_HOME_OVERRIDE", home)
    monkeypatch.setattr(ci, "_STATE_DIR_OVERRIDE", tmp_path / "state")
    contacts, stores = ci.load_all_contacts()
    assert len(stores) == 2
    shared = [c for c in contacts if c["unique_id"] == "uid-shared"]
    assert len(shared) == 1
    nums = {p["number"] for p in shared[0]["phones"]}
    assert nums == {"+1 111", "+1 222"}


# ---------------------------------------------------------------------------
# Live AddressBook on this Mac: opt-in (AANYA_LIVE_CONTACTS_TEST=1), since it
# reads the real address book of whoever runs it.
# ---------------------------------------------------------------------------

_live = pytest.mark.skipif(
    not os.environ.get("AANYA_LIVE_CONTACTS_TEST"),
    reason="reads the real address book; set AANYA_LIVE_CONTACTS_TEST=1 to run",
)


@_live
def test_live_get_status_and_search():
    """Runs against the real local AddressBook."""
    ci._HOME_OVERRIDE = None
    ab = Path.home() / "Library" / "Application Support" / "AddressBook"
    if not ab.is_dir():
        pytest.skip("no AddressBook on this machine")
    paths = ci.find_abcddb_paths()
    if not paths:
        pytest.skip("no .abcddb stores found")

    status = ci._contacts_integration(action="get_status")
    assert "Total unique contacts:" in status
    m = re.search(r"Total unique contacts:\s*(\d+)", status)
    assert m, status
    assert int(m.group(1)) > 0, status


@_live
def test_live_sync_then_memory_search(tmp_path, monkeypatch):
    """Sync writes memories findable via content — real AddressBook sample."""
    ci._HOME_OVERRIDE = None
    ab = Path.home() / "Library" / "Application Support" / "AddressBook"
    if not ab.is_dir():
        pytest.skip("no AddressBook on this machine")

    state_dir = tmp_path / "sync_state"
    state_dir.mkdir()
    monkeypatch.setattr(ci, "_STATE_DIR_OVERRIDE", state_dir)

    fake_emb = [0.05] * 8
    saved: list[str] = []

    def capture_insert(type_, content, embedding, confidence=0.7, source_exchange_id=None):
        saved.append(content)
        try:
            mid = ci.store.insert_memory.__wrapped__(  # type: ignore[attr-defined]
                type_, content, embedding, confidence
            ) if False else None
        except Exception:
            mid = None
        # Avoid writing real DB rows from the unit suite unless insert is
        # already patched — just return a synthetic id.
        return 9000 + len(saved)

    real_contacts, real_stores = ci.load_all_contacts()
    if not real_contacts:
        pytest.skip("AddressBook has no contacts")
    meher = [c for c in real_contacts if "meher" in c["name"].lower()]
    sample = meher[:1] or real_contacts[:1]

    with patch.object(ci, "load_all_contacts", return_value=(sample, real_stores)), patch.object(
        ci, "embed", return_value=fake_emb
    ), patch.object(ci.store, "insert_memory", side_effect=capture_insert), patch.object(
        ci.store, "update_memory", return_value=True
    ), patch.object(ci.store, "get_or_create_entity", return_value=None):
        out = ci._contacts_integration(action="sync_to_memory")

    assert "Synced" in out
    assert saved
    assert "[contacts-sync]" in saved[0]
    needle = sample[0]["name"].split()[0]
    assert any(needle.lower() in s.lower() and "[contacts-sync]" in s for s in saved)
