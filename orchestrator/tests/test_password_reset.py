"""Setting and resetting a password through an emailed one-time link.

Real Postgres (the same rule as test_auth.py: skips, and says so, when
DATABASE_URL isn't usable). Emails are captured by replacing notify.emit, so
nothing is sent; the templates are checked on their own.
"""

from __future__ import annotations

import hashlib
import importlib
import os
import re
import uuid

import pytest
from fastapi.testclient import TestClient

from orchestrator import auth_store, notify, password_reset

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


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    monkeypatch.delenv("AANYA_PASSWORD_RATE", raising=False)
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    password_reset.reset_limits()

    sent: list[tuple[str, dict]] = []
    monkeypatch.setattr(notify, "emit", lambda event, sync=False, **kw: sent.append((event, kw)))
    made: list[str] = []
    yield TestClient(srv.app), sent, made
    if made and _db_available():
        import psycopg

        try:
            with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM users WHERE lower(email) = ANY(%s)",
                                ([e.lower() for e in made],))
                conn.commit()
        except Exception:
            pass
    password_reset.reset_limits()


def _active_user(c, made, password="old-password-1", tag=""):
    email = f"pwtest-{tag}{uuid.uuid4().hex[:10]}@example.com"
    made.append(email)
    r = c.post("/auth/signup", json={"email": email, "password": password, "display_name": "Sam"})
    assert r.status_code == 200, r.text
    uid = r.json()["user"]["id"]
    assert c.post(f"/admin/users/{uid}/approve", headers=GOOD).status_code == 200
    return email, uuid.UUID(uid)


def _login(c, email, password):
    return c.post("/auth/login", json={"email": email, "password": password})


def _token_from(sent):
    event, kw = [x for x in sent if x[0] == "user.password_reset_requested"][-1]
    m = re.search(r"#t=([A-Za-z0-9_\-]+)$", kw["url"])
    assert m, kw["url"]
    return m.group(1), kw


# --------------------------------------------------------------- forgot


@requires_db
def test_forgot_for_an_active_account_sends_one_link_with_the_token_in_the_fragment(env):
    c, sent, made = env
    email, _ = _active_user(c, made)
    r = c.post("/auth/password/forgot", json={"email": email})
    assert r.status_code == 200
    token, kw = _token_from(sent)
    assert kw["url"].startswith("https://doitaanya.com/reset-password#t=")
    assert "?" not in kw["url"], "the token must not be in the query string"
    assert "no-store" in r.headers["cache-control"]
    assert token not in r.text


@requires_db
def test_forgot_looks_the_same_whether_or_not_the_account_exists(env):
    c, sent, made = env
    email, _ = _active_user(c, made)
    real = c.post("/auth/password/forgot", json={"email": email})
    ghost = c.post("/auth/password/forgot", json={"email": "nobody-here@example.com"})
    assert real.status_code == ghost.status_code == 200
    assert real.json() == ghost.json()
    # And nothing is sent for the account that doesn't exist.
    assert len([x for x in sent if x[0] == "user.password_reset_requested"]) == 1


@requires_db
def test_no_link_for_pending_declined_or_the_owner(env):
    c, sent, made = env
    email = f"pwtest-p{uuid.uuid4().hex[:8]}@example.com"
    made.append(email)
    c.post("/auth/signup", json={"email": email, "password": "old-password-1"})
    c.post("/auth/password/forgot", json={"email": email})
    assert not [x for x in sent if x[0] == "user.password_reset_requested"]
    owner = auth_store.owner_resolved_user()
    assert auth_store.create_password_token(owner.user_id) is None


@requires_db
def test_forgot_is_rate_limited_per_email_and_per_address(env):
    c, sent, made = env
    email, _ = _active_user(c, made)
    codes = [c.post("/auth/password/forgot", json={"email": email},
                    headers={"X-Forwarded-For": f"10.1.0.{i}"}).status_code for i in range(5)]
    assert codes[:3] == [200, 200, 200]
    assert codes[3] == 429 and codes[4] == 429
    limited = c.post("/auth/password/forgot", json={"email": email},
                     headers={"X-Forwarded-For": "10.1.0.99"})
    assert limited.status_code == 429 and int(limited.headers["retry-after"]) > 0
    # One address cannot sweep many emails either.
    password_reset.reset_limits()
    codes = [c.post("/auth/password/forgot", json={"email": f"x{i}@example.com"},
                    headers={"X-Forwarded-For": "10.2.0.1"}).status_code for i in range(10)]
    assert codes[:8] == [200] * 8 and codes[8] == 429


