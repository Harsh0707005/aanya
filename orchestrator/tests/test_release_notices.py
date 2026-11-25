"""Tests for orchestrator/release_notices.py — new-desktop-version emails.

Fully hermetic: the feed is an injected fetcher, state is an in-memory store,
accounts come from a monkeypatched ``auth_store.list_users``, and mail goes to
a recording fake. No network, no database, no real email.
"""

from __future__ import annotations

import copy
import threading
import time

import pytest

from orchestrator import auth_store, notify, release_notices as rn

VALID = {
    "version": "1.2.0",
    "dmg_url": "https://example-bucket.s3.amazonaws.com/desktop/aanya-1.2.0.dmg",
    "sha256": "a" * 64,
    "size_bytes": 123456789,
    "released_at": "2026-09-24T10:00:00Z",
    "min_macos": "12.0",
}


class MemStore:
    """In-memory stand-in for the Postgres state store (same interface)."""

    def __init__(self, available: bool = True):
        self._available = available
        self.rows: dict[str, dict] = {}
        self.writes = 0  # every state mutation, so "no state changed" is provable

    def available(self):
        return self._available

    def get_row(self, version):
        r = self.rows.get(version)
        return dict(r) if r else None

    def claim(self, version, status, note="", replace_seed=False):
        with_lock = self.rows.get(version)
        if with_lock is not None and not (replace_seed and with_lock["status"] == "seed"):
            return False
        self.rows[version] = {
            "version": version, "status": status, "sent_count": 0,
            "recipients": "", "note": note, "notified_at": None,
        }
        self.writes += 1
        return True

    def mark_sent(self, version, sent_count, recipients):
        self.rows[version].update(
            status="sent" if sent_count > 0 else "failed",
            sent_count=sent_count,
            recipients=recipients,
        )
        self.writes += 1

    def all_rows(self):
        return [dict(r) for r in self.rows.values()]

    def any_rows(self):
        return bool(self.rows)


def _user(email, name="", status="active"):
    return {"email": email, "display_name": name, "status": status}


@pytest.fixture
def env(monkeypatch):
    """Injected feed + store + users + recording mailer; everything reset after."""
    monkeypatch.delenv("AANYA_RELEASE_FEED_URL", raising=False)
    monkeypatch.setattr(rn, "_SEND_GAP_SECONDS", 0)
    store = MemStore()
    feed = {"manifest": copy.deepcopy(VALID), "calls": 0}
    sent: list[dict] = []
    users = {
        "active": [
            _user("ada@real-domain.io", "Ada"),
            _user("bob@real-domain.io"),
            _user("owner@aanya.local", "Owner"),
            _user("devicelink.test.2026@example.com"),
        ],
        "pending": [_user("pending@real-domain.io", status="pending")],
        "declined": [_user("declined@real-domain.io", status="declined")],
    }

    def fetcher(url, timeout):
        feed["calls"] += 1
        m = feed["manifest"]
        if isinstance(m, Exception):
            raise m
        return m

    def list_users(limit=50, offset=0, status=None):
        pool = users[status] if status else sum(users.values(), [])
        return pool[offset:offset + limit]

    def send_new_version(user, version, account_name=None):
        sent.append({"user": user, "version": version})
        return {"ok": True, "id": f"id-{len(sent)}"}

    rn.set_fetcher(fetcher)
    rn.set_state_store(store)
    monkeypatch.setattr(auth_store, "list_users", list_users)
    monkeypatch.setattr(notify, "send_new_version", send_new_version)
    monkeypatch.setattr(rn, "_unavailable_logged", False)
    yield type("Env", (), {"store": store, "feed": feed, "sent": sent, "users": users})
    rn.reset_fetcher()
    rn.reset_state_store()
    rn.stop_background()


def _sent_emails(env):
    return sorted(s["user"]["email"] for s in env.sent)


# --- manifest validation -----------------------------------------------------


def test_valid_manifest_accepted():
    assert rn.validate_manifest(copy.deepcopy(VALID)) == VALID


