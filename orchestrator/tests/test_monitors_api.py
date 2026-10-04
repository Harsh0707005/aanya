"""Tests for the read-only monitors API (GET /monitors, GET /monitors/{id})
added to orchestrator/server.py on top of orchestrator/watchers/store.py.

The store is faked throughout (the real one needs DATABASE_URL and lives in
its own tests — test_watchers_store.py): what is under test here is the
CONTRACT the desktop app consumes, the route/auth wiring, and the
degrade-never-crash behaviour, none of which should depend on a live
Postgres. `TestClient(srv.app)` is intentionally used WITHOUT a `with` block,
exactly like test_pwa_server.py — that keeps the module's startup hook (the
deploy watcher, the release-notice watcher) from running during tests.
"""

from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient

TOKEN = "unit-test-token"
GOOD = {"Authorization": f"Bearer {TOKEN}"}

MONITOR_KEYS = {
    "id",
    "name",
    "type",
    "status",
    "created_at",
    "last_event_at",
    "last_error",
    "event_count",
    "last_summary",
}
EVENT_KEYS = {
    "id",
    "at",
    "kind",
    "title",
    "summary",
    "found",
    "task_id",
    "task_status",
}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    # The scheduled half of /monitors reads the schedule store; keep it
    # hermetic (and off the real DB) unless a test overrides it. See the
    # dedicated scheduled-monitor tests in test_monitor_sources.py.
    monkeypatch.setattr(
        srv.schedule_store,
        "schedules_snapshot",
        lambda: {"ok": True, "error": None, "schedules": [], "run_counts": {}, "latest_runs": {}},
    )
    # Tests below overwrite these store functions directly; restore them so the
    # fakes cannot leak into other suites that exercise the real store.
    saved = {n: getattr(srv.watcher_store, n) for n in ("monitors_snapshot", "monitor_detail")}
    yield TestClient(srv.app), srv
    for n, fn in saved.items():
        setattr(srv.watcher_store, n, fn)


def _row(**over):
    row = {
        "id": 7,
        "type": "gmail_imap",
        "name": "Inbox watch",
        "config": {"account_name": "primary"},
        "instructions": "",
        "status": "running",
        "last_event_at": "2026-10-03T06:52:28.426872+05:30",
        "last_error": None,
        "created_at": "2026-10-02T07:37:29.008309+05:30",
    }
    row.update(over)
    return row


def _event(eid: int, payload: dict, at: str) -> dict:
    return {"id": eid, "payload": payload, "created_at": at}


def _fake_snapshot(srv, *, ok=True, error=None, rows=None, counts=None, latest=None):
    srv.watcher_store.monitors_snapshot = lambda: {
        "ok": ok,
        "error": error,
        "watchers": rows or [],
        "event_counts": counts or {},
        "latest_events": latest or {},
    }


def _fake_detail(srv, payload: dict):
    calls: list = []

    def fake(watcher_id, limit=50):
        calls.append((watcher_id, limit))
        return payload

    srv.watcher_store.monitor_detail = fake
    return calls


# ------------------------------------------------------------------ auth

def test_monitors_requires_auth(client):
    api, _ = client
    assert api.get("/monitors").status_code == 401
    assert api.get("/monitors/1").status_code == 401


def test_detail_requires_auth_before_any_lookup(client):
    api, srv = client
    calls = _fake_detail(srv, {"ok": True, "found": False, "watcher": None, "events": [], "event_count": 0})
    assert api.get("/monitors/1").status_code == 401
    assert calls == []


# ---------------------------------------------------------------- /monitors

def test_list_shape_and_derived_summary(client):
    api, srv = client
    _fake_snapshot(
        srv,
        rows=[_row()],
        counts={7: 12},
        latest={7: {"source": "gmail_imap", "from": "a@b.com", "subject": "Hello"}},
    )
    srv._watcher_daemon_alive = lambda: True

    body = api.get("/monitors", headers=GOOD).json()

    # "scheduled" is the scheduled-jobs half of the monitors list (see the
    # dedicated tests in test_monitor_sources.py); the rest are the documented
    # degrade/daemon hints.
    assert sorted(body) == ["daemon", "degraded", "monitors", "note", "scheduled"]
    assert body["scheduled"] == []
    assert body["degraded"] is False
    assert body["daemon"] is True
    assert body["note"] is None
    assert len(body["monitors"]) == 1
    m = body["monitors"][0]
    assert set(m) == MONITOR_KEYS
    assert m["id"] == 7
    assert m["event_count"] == 12
    assert m["last_summary"] == "a@b.com: Hello"
    assert m["created_at"].startswith("2026-10-02T07:37:29")