def test_forgot_rejects_a_malformed_email(env):
    c, _, _ = env
    assert c.post("/auth/password/forgot", json={"email": "not-an-email"}).status_code == 422


# --------------------------------------------------------------- reset


@requires_db
def test_setting_a_password_works_once_and_signs_everything_out(env):
    c, sent, made = env
    email, uid = _active_user(c, made)
    old_session = _login(c, email, "old-password-1").json()["token"]
    assert c.get("/auth/whoami", headers={"Authorization": f"Bearer {old_session}"}).status_code == 200

    c.post("/auth/password/forgot", json={"email": email})
    token, _ = _token_from(sent)

    check = c.post("/auth/password/check", json={"token": token}).json()
    assert check["valid"] is True and check["purpose"] == "reset"
    assert email.split("@")[0] not in check["email_hint"], "the address must be masked"

    done = c.post("/auth/password/reset", json={"token": token, "password": "brand-new-pass-9"})
    assert done.status_code == 200 and done.json()["ok"] is True

    assert _login(c, email, "brand-new-pass-9").status_code == 200
    assert _login(c, email, "old-password-1").status_code == 401
    # Every device signed in before is out.
    assert c.get("/auth/whoami", headers={"Authorization": f"Bearer {old_session}"}).status_code == 401
    # The notice goes out (a reset, not a welcome).
    event, kw = [x for x in sent if x[0] == "user.password_set"][-1]
    assert kw["welcome"] is False and kw["user"]["email"] == email

    # Used up.
    again = c.post("/auth/password/reset", json={"token": token, "password": "another-pass-77"})
    assert again.status_code == 400 and again.json()["code"] == "invalid_link"
    assert c.post("/auth/password/check", json={"token": token}).json() == {"valid": False}
    assert _login(c, email, "another-pass-77").status_code == 401


@requires_db
def test_a_new_link_cancels_the_older_one(env):
    c, sent, made = env
    email, uid = _active_user(c, made)
    first = auth_store.create_password_token(uid)
    second = auth_store.create_password_token(uid)
    assert c.post("/auth/password/check", json={"token": first}).json() == {"valid": False}
    assert c.post("/auth/password/check", json={"token": second}).json()["valid"] is True


@requires_db
def test_an_expired_link_is_refused_with_the_same_words_as_a_wrong_one(env):
    c, sent, made = env
    email, uid = _active_user(c, made)
    token = auth_store.create_password_token(uid)
    import psycopg

    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE password_tokens SET expires_at = now() - interval '1 minute' "
                        "WHERE user_id = %s", (uid,))
        conn.commit()
    expired = c.post("/auth/password/reset", json={"token": token, "password": "brand-new-pass-9"})
    wrong = c.post("/auth/password/reset", json={"token": "x" * 43, "password": "brand-new-pass-9"})
    assert expired.status_code == wrong.status_code == 400
    assert expired.json() == wrong.json()
    assert _login(c, email, "old-password-1").status_code == 200, "the password must not change"


@requires_db
def test_a_welcome_link_lasts_two_days_a_reset_link_one_hour(env):
    c, sent, made = env
    email, uid = _active_user(c, made)
    import psycopg

    def hours_left(raw):
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT extract(epoch from expires_at - now())/3600 FROM password_tokens "
                            "WHERE token_hash = %s", (hashlib.sha256(raw.encode()).hexdigest(),))
                return float(cur.fetchone()[0])

    assert 0.9 < hours_left(auth_store.create_password_token(uid, "reset")) <= 1.0
    assert 47.9 < hours_left(auth_store.create_password_token(uid, "welcome")) <= 48.0


