"""Tests for orchestrator/notify.py — transactional email (Resend, soft-fail).

Most cases are fully offline (no DB, no network). The soft-fail wiring proof
against real signup/approve uses the same client fixture conventions as
test_auth.py / test_admin_gating.py (reload server, authtest- emails,
precise teardown).
"""

from __future__ import annotations

import importlib
import os
import json
import re
import uuid

import pytest
from fastapi.testclient import TestClient

from orchestrator import notify

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}


def _db_available() -> bool:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return False
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        return True
    except Exception:
        return False


requires_db = pytest.mark.skipif(not _db_available(), reason="DATABASE_URL not usable")

if not _db_available():
    print(
        "[test_notify] DATABASE_URL is not usable from this environment — "
        "wiring tests below will SKIP rather than silently pass.",
    )


@pytest.fixture(autouse=True)
def _reset_notify_sender():
    notify.reset_sender()
    yield
    notify.reset_sender()


@pytest.fixture
def clear_resend_env(monkeypatch):
    """Strip every Resend-related var so resolve_api_key sees a clean slate."""
    for key in list(os.environ):
        ku = key.upper()
        if ku == "RESEND_API_KEY" or (
            ku.startswith("RESEND_") and ku.endswith("_API_KEY")
        ):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("AANYA_EMAIL_FROM", raising=False)
    monkeypatch.delenv("AANYA_EMAIL_REPLY_TO", raising=False)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    monkeypatch.delenv("AANYA_ADMIN_EMAILS", raising=False)
    import orchestrator.auth_store as auth_store
    import orchestrator.server as srv

    auth_store._schema_ready = False
    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    yield TestClient(srv.app), srv


def _fresh_email(tag: str = "") -> str:
    return f"authtest-{tag}{uuid.uuid4().hex[:10]}@example.com"


@pytest.fixture
def created_emails():
    emails: list[str] = []
    yield emails
    if not emails or not _db_available():
        return
    import psycopg

    try:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM users WHERE lower(email) = ANY(%s)",
                    ([e.lower() for e in emails],),
                )
            conn.commit()
    except Exception:
        pass


def _ip(n: int) -> dict:
    return {"X-Forwarded-For": f"10.0.7.{n}"}


def _block_urlopen(monkeypatch):
    def _boom(*_a, **_k):
        raise AssertionError("urllib.request.urlopen must not be called")

    monkeypatch.setattr("urllib.request.urlopen", _boom)


def test_default_http_send_sets_explicit_user_agent(monkeypatch):
    """urllib's default UA is banned by Cloudflare (error 1010); we must set ours."""
    captured: list = []

    class _FakeResp:
        def read(self):
            return b'{"id":"fake-1"}'

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    def _fake_urlopen(req, timeout=None):
        captured.append(req)
        return _FakeResp()

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)

    out = notify._default_http_send(
        "test-key",
        {"from": "a@b.c", "to": ["x@y.z"], "subject": "t", "html": "<p>t</p>"},
    )
    assert out == {"id": "fake-1"}
    assert len(captured) == 1
    req = captured[0]
    ua = req.get_header("User-agent")
    assert ua == notify._USER_AGENT
    assert "Python-urllib" not in (ua or "")
    assert req.get_header("Authorization") == "Bearer test-key"


# ---------------------------------------------------------------------
# resolve_api_key / sender
# ---------------------------------------------------------------------


def test_resolve_api_key_not_configured(clear_resend_env):
    account, reason = notify.resolve_api_key(environ={})
    assert account is None
    assert reason.startswith("not_configured:")
    assert "RESEND_API_KEY" in reason
    assert "RESEND_" in reason


def test_resolve_api_key_prefers_resend_api_key(clear_resend_env):
    env = {
        "RESEND_API_KEY": "rk_default",
        "RESEND_DOITAANYA_API_KEY": "rk_account",
    }
    account, key = notify.resolve_api_key(environ=env)
    assert account == "default"
    assert key == "rk_default"