def test_list_shows_zero_count_and_null_summary_for_a_quiet_monitor(client):
    api, srv = client
    _fake_snapshot(srv, rows=[_row(last_event_at=None)], counts={}, latest={})
    srv._watcher_daemon_alive = lambda: True

    m = api.get("/monitors", headers=GOOD).json()["monitors"][0]
    assert m["event_count"] == 0
    assert m["last_event_at"] is None
    assert m["last_summary"] is None


def test_list_empty_store_is_a_clean_empty_result(client):
    api, srv = client
    _fake_snapshot(srv)
    srv._watcher_daemon_alive = lambda: True

    body = api.get("/monitors", headers=GOOD).json()
    assert body["monitors"] == []
    assert body["scheduled"] == []
    assert body["degraded"] is False
    assert body["note"] is None


def test_unreachable_db_is_200_degraded_not_500(client):
    api, srv = client
    _fake_snapshot(srv, ok=False, error="connection refused")
    srv._watcher_daemon_alive = lambda: True

    r = api.get("/monitors", headers=GOOD)
    assert r.status_code == 200
    body = r.json()
    assert body["monitors"] == []
    assert body["degraded"] is True
    assert "connection refused" in body["note"]


def test_daemon_down_is_reported_in_note_but_data_still_returned(client):
    api, srv = client
    _fake_snapshot(srv, rows=[_row()], counts={7: 1})
    srv._watcher_daemon_alive = lambda: False

    body = api.get("/monitors", headers=GOOD).json()
    assert body["daemon"] is False
    assert body["degraded"] is False  # data is real, just not live
    assert len(body["monitors"]) == 1
    assert "daemon is not reachable" in body["note"]


# ----------------------------------------------------------- /monitors/{id}

def test_detail_shape_events_newest_first_and_null_task_link(client):
    api, srv = client
    calls = _fake_detail(
        srv,
        {
            "ok": True,
            "found": True,
            "watcher": _row(),
            "event_count": 2,
            "events": [
                _event(11, {"source": "web_page", "url": "https://x.test", "snippet": "new"}, "2026-10-03T06:52:28+05:30"),
                _event(10, {"source": "gmail_imap", "from": "a@b.com", "subject": "Hi"}, "2026-10-02T06:52:28+05:30"),
            ],
        },
    )
    srv._watcher_daemon_alive = lambda: True

    body = api.get("/monitors/7", headers=GOOD).json()

    assert sorted(body) == ["daemon", "degraded", "events", "monitor", "note"]
    assert set(body["monitor"]) == MONITOR_KEYS
    assert body["monitor"]["event_count"] == 2
    assert body["monitor"]["last_summary"] == "new"  # newest event drives it
    assert [e["id"] for e in body["events"]] == [11, 10]  # store order preserved
    for ev in body["events"]:
        assert set(ev) == EVENT_KEYS
        assert ev["found"] is True
        assert ev["task_id"] is None
        assert ev["task_status"] is None
    assert body["events"][0]["kind"] == "web_page"
    assert body["events"][0]["title"] == "Page changed: https://x.test"
    assert body["events"][1]["title"] == "Hi"
    assert body["events"][1]["summary"] == "a@b.com: Hi"
    assert calls == [(7, 50)]


def test_detail_limit_default_and_hard_cap(client):
    api, srv = client
    detail = {"ok": True, "found": True, "watcher": _row(), "events": [], "event_count": 0}
    calls = _fake_detail(srv, detail)
    srv._watcher_daemon_alive = lambda: True

    api.get("/monitors/7", headers=GOOD)
    api.get("/monitors/7?limit=10", headers=GOOD)
    api.get("/monitors/7?limit=99999", headers=GOOD)  # hard max 200
    api.get("/monitors/7?limit=0", headers=GOOD)  # floored at 1, never a bad LIMIT
    api.get("/monitors/7?limit=-4", headers=GOOD)

    assert [limit for _, limit in calls] == [50, 10, 200, 1, 1]
    assert {wid for wid, _ in calls} == {7}