@requires_db
def test_only_a_hash_of_the_token_is_stored(env):
    c, sent, made = env
    email, uid = _active_user(c, made)
    raw = auth_store.create_password_token(uid)
    import psycopg

    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT token_hash FROM password_tokens WHERE user_id = %s", (uid,))
            stored = [r[0] for r in cur.fetchall()]
    assert raw not in stored
    assert hashlib.sha256(raw.encode()).hexdigest() in stored


@requires_db
def test_a_link_stops_working_if_the_account_is_suspended_afterwards(env):
    c, sent, made = env
    email, uid = _active_user(c, made)
    token = auth_store.create_password_token(uid)
    import psycopg

    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET status = 'suspended' WHERE id = %s", (uid,))
        conn.commit()
    assert c.post("/auth/password/check", json={"token": token}).json() == {"valid": False}
    res = c.post("/auth/password/reset", json={"token": token, "password": "brand-new-pass-9"})
    assert res.status_code == 400


@requires_db
def test_two_requests_racing_on_one_link_cannot_both_win(env):
    c, sent, made = env
    email, uid = _active_user(c, made)
    token = auth_store.create_password_token(uid)
    import concurrent.futures as cf

    def go(pw):
        return auth_store.set_password_with_token(token, pw)

    with cf.ThreadPoolExecutor(4) as pool:
        results = list(pool.map(go, ["first-pass-1111", "second-pass-222", "third-pass-3333", "fourth-pass-444"]))
    assert sum(1 for r in results if r) == 1


@requires_db
def test_password_rules(env):
    c, sent, made = env
    email, uid = _active_user(c, made)
    token = auth_store.create_password_token(uid)
    short = c.post("/auth/password/reset", json={"token": token, "password": "short"})
    assert short.status_code == 422
    huge = c.post("/auth/password/reset", json={"token": token, "password": "a" * 5000})
    assert huge.status_code == 422
    same = c.post("/auth/password/reset", json={"token": token, "password": email.upper()})
    assert same.status_code == 400 and same.json()["code"] == "weak_password"
    # None of those used the link up.
    assert c.post("/auth/password/check", json={"token": token}).json()["valid"] is True


@requires_db
def test_guessing_links_is_throttled(env):
    c, sent, made = env
    codes = [c.post("/auth/password/reset", json={"token": f"guess-{i}-" + "z" * 30,
                                                   "password": "brand-new-pass-9"},
                    headers={"X-Forwarded-For": "10.3.0.1"}).status_code for i in range(14)]
    assert codes[:10] == [400] * 10
    assert 429 in codes[10:]
    other = c.post("/auth/password/reset", json={"token": "z" * 40, "password": "brand-new-pass-9"},
                   headers={"X-Forwarded-For": "10.3.0.2"})
    assert other.status_code == 400, "another address is not blocked"


# --------------------------------------------------------------- emails


def test_the_new_emails_follow_the_house_copy_rules():
    user = {"email": "authtest-copy@example.com", "display_name": "Sam"}
    style = re.compile(r'\sstyle="[^"]*"', re.I)
    emoji = re.compile("[\U0001F300-\U0001F9FF\U00002600-\U000027BF\U0001F600-\U0001F64F\U0001F680-\U0001F6FF]+")
    url = "https://doitaanya.com/reset-password#t=abc123"
    for subject, html, text in (
        notify._render_password_reset(user, url),
        notify._render_password_set(user, True),
        notify._render_password_set(user, False),
    ):
        for part in (subject, style.sub("", html), text):
            assert "—" not in part and ";" not in part and not emoji.search(part)
    subject, html, text = notify._render_password_reset(user, url)
    assert url in text and url in html


def test_the_welcome_email_carries_the_download_page_and_the_reset_notice_does_not():
    user = {"email": "a@example.com", "display_name": "Sam"}
    _, html, text = notify._render_password_set(user, True)
    assert notify._DOWNLOAD_URL in text and "a@example.com" in text
    _, html2, text2 = notify._render_password_set(user, False)
    assert notify._DOWNLOAD_URL not in text2
    assert "wasn't you" in text2


def test_events_are_registered():
    assert "user.password_reset_requested" in notify.EVENTS
    assert "user.password_set" in notify.EVENTS