def test_resolve_api_key_single_account(clear_resend_env):
    env = {"RESEND_DOITAANYA_API_KEY": "rk_doitaanya"}
    account, key = notify.resolve_api_key(environ=env)
    assert account == "doitaanya"
    assert key == "rk_doitaanya"


def test_resolve_api_key_explicit_account(clear_resend_env):
    env = {
        "RESEND_API_KEY": "rk_default",
        "RESEND_DOITAANYA_API_KEY": "rk_doitaanya",
    }
    account, key = notify.resolve_api_key(account_name="doitaanya", environ=env)
    assert account == "doitaanya"
    assert key == "rk_doitaanya"


def test_resolve_api_key_blank_treated_as_unset(clear_resend_env):
    env = {
        "RESEND_API_KEY": "   ",
        "RESEND_DOITAANYA_API_KEY": "",
        "resend_other_api_key": "\t",
    }
    account, reason = notify.resolve_api_key(environ=env)
    assert account is None
    assert "not_configured" in reason


def test_resolve_api_key_case_insensitive(clear_resend_env):
    env = {"resend_api_key": "rk_mixed"}
    account, key = notify.resolve_api_key(environ=env)
    assert account == "default"
    assert key == "rk_mixed"


def test_sender_default_and_override(clear_resend_env, monkeypatch):
    assert notify.sender(environ={}) == "aanya <hello@doitaanya.com>"
    assert notify.sender(environ={"AANYA_EMAIL_FROM": ""}) == "aanya <hello@doitaanya.com>"
    assert notify.sender(environ={"AANYA_EMAIL_FROM": "  "}) == "aanya <hello@doitaanya.com>"
    assert (
        notify.sender(environ={"AANYA_EMAIL_FROM": "aanya <hello@doitaanya.com>"})
        == "aanya <hello@doitaanya.com>"
    )
    custom = "aanya <ops@doitaanya.com>"
    assert notify.sender(environ={"AANYA_EMAIL_FROM": custom}) == custom


def test_email_available(clear_resend_env):
    ok, reason = notify.email_available(environ={})
    assert ok is False
    assert "not_configured" in reason
    ok2, reason2 = notify.email_available(environ={"RESEND_API_KEY": "rk"})
    assert ok2 is True
    assert "configured" in reason2


# ---------------------------------------------------------------------
# templates
# ---------------------------------------------------------------------


def test_templates_content_and_escaping():
    user = {
        "email": "authtest-tpl@example.com",
        "display_name": 'Ada <script>alert(1)</script>',
    }
    for render, phrases, no_phrases in (
        (
            notify._render_signup_received,
            ["invitation", "invite-only", "approved"],
            ["you're in", "sign in", "download", "login"],
        ),
        (
            notify._render_approved,
            ["approved", "macOS", "doitaanya.com/download", "password"],
            ["notariz", "signed by apple", "verified by apple"],
        ),
        (
            notify._render_declined,
            ["invitation", "mistake", "reply"],
            ["reaching out"],
        ),
        (
            notify._render_download_link,
            ["download", "doitaanya.com/download"],
            [".dmg"],
        ),
    ):
        subject, html, text = render(user)
        assert subject.strip()
        assert "\n" not in subject and "\r" not in subject
        assert html.strip() and text.strip()
        blob = (html + "\n" + text).lower()
        for p in phrases:
            assert p.lower() in blob, f"missing {p!r} in {render.__name__}"
        for p in no_phrases:
            assert p.lower() not in blob, f"unexpected {p!r} in {render.__name__}"
        assert "<script>" not in html
        assert "&lt;script&gt;" in html
        assert "alert(1)" in html


def test_approved_email_has_download_cta():
    subject, html, text = notify._render_approved(
        {"email": "authtest-cta@example.com", "display_name": "Ada"}
    )
    assert "https://doitaanya.com/download" in html
    assert notify._APPROVED_CTA_LABEL in html
    assert 'background:#a8641f' in html or "background:#a8641f;" in html
    assert "#fff8ee" in html
    assert "https://doitaanya.com/download" in text
    assert notify._APPROVED_CTA_LABEL in text
    # Never claim Apple signing / notarization.
    blob = (html + "\n" + text).lower()
    for banned in ("notariz", "signed by apple", "verified by apple", "gatekeeper"):
        assert banned not in blob


