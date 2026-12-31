"""Suite-wide fixtures.

Production-mode tests apply the multi-user schema (per-user uniqueness on
lessons / site_landmarks / app_landmarks) to the scratch database. Dev-mode
code upserts against the dev-shaped indexes, so a production-mode module that
runs earlier would leave every later dev-mode test failing with "no unique or
exclusion constraint matching the ON CONFLICT specification" — an ordering
artifact of one shared scratch DB, not a product bug (a real database is
either dev- or production-shaped, never alternating). After each test module,
put the dev shape back. Scratch DB only: never touches a database whose name
is not `agent_test`.
"""

from __future__ import annotations

import os

import pytest


def _is_scratch(dsn: str) -> bool:
    return bool(dsn) and dsn.rstrip("/").rsplit("/", 1)[-1].split("?")[0] == "agent_test"


@pytest.fixture(autouse=True, scope="module")
def _restore_dev_schema_shape():
    yield
    dsn = os.environ.get("DATABASE_URL", "")
    if not _is_scratch(dsn):
        return
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=5, autocommit=True) as conn:
            cur = conn.cursor()
            cur.execute("SELECT to_regclass('lessons_uniq_user_idx') IS NOT NULL")
            if not cur.fetchone()[0]:
                return
            cur.execute("DROP INDEX IF EXISTS site_landmarks_uniq_user_idx")
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS site_landmarks_uniq_idx ON site_landmarks (host, kind, lower(note))")
            cur.execute("DROP INDEX IF EXISTS app_landmarks_uniq_user_idx")
            cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS app_landmarks_uniq_idx ON app_landmarks (app, kind, lower(note))")
            cur.execute("DROP INDEX IF EXISTS lessons_uniq_user_idx")
            # the fingerprints say "schema current" — not after a shape change
            cur.execute("DELETE FROM schema_applied WHERE to_regclass('schema_applied') IS NOT NULL")
            cur.execute("SELECT 1 FROM pg_constraint WHERE conname = 'lessons_tool_name_lesson_key'")
            if cur.fetchone() is None:
                cur.execute("ALTER TABLE lessons ADD CONSTRAINT lessons_tool_name_lesson_key UNIQUE (tool_name, lesson)")
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _default_stt_engine(monkeypatch):
    """A developer's VOICE_STT_ENGINE (loaded from .env) must not change what tests exercise.
    Tests that cover the native engine set it themselves."""
    monkeypatch.delenv("VOICE_STT_ENGINE", raising=False)
    monkeypatch.delenv("VOICE_STT_FALLBACK", raising=False)
    monkeypatch.delenv("VOICE_TTS_ENGINE", raising=False)
    monkeypatch.delenv("VOICE_TTS_FALLBACK", raising=False)


@pytest.fixture(autouse=True)
def _never_email_for_real(monkeypatch):
    """No test may reach the real email API. A full-suite run on 2026-10-21
    posted a waitlist thank-you to Resend (rejected only because the address
    was on example.com); the operator notice would have gone out. Every test
    gets a sink sender; a test that installs its own fake still wins."""
    from orchestrator import notify

    monkeypatch.setattr(notify, "_SENDER", lambda api_key, payload: {"id": "test-sink", "sunk": True})
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("RESEND_DOITAANYA_API_KEY", raising=False)


import pytest as _pytest


@_pytest.fixture(autouse=True)
def _fresh_auth_throttles():
    """Sign-in and sign-up limits are per address and tests share one."""
    try:
        from orchestrator import password_reset

        password_reset.reset_limits()
    except Exception:
        pass
    yield


@pytest.fixture(autouse=True)
def _approval_queue_on_by_default(monkeypatch):
    """Most auth tests walk the approval flow (sign up pending, admin approves),
    so the suite runs with AANYA_SIGNUP_APPROVAL on. The product default is open
    sign-up; tests of that delete the variable (tests/test_open_signup.py)."""
    monkeypatch.setenv("AANYA_SIGNUP_APPROVAL", "1")