def _mutations():
    def drop(field):
        return lambda m: m.pop(field)

    return {
        "missing version": drop("version"),
        "missing dmg_url": drop("dmg_url"),
        "missing sha256": drop("sha256"),
        "missing released_at": drop("released_at"),
        "missing min_macos": drop("min_macos"),
        "http dmg_url": lambda m: m.update(dmg_url="http://insecure.example/a.dmg"),
        "zero size": lambda m: m.update(size_bytes=0),
        "negative size": lambda m: m.update(size_bytes=-5),
        "nan size": lambda m: m.update(size_bytes=float("nan")),
        "inf size": lambda m: m.update(size_bytes=float("inf")),
        "bool size": lambda m: m.update(size_bytes=True),
        "string size": lambda m: m.update(size_bytes="123"),
        "empty sha256": lambda m: m.update(sha256="  "),
        "non-version version": lambda m: m.update(version="latest"),
        "single-number version": lambda m: m.update(version="7"),
        "newline version": lambda m: m.update(version="1.2.3\nBcc: evil@x.com"),
        "trailing-newline version": lambda m: m.update(version="1.2.3\n"),
        "non-string version": lambda m: m.update(version=1.2),
    }


@pytest.mark.parametrize("name", list(_mutations()))
def test_malformed_manifest_rejected_and_check_sends_nothing(env, name):
    bad = copy.deepcopy(VALID)
    _mutations()[name](bad)
    assert rn.validate_manifest(copy.deepcopy(bad)) is None

    env.feed["manifest"] = bad
    res = rn.check_once()
    assert res["status"] == "feed_unavailable"
    assert res["sent"] == 0
    assert env.sent == []
    assert env.store.rows == {} and env.store.writes == 0


@pytest.mark.parametrize("obj", [[], "not json", 3, None])
def test_non_object_manifest_rejected(env, obj):
    assert rn.validate_manifest(obj) is None
    env.feed["manifest"] = obj
    assert rn.check_once()["status"] == "feed_unavailable"
    assert env.sent == [] and env.store.writes == 0


def test_fetch_manifest_never_raises_and_returns_none(capsys):
    def boom(url, timeout):
        raise OSError("network down")

    rn.set_fetcher(boom)
    try:
        assert rn.fetch_manifest() is None
    finally:
        rn.reset_fetcher()
    assert "[release-notice]" in capsys.readouterr().err


def test_real_fetcher_rejects_non_http_scheme(capsys, monkeypatch):
    monkeypatch.setenv("AANYA_RELEASE_FEED_URL", "file:///etc/passwd")
    assert rn.fetch_manifest() is None
    assert "unsupported feed URL scheme" in capsys.readouterr().err


def test_feed_url_default_and_override(monkeypatch):
    monkeypatch.delenv("AANYA_RELEASE_FEED_URL", raising=False)
    assert rn.feed_url() == rn.MANIFEST_URL
    assert rn.MANIFEST_URL.endswith("/desktop/latest.json")
    monkeypatch.setenv("AANYA_RELEASE_FEED_URL", "https://x.test/l.json")
    assert rn.feed_url() == "https://x.test/l.json"


def test_manifest_url_matches_desktop_updater_feed():
    """The canonical URL must stay identical to desktop/main.js UPDATE_FEED_URL."""
    import pathlib
    import re

    main_js = pathlib.Path(__file__).resolve().parents[2] / "desktop" / "main.js"
    if not main_js.is_file():
        pytest.skip("desktop/main.js not present")
    m = re.search(r"UPDATE_FEED_URL\s*=\s*\n?\s*'([^']+)'", main_js.read_text())
    assert m, "UPDATE_FEED_URL not found in desktop/main.js"
    assert m.group(1) == rn.MANIFEST_URL


# --- check_once: seed / idempotency / genuine release ------------------------


def test_first_run_seeds_current_version_and_sends_nothing(env, capsys):
    res = rn.check_once()
    assert res["status"] == "seeded" and res["sent"] == 0
    assert env.sent == []
    assert env.store.rows["1.2.0"]["status"] == "seed"
    assert "first run: seeded baseline at 1.2.0; no mail sent" in capsys.readouterr().err


def test_rerun_same_version_sends_nothing(env, capsys):
    rn.check_once()  # seed
    env.feed["manifest"]["version"] = "1.3.0"
    first = rn.check_once()
    assert first["status"] == "sent" and first["sent"] == 2
    n = len(env.sent)
    writes = env.store.writes

    for _ in range(3):
        again = rn.check_once()
        assert again["status"] == "already_handled" and again["sent"] == 0
    assert len(env.sent) == n
    assert env.store.writes == writes
    assert "already handled" in capsys.readouterr().err


def test_seed_then_same_version_never_mails(env):
    rn.check_once()
    rn.check_once()
    assert env.sent == []