def test_templates_plain_text_carries_key_urls():
    user = {"email": "authtest-urls@example.com", "display_name": "Sam"}
    renders = (
        notify._render_signup_received,
        notify._render_approved,
        notify._render_declined,
        notify._render_download_link,
    )
    for render in renders:
        _subject, html, text = render(user)
        # Every https URL that appears in the HTML must also appear in text.
        html_urls = set(re.findall(r"https://[^\s\"'<>]+", html))
        for url in html_urls:
            # Strip trailing punctuation that HTML attributes never have but
            # a regex on the body might pick up from surrounding markup.
            clean = url.rstrip(".,);]")
            assert clean in text, (
                f"{render.__name__}: URL {clean!r} in HTML but missing from text"
            )


def test_templates_no_emdash_semicolon_or_emoji():
    user = {"email": "authtest-copy@example.com", "display_name": "Sam"}
    emoji_re = re.compile(
        "["
        "\U0001F300-\U0001F9FF"
        "\U00002600-\U000027BF"
        "\U0001F600-\U0001F64F"
        "\U0001F680-\U0001F6FF"
        "]+"
    )
    style_attr_re = re.compile(r'\sstyle="[^"]*"', re.IGNORECASE)

    for render in (
        notify._render_signup_received,
        notify._render_approved,
        notify._render_declined,
        notify._render_download_link,
        lambda u: notify._render_new_version("1.2.3", notify._DOWNLOAD_URL, u),
    ):
        subject, html, text = render(user)
        # Inline CSS needs semicolons; strip style attrs so we only police copy.
        html_prose = style_attr_re.sub("", html)
        for part_name, part in (
            ("subject", subject),
            ("html", html_prose),
            ("text", text),
        ):
            assert "—" not in part, f"em dash in {render.__name__} {part_name}"
            assert ";" not in part, f"semicolon in {render.__name__} {part_name}"
            assert emoji_re.search(part) is None, (
                f"emoji in {render.__name__} {part_name}"
            )
        # Em dash / emoji must not hide inside style attrs either.
        assert "—" not in html
        assert emoji_re.search(html) is None


def test_display_name_newline_cannot_reach_subject():
    user = {"email": "authtest-nl@example.com", "display_name": "Evil\nBcc: evil@x.com"}
    for render in (
        notify._render_signup_received,
        notify._render_approved,
        notify._render_declined,
        notify._render_download_link,
        lambda u: notify._render_new_version("1.2.3", notify._DOWNLOAD_URL, u),
    ):
        subject, html, text = render(user)
        assert "\n" not in subject and "\r" not in subject
        assert "Bcc:" not in subject
        # Name may appear in body, but collapsed — no raw header break.
        assert "Evil\nBcc" not in html
        assert "Evil\nBcc" not in text


def test_signup_received_implies_no_access():
    subject, html, text = notify._render_signup_received(
        {"email": "a@b.co", "display_name": "Sam"}
    )
    blob = (subject + html + text).lower()
    assert "invite-only" in blob or "invitation" in blob
    assert "you're in" not in blob
    assert "sign in here" not in blob
    assert "/login/" not in blob


# ---------------------------------------------------------------------
# send_email
# ---------------------------------------------------------------------


def test_send_email_no_key_skips_and_never_calls_network(clear_resend_env, monkeypatch):
    _block_urlopen(monkeypatch)
    calls = []

    def fake(api_key, payload):
        calls.append((api_key, payload))
        return {"id": "should-not-run"}

    notify.set_sender(fake)
    result = notify.send_email(
        "authtest@example.com", "subj", "<p>hi</p>", text="hi"
    )
    assert result["ok"] is False
    assert result.get("skipped") is True
    assert "not_configured" in result["reason"]
    assert calls == []