def test_unknown_monitor_is_a_clean_404_json(client):
    api, srv = client
    _fake_detail(srv, {"ok": True, "found": False, "watcher": None, "events": [], "event_count": 0})

    r = api.get("/monitors/999999", headers=GOOD)
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/json")
    assert r.json() == {"error": "no monitor '999999'"}


def test_detail_store_unreachable_is_200_degraded(client):
    api, srv = client
    _fake_detail(srv, {"ok": False, "error": "db down", "found": False, "watcher": None, "events": [], "event_count": 0})
    srv._watcher_daemon_alive = lambda: True

    r = api.get("/monitors/7", headers=GOOD)
    assert r.status_code == 200
    body = r.json()
    assert body["monitor"] is None  # documented degraded-only shape
    assert body["events"] == []
    assert body["degraded"] is True
    assert "db down" in body["note"]


def test_monitors_route_wins_over_the_static_mount(client):
    """A route registered after the PwaStaticFiles mount at "/" would be
    swallowed by it (the mount serves index.html for anything unmatched), so
    this pins that /monitors is JSON and not the PWA shell."""
    api, srv = client
    _fake_snapshot(srv)
    srv._watcher_daemon_alive = lambda: True

    r = api.get("/monitors", headers=GOOD)
    assert r.headers["content-type"].startswith("application/json")
    assert "<!DOCTYPE html" not in r.text
    # ...and the static mount is still doing its own job.
    assert api.get("/").status_code == 200


# ----------------------------------------------------------- derivation

def test_found_prefers_an_explicit_payload_signal(client):
    _, srv = client
    assert srv._monitor_event_found({"found": False}) is False
    assert srv._monitor_event_found({"changed": False}) is False
    assert srv._monitor_event_found({"new": True}) is True
    assert srv._monitor_event_found({"new_count": 0}) is False
    assert srv._monitor_event_found({"new_count": 3}) is True
    assert srv._monitor_event_found({"new_items": []}) is False
    assert srv._monitor_event_found({"new_items": [1]}) is True
    # No signal in the payload -> the documented best-effort default: a
    # watcher_events row only exists because a source emitted.
    assert srv._monitor_event_found({"source": "gmail_imap", "subject": "x"}) is True
    assert srv._monitor_event_found({}) is True


def test_title_and_summary_are_derived_per_source(client):
    _, srv = client
    gmail = {"source": "gmail_imap", "from": "a@b.com", "subject": "Hi there"}
    assert srv._monitor_event_title(gmail, "fallback") == "Hi there"
    assert srv._monitor_event_summary(gmail) == "a@b.com: Hi there"
    # An email with no subject still gets a usable title.
    assert srv._monitor_event_title({"source": "gmail_imap"}, "fallback") == "New email"

    page = {"source": "web_page", "url": "https://x.test", "snippet": " one\n two "}
    assert srv._monitor_event_title(page, "fallback") == "Page changed: https://x.test"
    assert srv._monitor_event_summary(page) == "one two"

    dom = {"source": "browser_dom", "url": "https://x.com/messages", "text": "New DM"}
    assert srv._monitor_event_title(dom, "fallback") == "New item on https://x.com/messages"
    assert srv._monitor_event_summary(dom) == "New DM"

    # Unknown source / empty payload: never raises, never invents text.
    assert srv._monitor_event_title({}, "My monitor") == "My monitor"
    assert srv._monitor_event_summary({}) == ""


def test_iso_or_none_accepts_datetime_and_string(client):
    from datetime import datetime, timezone

    _, srv = client
    assert srv._iso_or_none(None) is None
    assert srv._iso_or_none(datetime(2026, 10, 3, 1, 2, 3, tzinfo=timezone.utc)).startswith("2026-10-03T01:02:03")
    assert srv._iso_or_none("2026-10-03T06:52:28+05:30") == "2026-10-03T06:52:28+05:30"