def test_higher_version_mails_only_active_deliverable_accounts(env):
    rn.check_once()  # seed 1.2.0
    env.feed["manifest"]["version"] = "1.3.0"
    res = rn.check_once()
    assert res == {"status": "sent", "version": "1.3.0", "sent": 2, "total": 2}
    assert _sent_emails(env) == ["ada@real-domain.io", "bob@real-domain.io"]
    assert all(s["version"] == "1.3.0" for s in env.sent)
    row = env.store.rows["1.3.0"]
    assert row["status"] == "sent" and row["sent_count"] == 2
    assert set(row["recipients"].split(",")) == {"ada@real-domain.io", "bob@real-domain.io"}


def test_pending_declined_and_non_deliverable_excluded(env, capsys):
    rn.check_once()
    env.feed["manifest"]["version"] = "1.3.0"
    rn.check_once()
    emails = _sent_emails(env)
    for excluded in (
        "pending@real-domain.io",
        "declined@real-domain.io",
        "owner@aanya.local",
        "devicelink.test.2026@example.com",
    ):
        assert excluded not in emails
    err = capsys.readouterr().err
    assert "skipping non-deliverable address: owner@aanya.local" in err
    assert "skipping non-deliverable address: devicelink.test.2026@example.com" in err
    assert "version 1.3.0: sent 2 of 2" in err


def test_feed_unreachable_sends_nothing_and_changes_no_state(env):
    env.feed["manifest"] = OSError("connection refused")
    res = rn.check_once()
    assert res["status"] == "feed_unavailable" and res["sent"] == 0
    assert env.sent == [] and env.store.writes == 0


def test_dry_run_sends_nothing_and_leaves_state_untouched(env):
    # first-run seed path
    res = rn.check_once(dry_run=True)
    assert res["status"] == "dry_run" and res["sent"] == 0
    assert env.store.rows == {} and env.store.writes == 0

    # genuine-release path
    rn.check_once()  # real seed
    seeded_writes = env.store.writes
    env.feed["manifest"]["version"] = "1.3.0"
    res = rn.check_once(dry_run=True)
    assert res["status"] == "dry_run" and res["total"] == 2 and res["sent"] == 0
    assert env.sent == []
    assert "1.3.0" not in env.store.rows and env.store.writes == seeded_writes

    direct = rn.notify_version("1.3.0", dry_run=True)
    assert direct["status"] == "dry_run" and env.sent == [] and "1.3.0" not in env.store.rows


def test_store_unavailable_fails_closed(env, capsys):
    env.store._available = False
    res = rn.check_once()
    assert res["status"] == "state_unavailable" and res["sent"] == 0
    assert env.sent == []
    # ...and the outage is announced once, not on every poll.
    rn.check_once()
    rn.check_once()
    assert capsys.readouterr().err.count("state store unavailable") == 1


def test_lost_claim_race_sends_nothing(env):
    """Someone else creates the row between our read and our claim."""
    rn.check_once()
    env.feed["manifest"]["version"] = "1.3.0"
    real_claim = env.store.claim

    def racing_claim(version, status, note="", replace_seed=False):
        env.store.rows[version] = {"version": version, "status": "sent", "sent_count": 9,
                                   "recipients": "", "note": "", "notified_at": None}
        return real_claim(version, status, note, replace_seed)

    env.store.claim = racing_claim
    res = rn.check_once()
    assert res["status"] == "already_handled" and res["sent"] == 0
    assert env.sent == []


def test_send_failures_are_counted_and_never_raise(env, monkeypatch):
    rn.check_once()
    env.feed["manifest"]["version"] = "1.3.0"

    def flaky(user, version, account_name=None):
        if user["email"].startswith("ada"):
            raise RuntimeError("resend exploded")
        return {"ok": True}

    monkeypatch.setattr(notify, "send_new_version", flaky)
    res = rn.check_once()
    assert res["sent"] == 1 and res["total"] == 2
    assert env.store.rows["1.3.0"]["sent_count"] == 1


def test_all_sends_failing_is_recorded_as_failed_not_sent(env, monkeypatch):
    rn.check_once()
    env.feed["manifest"]["version"] = "1.3.0"
    monkeypatch.setattr(
        notify, "send_new_version",
        lambda user, version, account_name=None: {"ok": False, "skipped": True},
    )
    res = rn.check_once()
    assert res["status"] == "failed" and res["sent"] == 0
    assert env.store.rows["1.3.0"]["status"] == "failed"


# --- notify_version (operator path) ------------------------------------------