def test_send_email_with_key_uses_fake_sender(clear_resend_env, monkeypatch, capsys):
    monkeypatch.setenv("RESEND_API_KEY", "rk_test_key")
    _block_urlopen(monkeypatch)
    calls = []

    def fake(api_key, payload):
        calls.append((api_key, payload))
        return {"id": "msg_abc"}

    notify.set_sender(fake)
    result = notify.send_email(
        "authtest-send@example.com",
        "we've got your invitation",
        "<p>html</p>",
        text="text body",
    )
    assert result == {"ok": True, "id": "msg_abc", "account": "default"}
    assert len(calls) == 1
    api_key, payload = calls[0]
    assert api_key == "rk_test_key"
    assert payload["from"] == "aanya <hello@doitaanya.com>"
    assert payload["to"] == ["authtest-send@example.com"]
    assert payload["subject"] == "we've got your invitation"
    assert payload["html"] == "<p>html</p>"
    assert payload["text"] == "text body"
    blob = json_dumps_lower(payload)
    assert "veloxa" not in blob
    err = capsys.readouterr().err
    assert "sent: id=msg_abc account=default to=authtest-send@example.com" in err
    assert "rk_test_key" not in err


def json_dumps_lower(payload: dict) -> str:
    import json

    return json.dumps(payload).lower()


def test_send_email_success_logs_resend_id(clear_resend_env, monkeypatch, capsys):
    monkeypatch.setenv("RESEND_API_KEY", "rk_secret_never_log")
    notify.set_sender(lambda _k, _p: {"id": "re_msg_42"})
    result = notify.send_email(
        "authtest-log@example.com", "s", "<p>x</p>", text="x"
    )
    assert result["ok"] is True
    assert result["id"] == "re_msg_42"
    err = capsys.readouterr().err
    assert "sent: id=re_msg_42 account=default to=authtest-log@example.com" in err
    assert "rk_secret_never_log" not in err
    assert "rk_" not in err or "rk_secret" not in err


def test_send_email_sender_raises_returns_error_envelope(clear_resend_env, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "rk_test_key")

    def boom(_api_key, _payload):
        raise RuntimeError("simulated resend outage")

    notify.set_sender(boom)
    result = notify.send_email("a@b.co", "s", "<p>x</p>", text="x")
    assert result["ok"] is False
    assert "error" in result
    assert "simulated resend outage" in result["reason"]


def test_send_email_blank_recipient_skipped(clear_resend_env, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "rk")
    calls = []
    notify.set_sender(lambda k, p: calls.append(p) or {"id": "x"})
    result = notify.send_email("  ", "s", "<p>x</p>")
    assert result["ok"] is False
    assert result.get("skipped") is True
    assert calls == []


# ---------------------------------------------------------------------
# emit
# ---------------------------------------------------------------------


def test_emit_unknown_event_warns(capsys):
    result = notify.emit("not.a.real.event", sync=True, user={"email": "a@b.co"})
    assert result is None
    err = capsys.readouterr().err
    assert "unknown event" in err


def test_emit_sync_returns_result(clear_resend_env, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "rk")
    calls = []
    notify.set_sender(lambda k, p: calls.append(p) or {"id": "e1"})
    user = {"email": "authtest-emit@example.com", "display_name": "Em"}
    result = notify.emit("user.signup_pending", sync=True, user=user)
    assert result and result["ok"] is True
    assert len(calls) == 1
    assert calls[0]["to"] == ["authtest-emit@example.com"]
    assert "invitation" in calls[0]["subject"].lower()


def test_event_names_exact():
    assert set(notify.EVENTS) == {
        "user.signup_pending",
        "user.signup_auto_approved",
        "user.approved",
        "user.declined",
        "user.password_reset_requested",
        "user.password_set",
        "admin.invitee_password_set",
        "desktop.download_requested",
        "desktop.version_released",
    }


def test_send_download_link_accepts_email_string(clear_resend_env, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "rk")
    calls = []
    notify.set_sender(lambda k, p: calls.append(p) or {"id": "d1"})
    result = notify.send_download_link("authtest-dl@example.com")
    assert result["ok"] is True
    assert "doitaanya.com/download" in calls[0]["html"]
    assert ".dmg" not in calls[0]["html"].lower()


# ---------------------------------------------------------------------
# New desktop version notice
# ---------------------------------------------------------------------


