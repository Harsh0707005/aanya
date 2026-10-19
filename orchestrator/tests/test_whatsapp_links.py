"""whatsapp_links store — DB-backed (skipped without a usable DATABASE_URL),
plus a hermetic validation/degrade check that needs no database."""

from __future__ import annotations

import os
import uuid

import pytest

from orchestrator import whatsapp_links as wl


def _db_available() -> bool:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return False
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=3) as conn:  # noqa: F841
            return True
    except Exception:
        return False


requires_db = pytest.mark.skipif(not _db_available(), reason="DATABASE_URL not usable")


def test_validation_and_normalization():
    assert wl.normalize("+1 (555) 123-4567") == "15551234567"
    assert wl.is_valid_number("+1 555 123 4567")
    assert not wl.is_valid_number("12")           # too short
    assert not wl.is_valid_number("1" * 20)        # too long


def test_suffix_match_tolerates_a_missing_country_code():
    # inbound always full E.164; stored may omit the country code
    assert wl._suffix_match("919638724826", "9638724826")   # stored national, inbound intl
    assert wl._suffix_match("9638724826", "919638724826")   # symmetric
    assert wl._suffix_match("919638724826", "919638724826") # identical
    assert not wl._suffix_match("919638724826", "999999")   # too few digits
    assert not wl._suffix_match("911111112222", "913333332222")  # differ above the suffix...
    assert not wl._suffix_match("12345", "")                # empty


@requires_db
def test_user_for_number_matches_a_country_codeless_stored_number():
    import uuid as _uuid
    uid = _uuid.uuid4()
    try:
        wl.link_number(uid, "9000000004")  # linked WITHOUT country code (10 digits)
        # Inbound from WhatsApp arrives full E.164 → still resolves to this account.
        assert wl.user_for_number("919000000004") == uid
        assert wl.user_for_number("+91 90000 00004") == uid
    finally:
        wl.unlink_user(uid)


def test_degrades_without_a_database(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    uid = uuid.uuid4()
    assert wl.get_link(uid) is None
    assert wl.user_for_number("15551234567") is None
    assert wl.unlink_user(uid) is False
    # A malformed number is rejected before any store access.
    with pytest.raises(ValueError):
        wl.link_number(uid, "12")
    # A valid number with no store surfaces the outage, not a silent success.
    with pytest.raises(ConnectionError):
        wl.link_number(uid, "+1 555 123 4567")


@requires_db
def test_link_lookup_unlink_roundtrip():
    uid = uuid.uuid4()
    phone = "19998887766"
    try:
        link = wl.link_number(uid, "+1 999 888 7766")
        assert link["phone"] == phone
        assert wl.user_for_number(phone) == uid
        assert wl.user_for_number("+1 (999) 888-7766") == uid  # any format
        assert wl.get_link(uid)["phone"] == phone

        wl.set_conversation_id(uid, "conv-xyz")
        assert wl.get_link(uid)["conversation_id"] == "conv-xyz"
    finally:
        wl.unlink_user(uid)
    assert wl.get_link(uid) is None
    assert wl.user_for_number(phone) is None


@requires_db
def test_one_account_per_number():
    uid_a, uid_b = uuid.uuid4(), uuid.uuid4()
    phone = "19998887755"
    try:
        wl.link_number(uid_a, phone)
        with pytest.raises(wl.NumberTakenError):
            wl.link_number(uid_b, phone)
        # The same user re-linking the same number is fine (idempotent).
        again = wl.link_number(uid_a, phone)
        assert again["phone"] == wl.normalize(phone)
    finally:
        wl.unlink_user(uid_a)
        wl.unlink_user(uid_b)


@requires_db
def test_provision_and_onboarding_lifecycle():
    phone = "19990003333"
    uid, is_new = wl.provision(phone)
    try:
        assert is_new is True
        # Idempotent: a second message returns the SAME account, not a new one.
        uid2, is_new2 = wl.provision("+1 999 000 3333")
        assert uid2 == uid and is_new2 is False

        link = wl.get_link(uid)
        assert link["origin"] == "whatsapp"
        assert link["welcomed"] is False and link["onboarded"] is False

        wl.mark_welcomed(uid)
        assert wl.get_link(uid)["welcomed"] is True

        # Name first → not onboarded yet; then email → onboarded.
        wl.set_contact(uid, name="Sam")
        l1 = wl.get_link(uid)
        assert l1["contact_name"] == "Sam" and l1["onboarded"] is False
        wl.set_contact(uid, email="sam@example.com")
        l2 = wl.get_link(uid)
        assert l2["contact_email"] == "sam@example.com" and l2["onboarded"] is True
    finally:
        wl.unlink_user(uid)


@requires_db
def test_link_number_absorbs_a_guest_but_rejects_a_real_account():
    from orchestrator import account_merge, auth_store
    phone = "19990007777"
    guest_uid, _ = wl.provision(phone)               # app-less guest owns the number
    auth_store.provision_user(guest_uid, "wa.19990007777@whatsapp.aanya")
    app_uid = uuid.uuid4()
    try:
        # App user links the SAME number → guest is absorbed, not rejected.
        link = wl.link_number(app_uid, "+1 999 000 7777")
        assert link["phone"] == phone
        assert wl.user_for_number(phone) == app_uid
        assert wl.get_link(app_uid)["origin"] == "app"
        assert wl.get_link(guest_uid) is None                 # guest link gone
        assert auth_store.get_user(guest_uid) is None          # guest account removed

        # A number held by a REAL (app) account is still refused for others.
        other = uuid.uuid4()
        with pytest.raises(wl.NumberTakenError):
            wl.link_number(other, phone)
    finally:
        wl.unlink_user(app_uid)


@requires_db
def test_account_merge_deletes_the_source_users_row():
    from orchestrator import account_merge, auth_store
    src, dst = uuid.uuid4(), uuid.uuid4()
    auth_store.provision_user(src, "wa.merge-src@whatsapp.aanya")
    auth_store.provision_user(dst, "wa.merge-dst@whatsapp.aanya")
    try:
        out = account_merge.merge_data(src, dst)
        assert out.get("_users_deleted") == 1
        assert auth_store.get_user(src) is None
        assert auth_store.get_user(dst) is not None
    finally:
        # src already gone; clean dst
        try:
            import os, psycopg
            with psycopg.connect(os.environ["DATABASE_URL"]) as c:
                c.execute("DELETE FROM users WHERE id = %s", (str(dst),)); c.commit()
        except Exception:
            pass


@requires_db
def test_relinking_a_new_number_resets_the_thread():
    uid = uuid.uuid4()
    try:
        wl.link_number(uid, "19990001111")
        wl.set_conversation_id(uid, "conv-1")
        assert wl.get_link(uid)["conversation_id"] == "conv-1"
        # Switch to a different number → fresh WhatsApp thread.
        wl.link_number(uid, "19990002222")
        link = wl.get_link(uid)
        assert link["phone"] == "19990002222"
        assert link["conversation_id"] is None
    finally:
        wl.unlink_user(uid)