def test_notify_version_seeded_row_needs_include_seeded(env):
    rn.check_once()  # seeds 1.2.0
    blocked = rn.notify_version("1.2.0")
    assert blocked["status"] == "already_handled" and env.sent == []

    go = rn.notify_version("1.2.0", allow_seeded=True)
    assert go["status"] == "sent" and go["sent"] == 2
    assert env.store.rows["1.2.0"]["status"] == "sent"

    # ...and only once: a second go-live attempt finds a real 'sent' row.
    n = len(env.sent)
    again = rn.notify_version("1.2.0", allow_seeded=True)
    assert again["status"] == "already_handled" and len(env.sent) == n


def test_notify_version_include_seeded_does_not_override_sent_rows(env):
    rn.check_once()
    env.feed["manifest"]["version"] = "1.3.0"
    rn.check_once()
    n = len(env.sent)
    res = rn.notify_version("1.3.0", allow_seeded=True)
    assert res["status"] == "already_handled" and len(env.sent) == n


def test_extra_to_added_deduped_and_filtered(env):
    res = rn.notify_version(
        "1.4.0",
        extra_to=["ADA@real-domain.io", "me@real-domain.io", "x@example.org", "nope"],
    )
    assert res["status"] == "sent"
    assert _sent_emails(env) == [
        "ada@real-domain.io", "bob@real-domain.io", "me@real-domain.io",
    ]


def test_notify_version_rejects_bogus_version(env):
    res = rn.notify_version("not-a-version")
    assert res["status"] == "invalid_version" and env.sent == [] and env.store.writes == 0


def test_notify_version_never_raises(env, monkeypatch):
    monkeypatch.setattr(rn, "resolve_recipients", lambda *a, **k: 1 / 0)
    res = rn.notify_version("1.5.0")
    assert res["status"] == "error" and res["sent"] == 0


# --- recipients ---------------------------------------------------------------


@pytest.mark.parametrize("email", [
    "", "no-at-sign", "a@b@c.com", "@real.io", "a@", "a b@real.io",
    "a@real.io\r\nBcc: x@y.io",
    "owner@aanya.local", "x@localhost", "a@example.com", "a@sub.example.com",
    "a@example.org", "a@example.net", "a@host.invalid", "a@host.test", "a@svc.internal",
])
def test_undeliverable_addresses_rejected(email):
    assert rn.is_deliverable(email) is False


@pytest.mark.parametrize("email", ["ada@real-domain.io", "x@gmail.com", "a.b+c@sub.corp.co.uk"])
def test_deliverable_addresses_accepted(email):
    assert rn.is_deliverable(email) is True


def test_recipients_paginate_until_short_page(env):
    env.users["active"] = [_user(f"u{i}@real-domain.io") for i in range(250)]
    assert len(rn.resolve_recipients()) == 250


def test_recipients_paginate_exact_page_multiple(env):
    env.users["active"] = [_user(f"u{i}@real-domain.io") for i in range(200)]
    assert len(rn.resolve_recipients()) == 200


# --- background watcher --------------------------------------------------------


def test_start_background_is_idempotent_and_never_dies(env, monkeypatch):
    monkeypatch.setattr(rn, "_STARTUP_DELAY_SECONDS", 0)
    ticks = []

    def tick(*, dry_run=False):
        ticks.append(1)
        raise RuntimeError("tick blew up")  # the loop must survive this

    monkeypatch.setattr(rn, "check_once", tick)
    rn.start_background(interval=0.05, force=True)
    rn.start_background(interval=0.05, force=True)  # second call is a no-op
    threads = [t for t in threading.enumerate() if t.name == "release-notice-watcher"]
    assert len(threads) == 1 and threads[0].daemon

    deadline = time.time() + 3
    while len(ticks) < 2 and time.time() < deadline:
        time.sleep(0.02)
    assert len(ticks) >= 2  # kept going after the first exception
    rn.stop_background()


def test_start_background_disabled_under_pytest_and_by_env(monkeypatch):
    rn.stop_background()
    rn.start_background()  # PYTEST_CURRENT_TEST is set → no thread
    assert not [t for t in threading.enumerate() if t.name == "release-notice-watcher"]
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("AANYA_RELEASE_NOTICES", "0")
    rn.start_background()
    assert not [t for t in threading.enumerate() if t.name == "release-notice-watcher"]


def test_interval_from_env(monkeypatch):
    monkeypatch.delenv("AANYA_RELEASE_CHECK_SECONDS", raising=False)
    assert rn._interval_from_env() == 900
    monkeypatch.setenv("AANYA_RELEASE_CHECK_SECONDS", "300")
    assert rn._interval_from_env() == 300
    monkeypatch.setenv("AANYA_RELEASE_CHECK_SECONDS", "junk")
    assert rn._interval_from_env() == 900
    monkeypatch.setenv("AANYA_RELEASE_CHECK_SECONDS", "1")
    assert rn._interval_from_env() == 60  # floored so a typo can't hammer the feed