def test_new_version_template_content():
    user = {"email": "ada@real-domain.io", "display_name": "Ada"}
    notes = ["listen: she can hear your meetings", "quote part of a reply; ask about it."]
    subject, html, text = notify._render_new_version(
        "1.2.3", notify._DOWNLOAD_URL, user, notes=notes, platforms=["win32"])
    assert subject == "aanya 1.2.3 is out"
    for blob in (html, text):
        assert "hi Ada," in blob
        assert "there's a new version of the aanya desktop app: 1.2.3." in blob
        # what is new, from the release notes (tidied to the mail's copy rules)
        assert "what's new:" in blob
        assert "listen: she can hear your meetings" in blob
        assert "quote part of a reply, ask about it" in blob
        # people who have the app update from inside it
        assert "already have the app? you don't need to download anything." in blob
        assert "Check for Updates" in blob
        # only this person's system is offered
        assert "download for Windows" in blob
        assert "download for macOS" not in blob and "download for Linux" not in blob
        assert "aanya-desktop-latest-x64-setup.exe" in blob
    assert text.endswith("aanya\n\nhttps://doitaanya.com/")
    # Same light-cream + amber brand shell as _render_approved.
    assert "#f5f2ea" in html and "#a8641f" in html


def test_new_version_offers_every_installer_when_the_system_is_unknown():
    _s, html, text = notify._render_new_version("1.2.3", notify._DOWNLOAD_URL, notes=[])
    for blob in (html, text):
        for label in ("download for macOS", "download for Windows", "download for Linux"):
            assert label in blob
        assert "what's new:" not in blob          # no notes: no empty heading
    assert html.count("<a href=") == 4            # three installers and the footer


def test_new_version_buttons_follow_the_systems_on_the_user():
    user = {"email": "a@real-domain.io", "platforms": ["linux", "darwin", "darwin", "plan9"]}
    _s, html, text = notify._render_new_version("1.2.3", notify._DOWNLOAD_URL, user, notes=[])
    assert text.index("download for macOS") < text.index("download for Linux")
    assert "download for Windows" not in text and "download for Windows" not in html


def test_new_version_reads_the_release_notes_file(tmp_path):
    f = tmp_path / "release-notes.json"
    f.write_text(json.dumps({"versions": {"9.9.9": {"notes": [f"note {i}." for i in range(9)]}}}))
    assert notify.release_notes_for("9.9.9", str(f))[0] == "note 0"
    assert notify.release_notes_for("1.0.0", str(f)) == []
    assert notify.release_notes_for("9.9.9", str(tmp_path / "missing.json")) == []
    _s, _h, text = notify._render_new_version(
        "9.9.9", notify._DOWNLOAD_URL, notes=notify.release_notes_for("9.9.9", str(f)))
    assert "- note 5\n" in text and "- note 6" not in text and "and 3 more." in text


def test_new_version_greeting_falls_back_without_a_user():
    _s, html, text = notify._render_new_version("1.2.3", notify._DOWNLOAD_URL)
    assert "hi there," in html and "hi there," in text


def test_new_version_is_escaped_and_cannot_reach_a_header():
    evil = "1.2.3<script>alert(1)</script>\r\nBcc: evil@x.com"
    subject, html, text = notify._render_new_version(evil, notify._DOWNLOAD_URL)
    assert "\r" not in subject and "\n" not in subject
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "\r" not in text
    assert notify._clean_version("  1.0.0\n") == "1.0.0"


def test_send_new_version_sends_one_mail(clear_resend_env, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "rk")
    calls = []
    notify.set_sender(lambda k, p: calls.append(p) or {"id": "v1"})
    result = notify.send_new_version(
        {"email": "ada@real-domain.io", "display_name": "Ada"}, "2.0.0"
    )
    assert result["ok"] is True
    assert calls[0]["to"] == ["ada@real-domain.io"]
    assert calls[0]["subject"] == "aanya 2.0.0 is out"
    assert "aanya-desktop-latest-arm64.dmg" in calls[0]["html"]


