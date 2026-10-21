"""What a stranger's turn carries: who they are, and nothing about the owner.

From the first stranger dogfood (2026-10-21): the base prompt named the
owner's home directory, an eval signed a new user's email with the owner's
name, and the signed-in person was never named anywhere in the prompt."""

from __future__ import annotations

import os
import uuid

import pytest

from orchestrator import core, system_prompt, user_scope


def test_prompt_names_this_checkout_not_a_literal_owner_path():
    text = system_prompt.load_stable_system_prompt()
    assert "{{PROJECT_ROOT}}" not in text
    root = system_prompt.project_root()
    assert root in text and os.path.isdir(os.path.join(root, "orchestrator"))
    assert "call me Harsh" not in text


def test_person_block_is_empty_for_the_owner_pseudo_user_and_no_user():
    core._PERSON_CACHE.clear()
    with user_scope.acting_as(user_scope.OWNER_USER_ID):
        assert core._person_block() == ""
    with user_scope.acting_as(None):
        assert core._person_block() == ""


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs the test database")
def test_person_block_names_the_signed_in_account():
    from orchestrator import auth_store, db

    email = f"zq-stranger-{uuid.uuid4().hex[:8]}@example.test"
    user = auth_store.create_user(email, "StrangerPass-2026!", "Maya Okafor")
    uid = uuid.UUID(str(user["id"]))
    try:
        core._PERSON_CACHE.clear()
        with user_scope.acting_as(uid):
            block = core._person_block()
            assert "Maya Okafor" in block and email in block
            assert "sign anything written on their behalf with their name" in block
            # Cached: a second call is not a database read.
            assert core._person_block() == block
    finally:
        conn = db.connect()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM users WHERE id = %s", (uid,))
            conn.commit()
        finally:
            conn.close()
        core._PERSON_CACHE.pop(uid, None)