# --- CLI ------------------------------------------------------------------------


def test_cli_seed_status_and_notify(env, capsys):
    assert rn.main(["--seed-version", "1.2.0"]) == 0
    assert env.store.rows["1.2.0"]["status"] == "seed" and env.sent == []
    assert rn.main(["--seed-version", "bogus"]) == 1

    capsys.readouterr()
    assert rn.main(["--status"]) == 0
    out = capsys.readouterr().out
    assert "1.2.0" in out and "status=seed" in out
    assert "ada@real-domain.io" in out and "owner@aanya.local" not in out

    assert rn.main(["--notify-version", "1.2.0"]) == 0  # already handled
    assert env.sent == []
    assert rn.main(["--notify-version", "1.2.0", "--include-seeded"]) == 0
    assert len(env.sent) == 2


def test_cli_default_is_check_and_dry_run_is_inert(env):
    assert rn.main(["--dry-run"]) == 0
    assert env.store.writes == 0
    assert rn.main([]) == 0  # default --check → first-run seed
    assert env.store.rows["1.2.0"]["status"] == "seed"
    env.feed["manifest"] = OSError("down")
    assert rn.main([]) == 1


def test_recipients_carry_the_systems_their_devices_reported(env, monkeypatch):
    from orchestrator import device_history

    env.users["active"] = [
        {"id": "u-1", "email": "ada@real-domain.io", "display_name": "Ada"},
        {"id": "u-2", "email": "bo@real-domain.io", "display_name": ""},
    ]
    monkeypatch.setattr(device_history, "for_users", lambda ids: {
        "u-1": [{"platform": "win32"}, {"platform": "darwin"}, {"platform": ""}]})
    got = {r["email"]: r for r in rn.resolve_recipients()}
    assert got["ada@real-domain.io"]["platforms"] == ["darwin", "win32"]
    assert "platforms" not in got["bo@real-domain.io"]     # unknown: the mail offers all three

    monkeypatch.setattr(device_history, "for_users", lambda ids: 1 / 0)
    assert len(rn.resolve_recipients()) == 2               # a device lookup problem never drops anyone


def _per_system_feed(env, monkeypatch, others):
    """Mac feed from ``env``; the Windows / Linux feeds at ``others[name]``."""
    def fetcher(url, timeout):
        for name, version in others.items():
            if url.endswith("/" + name):
                if version is None:
                    raise OSError("not published")
                return {"version": version}
        return env.feed["manifest"]

    rn.set_fetcher(fetcher)
    monkeypatch.setattr(rn, "_first_seen", {})


def test_a_version_is_announced_only_when_every_system_has_it(env, monkeypatch):
    env.store.claim("0.9.0", "seed", "baseline")
    v = env.feed["manifest"]["version"]
    others = {"latest-win.json": "0.9.0", "latest-linux.json": v}
    _per_system_feed(env, monkeypatch, others)

    res = rn.check_once()
    assert res["status"] == "waiting" and res["waiting_for"] == ["latest-win.json"]
    assert env.sent == [] and env.store.get_row(v) is None      # nothing claimed: it can still go out

    others["latest-win.json"] = v
    assert rn.check_once()["sent"] == 2
    assert rn.check_once()["status"] == "already_handled"


def test_a_system_that_never_arrives_does_not_block_the_mail_forever(env, monkeypatch):
    env.store.claim("0.9.0", "seed", "baseline")
    v = env.feed["manifest"]["version"]
    _per_system_feed(env, monkeypatch, {"latest-win.json": None, "latest-linux.json": v})
    assert rn.check_once()["status"] == "waiting"
    rn._first_seen[v] -= rn._HOLD_SECONDS + 1
    assert rn.check_once()["sent"] == 2


def test_the_release_webhook_asks_for_a_check_and_cannot_be_hammered(monkeypatch):
    from fastapi.testclient import TestClient
    from orchestrator import server

    ran = []
    done = threading.Event()
    monkeypatch.setattr(rn, "check_once", lambda **k: (ran.append(1), done.set()))
    monkeypatch.setattr(rn, "_last_nudge", 0.0)
    client = TestClient(server.app)
    assert client.post("/webhook/release").json() == {"ok": True, "checking": True}
    assert done.wait(2)
    assert client.post("/webhook/release").json() == {"ok": True, "checking": False}
    assert ran == [1]