def test_send_new_version_missing_email_is_skipped(clear_resend_env, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "rk")
    notify.set_sender(lambda k, p: pytest.fail("must not send without a recipient"))
    for target in ({}, {"email": "  "}, "", None):
        result = notify.send_new_version(target, "2.0.0")
        assert result["ok"] is False and result["skipped"] is True
        assert result["reason"] == "skipped: missing recipient email"


def test_version_released_event_dispatches_to_send_new_version(clear_resend_env, monkeypatch):
    monkeypatch.setenv("RESEND_API_KEY", "rk")
    calls = []
    notify.set_sender(lambda k, p: calls.append(p) or {"id": "e1"})
    result = notify.emit(
        "desktop.version_released",
        sync=True,
        user={"email": "ada@real-domain.io", "display_name": "Ada"},
        version="3.1.0",
        ignored_extra="x",
    )
    assert result["ok"] is True
    assert calls[0]["subject"] == "aanya 3.1.0 is out"


def test_version_released_event_without_key_never_raises(clear_resend_env):
    result = notify.emit(
        "desktop.version_released", sync=True,
        user={"email": "ada@real-domain.io"}, version="3.1.0",
    )
    assert result["ok"] is False and result["skipped"] is True


# ---------------------------------------------------------------------
# Soft-fail wiring (DB) — the critical proof
# ---------------------------------------------------------------------


@requires_db
def test_soft_fail_signup_and_approve_survive_broken_email(
    client, created_emails, clear_resend_env, monkeypatch,
):
    """Missing key + raising sender must not break signup or approval."""
    _block_urlopen(monkeypatch)

    def boom(_api_key, _payload):
        raise RuntimeError("email must not be required")

    notify.set_sender(boom)

    # Force sync so any raise would land in-request if soft-fail were broken.
    orig_emit = notify.emit

    def sync_emit(event, sync=False, **kwargs):
        return orig_emit(event, sync=True, **kwargs)

    monkeypatch.setattr(notify, "emit", sync_emit)

    c, _srv = client
    email = _fresh_email("softfail")
    created_emails.append(email)

    r = c.post(
        "/auth/signup",
        json={"email": email, "password": "hunter2222", "display_name": "Soft"},
        headers=_ip(1),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "pending"
    assert body["requires_approval"] is True
    user_id = body["user"]["id"]

    ar = c.post(f"/admin/users/{user_id}/approve", headers=GOOD)
    assert ar.status_code == 200, ar.text
    assert ar.json()["ok"] is True
    assert ar.json()["user"]["status"] == "active"


@requires_db
def test_signup_and_approve_send_expected_templates(
    client, created_emails, clear_resend_env, monkeypatch,
):
    monkeypatch.setenv("RESEND_API_KEY", "rk_wiring")
    _block_urlopen(monkeypatch)
    calls = []

    def fake(api_key, payload):
        calls.append(payload)
        return {"id": f"msg_{len(calls)}"}

    notify.set_sender(fake)
    orig_emit = notify.emit

    def sync_emit(event, sync=False, **kwargs):
        return orig_emit(event, sync=True, **kwargs)

    monkeypatch.setattr(notify, "emit", sync_emit)

    c, _srv = client
    email = _fresh_email("wired")
    created_emails.append(email)

    r = c.post(
        "/auth/signup",
        json={"email": email, "password": "hunter2222", "display_name": "Wired"},
        headers=_ip(2),
    )
    assert r.status_code == 200
    user_id = r.json()["user"]["id"]
    assert len(calls) == 1
    assert calls[0]["to"] == [email]
    assert "invitation" in calls[0]["subject"].lower()

    ar = c.post(f"/admin/users/{user_id}/approve", headers=GOOD)
    assert ar.status_code == 200
    assert len(calls) == 2
    assert calls[1]["to"] == [email]
    assert "you're in" in calls[1]["subject"].lower() or "in" in calls[1]["subject"].lower()
    approved_blob = (calls[1]["html"] + calls[1]["text"]).lower()
    assert "https://doitaanya.com/download" in approved_blob
    assert "password" in approved_blob
    assert notify._APPROVED_CTA_LABEL in calls[1]["html"]