def test_the_early_access_email_for_each_system():
    user = {"email": "ricardo@example.com", "display_name": "Ricardo Carapeto"}
    link = "https://doitaanya.com/reset-password#t=abc"
    style = re.compile(r'\sstyle="[^"]*"', re.I)
    for platform, label, dl in (("mac", "Mac", "#mac"), ("windows", "Windows", "#windows")):
        subject, html, text = notify._render_early_access(user, link, platform)
        for part in (subject, style.sub("", html), text):
            assert "—" not in part and ";" not in part
        assert link in text and link in html
        assert f"https://doitaanya.com/download{dl}" in text
        assert f"Download aanya for {label}" in text
        assert "ricardo@example.com" in text and "48 hours" in text
        assert "Hi Ricardo," in text, "first name only"
        assert ">Download aanya</a>" in html, "the download is a button"
        assert html.count(f"https://doitaanya.com/download{dl}") >= 2, "button plus a plain fallback link"
    assert "macOS shows a warning" in notify._render_early_access(user, link, "mac")[2]
    assert "More info, then Run anyway" in notify._render_early_access(user, link, "windows")[2]


def test_the_early_access_email_can_bcc_the_operator(monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "send_email", lambda to, subject, html, text=None, account_name=None,
                        bcc=None, cc=None: sent.append((to, bcc)) or {"ok": True})
    notify.send_early_access({"email": "r@example.com", "display_name": "Ricardo"},
                             "https://doitaanya.com/reset-password#t=x", "mac",
                             bcc=["owner@example.com"])
    assert sent == [("r@example.com", ["owner@example.com"])]


def test_the_early_access_email_for_someone_on_more_than_one_system():
    user = {"email": "p@example.com", "display_name": "Parth Patel"}
    subject, html, text = notify._render_early_access(user, "https://doitaanya.com/reset-password#t=x", "any")
    assert "Download aanya for Mac or Windows." in text
    assert "https://doitaanya.com/download\n" in text and "#mac" not in text and "#windows" not in text
    assert "macOS shows a warning" in text and "More info, then Run anyway" in text
    assert ";" not in text and "—" not in text
    assert ">Download aanya</a>" in html


@requires_db
def test_the_operator_is_told_whenever_anyone_sets_or_resets_a_password(env, monkeypatch):
    c, sent, made = env
    monkeypatch.setenv("AANYA_ONBOARDING_NOTIFY_TO", "operator@example.com")
    email, uid = _active_user(c, made)
    for purpose, welcome in (("welcome", True), ("reset", False)):
        token = auth_store.create_password_token(uid, purpose)
        pw = f"brand-new-pass-{purpose}-9"
        assert c.post("/auth/password/reset", json={"token": token, "password": pw}).status_code == 200
        event, kw = [x for x in sent if x[0] == "admin.password_set"][-1]
        assert kw["to"] == "operator@example.com" and kw["user"]["email"] == email
        assert kw["welcome"] is welcome
    assert len([x for x in sent if x[0] == "admin.password_set"]) == 2
    # The person still gets their own notice each time.
    assert len([x for x in sent if x[0] == "user.password_set"]) == 2


@requires_db
def test_the_operator_is_not_told_about_a_failed_attempt(env):
    c, sent, made = env
    r = c.post("/auth/password/reset", json={"token": "z" * 40, "password": "brand-new-pass-9"})
    assert r.status_code == 400
    assert not [x for x in sent if x[0] == "admin.password_set"]


def test_the_operator_alert_follows_the_house_copy_rules():
    user = {"email": "r@example.com", "display_name": "Ricardo"}
    style = re.compile(r'\sstyle="[^"]*"', re.I)
    for welcome, subject_expected in ((True, "Ricardo set their password"), (False, "Ricardo reset their password")):
        subject, html, text = notify._render_password_set_admin(user, welcome)
        assert subject == subject_expected
        for part in (subject, style.sub("", html), text):
            assert "—" not in part and ";" not in part
        assert "r@example.com" in text
    assert notify._render_password_set_admin({"email": "a@b.test", "display_name": ""})[0] == "a@b.test reset their password"
