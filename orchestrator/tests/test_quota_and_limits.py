"""Per-user quota ledger, request rate/in-flight limits and fair worker
scheduling (production mode), plus the dev-mode regressions that prove none of
it changes the single-user Mac behaviour.

Scratch-DB only (DATABASE_URL must point at agent_test): ledger/limit rows and
the users created here carry random ids and are deleted in teardown.
"""

from __future__ import annotations

import importlib
import os
import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from orchestrator import deployment, limits, quota, user_scope
from orchestrator.tasks import runner
from orchestrator.tasks.registry import TaskStatus

requires_db = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL not set")

TOKEN = "unit-test-token"
OWNER = {"Authorization": f"Bearer {TOKEN}"}


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def prod(monkeypatch):
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    quota.clear_caches()
    yield
    quota.clear_caches()


@pytest.fixture
def dev(monkeypatch):
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    quota.clear_caches()
    yield
    quota.clear_caches()


def _conn():
    import psycopg

    return psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)


@pytest.fixture
def probe_users():
    """Track user ids/emails created by a test and delete their rows after."""
    made: dict = {"ids": [], "emails": []}
    yield made
    quota.clear_caches()
    try:
        with _conn() as c:
            for uid in made["ids"]:
                c.execute("DELETE FROM usage_ledger WHERE user_id = %s", (uid,))
                c.execute("DELETE FROM usage_limits WHERE user_id = %s", (uid,))
                c.execute("DELETE FROM limit_settings WHERE scope = %s", (str(uid),))
            c.execute("DELETE FROM limit_settings WHERE scope = 'default'")
            for email in made["emails"]:
                c.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE email = %s)", (email,))
                c.execute("DELETE FROM users WHERE email = %s", (email,))
            c.execute("DELETE FROM tasks WHERE title LIKE 'qltest-%'")
    except Exception:
        pass


def _fresh_uid(made) -> uuid.UUID:
    uid = uuid.uuid4()
    made["ids"].append(str(uid))
    return uid


def _make_user(made, *, admin=False):
    from orchestrator import auth_store

    email = f"quota-{uuid.uuid4().hex[:10]}@example.com"
    made["emails"].append(email)
    user = auth_store.create_user(email, "hunter2222", display_name="Quota Probe")
    uid = user["id"]
    assert auth_store.set_user_status(uid, "active") is not None
    if admin:
        assert auth_store.set_user_admin(uid, True) is not None
    made["ids"].append(str(uid))
    raw, _ = auth_store.create_session(uid)
    return uid, {"Authorization": f"Bearer {raw}"}


def _ledger(uid, **cols):
    base = dict(input_tokens=0, cached_tokens=0, output_tokens=0, model_calls=1, runs=1)
    base.update(cols)
    quota._connect().close()  # ensure the schema exists
    with _conn() as c:
        c.execute(
            "INSERT INTO usage_ledger (user_id, day, input_tokens, cached_tokens, output_tokens, model_calls, runs) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (user_id, day) DO UPDATE SET "
            "input_tokens = EXCLUDED.input_tokens, cached_tokens = EXCLUDED.cached_tokens, "
            "output_tokens = EXCLUDED.output_tokens",
            (str(uid), quota._utc_today(), base["input_tokens"], base["cached_tokens"],
             base["output_tokens"], base["model_calls"], base["runs"]),
        )
    quota.clear_caches()


# ------------------------------------------------------------------ units
def test_units_weight_uncached_cached_and_output():
    assert quota.units({"input": 1000, "cache_read": 0, "output": 0}) == 1000
    assert quota.units({"input": 1000, "cache_read": 1000, "output": 0}) == pytest.approx(100)
    assert quota.units({"input": 1000, "cache_read": 400, "output": 10}) == pytest.approx(600 + 40 + 50)
    # cache_read can never exceed input
    assert quota.units({"input": 100, "cache_read": 900, "output": 0}) == pytest.approx(10)
    assert quota.units({}) == 0 and quota.units(None) == 0


def test_seconds_until_reset_is_bounded_by_a_day():
    assert 1 <= quota.seconds_until_reset() <= 86400


# ------------------------------------------------------- record + check (DB)
@requires_db
def test_record_accumulates_for_the_effective_user_and_check_refuses_over_limit(prod, probe_users):
    uid = _fresh_uid(probe_users)
    with user_scope.acting_as(uid):
        quota.record({"input": 1000, "cache_read": 200, "output": 10, "calls": 2})
        quota.record({"input": 500, "cache_read": 0, "output": 5, "calls": 1})
        t = quota.today()
    assert (t["input"], t["cached"], t["output"], t["calls"], t["runs"]) == (1500, 200, 15, 3, 2)
    assert t["units"] == pytest.approx(1300 + 20 + 75)

    quota.set_limit(uid, 1000)  # an override beats the env default
    with user_scope.acting_as(uid):
        with pytest.raises(quota.QuotaExceeded) as e:
            quota.check()
    assert e.value.retry_after_s >= 1 and "allowance" in e.value.message
    quota.set_limit(uid, 0)  # 0 = unlimited
    with user_scope.acting_as(uid):
        quota.check()
    quota.set_limit(uid, 10**9)
    with user_scope.acting_as(uid):
        quota.check()


@requires_db
def test_default_limit_comes_from_env(prod, probe_users, monkeypatch):
    monkeypatch.setenv("AANYA_QUOTA_DAILY_UNITS", "500")
    uid = _fresh_uid(probe_users)
    _ledger(uid, input_tokens=600)
    with user_scope.acting_as(uid):
        with pytest.raises(quota.QuotaExceeded):
            quota.check()
    monkeypatch.setenv("AANYA_QUOTA_DAILY_UNITS", "0")
    quota.clear_caches()
    with user_scope.acting_as(uid):
        quota.check()


def test_production_default_is_a_monthly_allowance_and_nothing_else(monkeypatch):
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    for k in ("AANYA_QUOTA_DAILY_UNITS", "AANYA_QUOTA_MONTHLY_UNITS", "AANYA_RATE_ASK_PER_MIN", "AANYA_MAX_INFLIGHT_PER_USER"):
        monkeypatch.delenv(k, raising=False)
    from orchestrator import limits
    quota.clear_caches()
    d = quota.default_settings()
    assert quota.default_limit() == 0                      # no daily limit
    assert d["monthly_units"] == 200_000_000 and d["enabled"] is True
    # No limit on how many messages, or how many at once, unless an operator sets one.
    rate, _burst, cap = limits.AskLimiter()._cfg()
    assert rate == 0 and cap == 0
    monkeypatch.setenv("AANYA_RATE_ASK_PER_MIN", "20")
    monkeypatch.setenv("AANYA_MAX_INFLIGHT_PER_USER", "3")
    rate, _burst, cap = limits.AskLimiter()._cfg()
    assert rate == 20 and cap == 3


def test_limits_stay_off_in_dev(monkeypatch):
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    for k in ("AANYA_QUOTA_DAILY_UNITS", "AANYA_RATE_ASK_PER_MIN", "AANYA_MAX_INFLIGHT_PER_USER"):
        monkeypatch.delenv(k, raising=False)
    from orchestrator import limits
    assert quota.default_limit() == 0
    rate, _burst, cap = limits.AskLimiter()._cfg()
    assert rate == 0 and cap == 0


@requires_db
def test_owner_and_admins_are_exempt(prod, probe_users, monkeypatch):
    monkeypatch.setenv("AANYA_QUOTA_DAILY_UNITS", "1")
    owner = user_scope.OWNER_USER_ID
    _ledger(owner, input_tokens=10**7)
    with user_scope.acting_as(owner):
        quota.check()  # exempt
    admin_id, _hdr = _make_user(probe_users, admin=True)
    _ledger(admin_id, input_tokens=10**7)
    with user_scope.acting_as(admin_id):
        assert quota.is_exempt()
        quota.check()
    normal_id, _hdr2 = _make_user(probe_users)
    _ledger(normal_id, input_tokens=10**7)
    with user_scope.acting_as(normal_id):
        assert not quota.is_exempt()
        with pytest.raises(quota.QuotaExceeded):
            quota.check()
    # the real owner's ledger row was written by this test: remove it
    with _conn() as c:
        c.execute("DELETE FROM usage_ledger WHERE user_id = %s AND day = %s", (str(owner), quota._utc_today()))


@requires_db
def test_check_fails_open_when_the_database_is_unreachable(prod, probe_users, monkeypatch):
    uid = _fresh_uid(probe_users)
    monkeypatch.setenv("DATABASE_URL", "postgresql://127.0.0.1:1/none")
    quota.clear_caches()
    with user_scope.acting_as(uid):
        quota.check()  # no raise
        quota.record({"input": 5, "calls": 1})  # no raise


# ----------------------------------------------------- dev-mode regression
@requires_db
def test_dev_mode_never_records_or_refuses(dev, probe_users, monkeypatch):
    monkeypatch.setenv("AANYA_QUOTA_DAILY_UNITS", "1")
    uid = _fresh_uid(probe_users)
    assert not quota.enabled()
    with user_scope.acting_as(uid):
        quota.record({"input": 10**6, "output": 10**5, "calls": 9})
    with _conn() as c:
        n = c.execute("SELECT count(*) FROM usage_ledger WHERE user_id = %s", (str(uid),)).fetchone()[0]
    assert n == 0, "dev must not write the ledger"
    _ledger(uid, input_tokens=10**9)
    with user_scope.acting_as(uid):
        quota.check()  # never raises in dev
    assert limits.admit() is limits._NOOP
    assert runner._scheduler.global_cap in (None, int(os.environ.get("AANYA_MAX_WORKERS") or 0) or None)
    assert runner._worker_max_seconds() == 0


def test_deployment_mode_defaults(monkeypatch):
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    assert deployment.mode() == "dev" and deployment.env_int("X_UNSET", 5, 40) == 5
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    assert deployment.env_int("X_UNSET", 5, 40) == 40
    monkeypatch.setenv("X_SET", "7")
    assert deployment.env_int("X_SET", 5, 40) == 7


# --------------------------------------------------- core.run integration
class _R:
    def __init__(self, content, usage):
        self.content, self.usage = content, usage
        self.model, self.tool_calls = "fake", []


def _patch_core(monkeypatch, core, provider):
    monkeypatch.setattr(core, "load_provider", lambda *a, **k: provider)
    monkeypatch.setattr(core, "detect_provider_override", lambda q: None)
    monkeypatch.setattr(core, "_gather_preflight", lambda *a, **k: ([], "", "", "", "", "", "", "", "", "", ""))
    monkeypatch.setattr(core, "log_exchange", lambda *a, **k: None)
    monkeypatch.setattr(core, "merge_exchange_trace", lambda *a, **k: None)
    monkeypatch.setattr(core, "should_consolidate", lambda: False)
    monkeypatch.setattr(core, "_flush_lessons", lambda *a, **k: None)
    monkeypatch.setattr(core, "_status", lambda *a, **k: None)
    monkeypatch.setenv("AANYA_NO_LEARN", "1")


@requires_db
def test_core_run_returns_the_quota_message_without_calling_the_model(prod, probe_users, monkeypatch):
    from orchestrator import core

    uid = _fresh_uid(probe_users)
    quota.set_limit(uid, 10)
    _ledger(uid, input_tokens=100)

    class Boom:
        def complete(self, *a, **k):
            raise AssertionError("the model must not be called past the quota")

    _patch_core(monkeypatch, core, Boom())
    with user_scope.acting_as(uid):
        out = core.run("hello")
    assert "allowance" in out and "resets" in out


@requires_db
def test_core_run_records_usage_on_success_and_workers_are_not_refused(prod, probe_users, monkeypatch):
    from orchestrator import core

    uid = _fresh_uid(probe_users)

    class P:
        def complete(self, *a, **k):
            return _R("hi there", {"input": 1000, "output": 10, "cache_read": 0})

    _patch_core(monkeypatch, core, P())
    with user_scope.acting_as(uid):
        assert core.run("hello") == "hi there"
        assert quota.today()["input"] == 1000 and quota.today()["runs"] == 1
        quota.set_limit(uid, 1)  # now over the limit...
        quota.clear_caches()
        assert "allowance" in core.run("again")  # ...a user turn is refused
        # ...but a worker (task/schedule/watcher source) already admitted is not
        assert core.run("work", source="task:t1:x") == "hi there"


@requires_db
def test_dispatch_and_start_task_refuse_over_quota(prod, probe_users, monkeypatch):
    from orchestrator.tools import start_task

    uid = _fresh_uid(probe_users)
    quota.set_limit(uid, 10)
    _ledger(uid, input_tokens=500)
    started = []
    monkeypatch.setattr(runner, "_run_task", lambda *a, **k: started.append(1))
    with user_scope.acting_as(uid):
        msg = start_task._start_task("qltest-a", "do the thing")
        assert msg.startswith("refused:") and "Nothing was started" in msg
        task = runner.dispatch("qltest-b", "do the thing")
    assert task.status == TaskStatus.FAILED and "allowance" in (task.error or "")
    assert not started, "a refused dispatch must not start a worker thread"


# ------------------------------------------------------------ limits (unit)
def test_token_bucket_refills_on_a_fake_clock():
    clock = FakeClock()
    b = limits.TokenBucket(rate_per_min=60, burst=3, clock=clock)  # 1 token/sec
    assert [b.take()[0] for _ in range(3)] == [True, True, True]
    ok, wait = b.take()
    assert not ok and 0 < wait <= 1.0
    clock.t += 1.0
    assert b.take()[0] is True
    assert b.take()[0] is False
    clock.t += 100  # refill caps at burst
    assert [b.take()[0] for _ in range(4)] == [True, True, True, False]


def test_limiter_rate_inflight_and_stale_ticket_reclaim(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(quota, "check", lambda: None)
    lim = limits.AskLimiter(rate_per_min=60, burst=100, max_inflight=2, clock=clock)
    t1, t2 = lim.admit("u"), lim.admit("u")
    with pytest.raises(limits.RateLimited) as e:
        lim.admit("u")
    assert e.value.reason == "inflight" and e.value.retry_after_s >= 1
    t1.release()
    t1.release()  # idempotent: must not free a second slot
    t3 = lim.admit("u")
    with pytest.raises(limits.RateLimited):
        lim.admit("u")
    # another user is unaffected
    lim.admit("other").release()
    # a ticket nobody ever released is reclaimed after the max age
    clock.t += limits._TICKET_MAX_AGE_S + 1
    lim.admit("u").release()
    t2.release(); t3.release()
    assert lim.stats()["inflight"] == {}


def test_limiter_rate_limit_message_and_per_user_buckets(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(quota, "check", lambda: None)
    lim = limits.AskLimiter(rate_per_min=6, burst=2, max_inflight=0, clock=clock)  # 1 token / 10 s
    lim.admit("a"); lim.admit("a")
    with pytest.raises(limits.RateLimited) as e:
        lim.admit("a")
    assert e.value.reason == "rate" and 9 <= e.value.retry_after_s <= 11
    lim.admit("b")  # b has its own bucket
    clock.t += 10
    lim.admit("a")


def test_admit_is_exempt_for_owner_and_noop_in_dev(monkeypatch):
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    with user_scope.acting_as(user_scope.OWNER_USER_ID):
        assert limits.admit() is limits._NOOP
    monkeypatch.delenv("AANYA_DEPLOYMENT")
    with user_scope.acting_as(uuid.uuid4()):
        assert limits.admit() is limits._NOOP


# ------------------------------------------------------------- HTTP (DB)
@pytest.fixture
def client(monkeypatch, prod):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    monkeypatch.setattr(limits, "_limiter", limits.AskLimiter())
    monkeypatch.setattr(srv, "core_run", lambda *a, **k: "ok")
    monkeypatch.setattr(srv, "_augmented_query_and_screen_outcome",
                        lambda payload: (payload.text, type("O", (), {"signal": None, "candidates": None, "exclude_tools": set()})()))
    saved = dict(runner._registry._tasks)
    runner._registry._tasks.clear()
    yield TestClient(srv.app), srv
    runner._registry._tasks.clear()
    runner._registry._tasks.update(saved)


@requires_db
def test_ask_rate_limit_returns_429_with_retry_after_and_owner_is_exempt(client, monkeypatch, probe_users):
    http, srv = client
    monkeypatch.setenv("AANYA_RATE_ASK_PER_MIN", "6")
    monkeypatch.setenv("AANYA_RATE_ASK_BURST", "2")
    _uid, hdr = _make_user(probe_users)
    assert http.post("/ask", json={"text": "hi"}, headers=hdr).status_code == 200
    assert http.post("/ask", json={"text": "hi"}, headers=hdr).status_code == 200
    r = http.post("/ask", json={"text": "hi"}, headers=hdr)
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) >= 1
    body = r.json()
    assert body["error"] == "rate_limited" and body["reason"] == "rate" and isinstance(body["detail"], str)
    # the streaming endpoint shares the same bucket and gives the same 429
    assert http.post("/ask/stream", json={"text": "hi"}, headers=hdr).status_code == 429
    # the owner (master token) is never limited
    for _ in range(6):
        assert http.post("/ask", json={"text": "hi"}, headers=OWNER).status_code == 200


@requires_db
def test_ask_inflight_cap_over_http(client, monkeypatch, probe_users):
    http, srv = client
    monkeypatch.setenv("AANYA_MAX_INFLIGHT_PER_USER", "1")
    monkeypatch.setenv("AANYA_RATE_ASK_PER_MIN", "600")
    monkeypatch.setenv("AANYA_RATE_ASK_BURST", "50")
    gate, entered = threading.Event(), threading.Event()

    def slow(*a, **k):
        entered.set()
        gate.wait(10)
        return "slow-done"

    monkeypatch.setattr(srv, "core_run", slow)
    _uid, hdr = _make_user(probe_users)
    first = {}
    t = threading.Thread(target=lambda: first.update(r=http.post("/ask", json={"text": "a"}, headers=hdr)))
    t.start()
    assert entered.wait(5)
    r2 = http.post("/ask", json={"text": "b"}, headers=hdr)
    assert r2.status_code == 429 and r2.json()["reason"] == "inflight"
    gate.set()
    t.join(10)
    assert first["r"].status_code == 200
    # the slot came back when the first request finished
    monkeypatch.setattr(srv, "core_run", lambda *a, **k: "ok")
    assert http.post("/ask", json={"text": "c"}, headers=hdr).status_code == 200


@requires_db
def test_ask_over_quota_returns_429_quota_exceeded(client, probe_users):
    http, srv = client
    uid, hdr = _make_user(probe_users)
    quota.set_limit(uid, 10)
    _ledger(uid, input_tokens=1000)
    for path in ("/ask", "/ask/stream"):
        r = http.post(path, json={"text": "hi"}, headers=hdr)
        assert r.status_code == 429, path
        body = r.json()
        assert body["error"] == "quota_exceeded" and body["limit_units"] == 10 and body["used_units"] >= 1000
        assert int(r.headers["Retry-After"]) == body["retry_after_s"] >= 1
    assert http.post("/ask", json={"text": "hi"}, headers=OWNER).status_code == 200


@requires_db
def test_dev_mode_http_ask_is_unlimited(monkeypatch, probe_users):
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    monkeypatch.setenv("AANYA_RATE_ASK_PER_MIN", "1")
    monkeypatch.setenv("AANYA_RATE_ASK_BURST", "1")
    monkeypatch.setenv("AANYA_MAX_INFLIGHT_PER_USER", "1")
    import orchestrator.server as srv

    importlib.reload(srv)
    monkeypatch.setattr(srv, "core_run", lambda *a, **k: "ok")
    monkeypatch.setattr(srv, "_augmented_query_and_screen_outcome",
                        lambda payload: (payload.text, type("O", (), {"signal": None, "candidates": None, "exclude_tools": set()})()))
    http = TestClient(srv.app)
    _uid, hdr = _make_user(probe_users)
    for _ in range(5):
        assert http.post("/ask", json={"text": "hi"}, headers=hdr).status_code == 200


@requires_db
def test_usage_and_admin_usage_authz_and_content(client, probe_users):
    http, srv = client
    assert http.get("/usage").status_code == 401
    assert http.get("/admin/usage").status_code == 401
    uid, hdr = _make_user(probe_users)
    quota.set_limit(uid, 5000)
    _ledger(uid, input_tokens=1000, cached_tokens=500, output_tokens=20)
    r = http.get("/usage", headers=hdr)
    assert r.status_code == 200
    me = r.json()
    assert me["user_id"] == str(uid) and me["enforced"] is True
    assert me["limit_units"] == 5000
    assert me["today"]["units"] == pytest.approx(500 + 50 + 100)
    assert me["remaining_units"] == pytest.approx(5000 - 650)
    assert me["tasks"] == {"running": 0, "queued": 0} and "per_user_cap" in me["worker_slots"]
    assert me["last_7_days"] and me["last_7_days"][0]["day"] == quota._utc_today().isoformat()
    # a non-admin is forbidden from the admin view
    assert http.get("/admin/usage", headers=hdr).status_code == 403
    # the owner sees every user, including this one, and the scheduler stats
    r = http.get("/admin/usage", headers=OWNER)
    assert r.status_code == 200
    data = r.json()
    row = next(u for u in data["users"] if u["user_id"] == str(uid))
    assert row["today"]["input"] == 1000 and row["limit_units"] == 5000 and row["window"]["input"] == 1000
    assert "global_cap" in data["scheduler"] and "inflight" in data["rate_limiter"]
    # an admin (not just the owner) can read it too
    _aid, ahdr = _make_user(probe_users, admin=True)
    assert http.get("/admin/usage", headers=ahdr).status_code == 200


def test_admin_usage_adds_up_and_has_a_daily_series(client, probe_users):
    """The overall block is the per-user rows added together, the daily
    series covers every day of the window (zeros included, oldest first),
    and one person's history is readable by an admin only."""
    http, srv = client
    a, ahdr = _make_user(probe_users)
    b, _ = _make_user(probe_users)
    _ledger(a, input_tokens=1000, cached_tokens=400, output_tokens=10, model_calls=3, runs=2)
    _ledger(b, input_tokens=200, cached_tokens=0, output_tokens=5, model_calls=1, runs=1)
    r = http.get("/admin/usage?days=3", headers=OWNER)
    assert r.status_code == 200
    data = r.json()
    rows = {u["user_id"]: u for u in data["users"]}
    ra, rb = rows[str(a)], rows[str(b)]
    assert ra["days_active"] == 1 and ra["last_active"] == quota._utc_today().isoformat()
    assert ra["is_owner"] is False and "tasks" in ra
    overall = data["overall"]
    # totals are at least these two people (other probe rows may exist today)
    assert overall["today"]["input"] >= 1200 and overall["today"]["output"] >= 15
    assert overall["today"]["units"] >= ra["today"]["units"] + rb["today"]["units"] - 1e-6
    assert overall["active_users_today"] >= 2 and overall["active_users_window"] >= 2
    assert overall["today"] == {k: overall["window"][k] for k in overall["today"]} or overall["window"]["input"] >= overall["today"]["input"]
    daily = overall["daily"]
    assert len(daily) == 3 and daily[-1]["day"] == quota._utc_today().isoformat()
    assert [d["day"] for d in daily] == sorted(d["day"] for d in daily)
    assert daily[-1]["users"] >= 2 and daily[-1]["input"] == overall["today"]["input"]
    assert all(set(d) >= {"day", "input", "cached", "output", "calls", "runs", "units", "users"} for d in daily)
    # the per-user sum matches the overall total for today
    assert sum(u["today"]["input"] for u in data["users"]) == overall["today"]["input"]
    # one person's history: admin only
    assert http.get(f"/admin/usage/{a}", headers=ahdr).status_code == 403
    r = http.get(f"/admin/usage/{a}?days=14", headers=OWNER)
    assert r.status_code == 200
    one = r.json()
    assert one["user_id"] == str(a) and one["window_days"] == 14
    assert one["today"]["input"] == 1000 and one["history"][0]["input"] == 1000
    assert one["tasks"] == {"running": 0, "queued": 0}


# -------------------------------------------------------------- scheduler
def _spawn(sched, user, label, granted):
    def run():
        sched.acquire(user)
        granted.append(label)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def _wait_granted(granted, n, timeout=3.0):
    end = time.time() + timeout
    while len(granted) < n and time.time() < end:
        time.sleep(0.005)
    assert len(granted) >= n, granted


def _settle(sched, running=None, queued=None, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        s = sched.stats()
        if (running is None or s["running_total"] == running) and (queued is None or s["queued_total"] == queued):
            return s
        time.sleep(0.005)
    raise AssertionError(f"scheduler did not settle: {sched.stats()}")


def test_scheduler_is_fair_across_users_and_caps_hold():
    sched = runner._Scheduler(global_cap=4, per_user_cap=2)
    granted: list = []
    plan = [("A", "A1"), ("A", "A2"), ("A", "A3"), ("B", "B1"), ("B", "B2"), ("B", "B3"), ("C", "C1")]
    for i, (user, label) in enumerate(plan, 1):
        _spawn(sched, user, label, granted)
        end = time.time() + 3
        while sched.stats()["running_total"] + sched.stats()["queued_total"] < i and time.time() < end:
            time.sleep(0.005)
    # A1 A2 B1 B2 run (A3 waits on A's cap; B3/C1 wait on the global cap)
    s = _settle(sched, running=4, queued=3)
    assert sorted(granted) == ["A1", "A2", "B1", "B2"]
    assert s["running"] == {"A": 2, "B": 2} and s["queued"] == {"A": 1, "B": 1, "C": 1}

    sched.release("A")  # a slot frees: C runs 0, A runs 1 -> C jumps the older A3
    _settle(sched, running=4, queued=2)
    _wait_granted(granted, 5)
    assert granted[-1] == "C1"

    sched.release("B")  # A and B now tie at 1 running -> the older (A3) goes first
    _settle(sched, running=4, queued=1)
    _wait_granted(granted, 6)
    assert granted[-1] == "A3"
    sched.release("C")
    _settle(sched, running=4, queued=0)
    _wait_granted(granted, 7)
    assert granted[-1] == "B3"
    for s in ("A", "A", "B", "B"):
        sched.release(s)
    assert sched.stats()["running_total"] == 0
    # at no point did a user hold more than its cap: A held 2 (A1,A2) then 2 (A2,A3)


def test_scheduler_never_exceeds_per_user_cap_under_contention():
    sched = runner._Scheduler(global_cap=10, per_user_cap=3)
    peak = {"A": 0}
    lock = threading.Lock()
    live = {"A": 0}
    done = threading.Event()

    def work():
        sched.acquire("A")
        with lock:
            live["A"] += 1
            peak["A"] = max(peak["A"], live["A"])
        time.sleep(0.02)
        with lock:
            live["A"] -= 1
        sched.release("A")

    threads = [threading.Thread(target=work, daemon=True) for _ in range(12)]
    [t.start() for t in threads]
    [t.join(5) for t in threads]
    assert peak["A"] <= 3 and sched.stats()["running_total"] == 0


def test_scheduler_from_env_has_no_fixed_cap(monkeypatch):
    # No fixed global count in either mode (live capacity decides). Production
    # adds a per-user ceiling of 3 by default so one person can't take the box;
    # dev (the owner alone) has none. An explicit 0 turns the production one off.
    for mode, per_user in (("dev", None), ("production", None)):
        monkeypatch.setenv("AANYA_DEPLOYMENT", mode)
        monkeypatch.delenv("AANYA_MAX_WORKERS", raising=False)
        monkeypatch.delenv("AANYA_MAX_WORKERS_PER_USER", raising=False)
        s = runner._Scheduler.from_env()
        assert (s.global_cap, s.per_user_cap) == (None, per_user)
        assert s.stats()["mode"] == "capacity"
    monkeypatch.setenv("AANYA_MAX_WORKERS_PER_USER", "0")
    assert runner._Scheduler.from_env().per_user_cap is None
    monkeypatch.setenv("AANYA_MAX_WORKERS", "8")
    monkeypatch.setenv("AANYA_MAX_WORKERS_PER_USER", "2")
    s = runner._Scheduler.from_env()
    assert (s.global_cap, s.per_user_cap) == (8, 2)  # explicit ceilings still apply


def test_scheduler_admits_by_capacity_not_count():
    room = {"n": 7}  # the machine has room for 7 right now
    sched = runner._Scheduler(admit=lambda running: (running < room["n"], f"busy at {running}"))
    granted: list = []
    for i in range(10):
        _spawn(sched, "owner", i, granted)
    s = _settle(sched, running=7, queued=3)
    assert s["waiting_because"] == "busy at 7"
    _wait_granted(granted, 7)
    assert granted == list(range(7))  # FIFO within one user
    room["n"] = 9  # load drops while nothing has finished: the poll admits more
    _settle(sched, running=9, queued=1)
    _wait_granted(granted, 9)
    for _ in range(9):
        sched.release("owner")
    _settle(sched, running=1, queued=0)
    sched.release("owner")


def test_scheduler_first_worker_is_admitted_on_a_busy_machine(monkeypatch):
    from orchestrator import capacity

    capacity._reset_for_tests()

    monkeypatch.delenv("AANYA_CAPACITY", raising=False)
    monkeypatch.setattr(capacity, "sample", lambda: capacity.Sample(8, 80.0, 8192, 10))
    sched = runner._Scheduler(admit=lambda running: capacity.check("worker", running))
    granted: list = []
    _spawn(sched, "owner", "a", granted)
    _spawn(sched, "owner", "b", granted)
    _settle(sched, running=1, queued=1)
    assert granted == ["a"]
    sched.release("owner")
    _settle(sched, running=1, queued=0)
    sched.release("owner")


# ------------------------------------------------------ wall-clock cap
def _wait_status(task, want, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if task.status in want:
            return
        time.sleep(0.02)
    raise AssertionError(f"task stayed {task.status}")


@requires_db
def test_worker_wall_clock_cap_fails_a_long_worker(prod, probe_users, monkeypatch):
    import orchestrator.core as core

    def long_run(query, **kw):
        ev = kw["cancel_event"]
        ev.wait(10)
        return "(cancelled)"

    monkeypatch.setattr(core, "run", long_run)
    monkeypatch.setattr(runner, "_worker_max_seconds", lambda: 1)
    monkeypatch.setattr(runner, "_scheduler", runner._Scheduler(4, 2))
    t0 = time.time()
    task = runner.dispatch("qltest-cap", "loop forever")
    _wait_status(task, {TaskStatus.FAILED, TaskStatus.DONE, TaskStatus.CANCELLED})
    assert task.status == TaskStatus.FAILED
    assert "exceeded the maximum run time" in (task.error or "")
    assert time.time() - t0 < 8


@requires_db
def test_user_cancel_still_means_cancelled_not_a_timeout(prod, probe_users, monkeypatch):
    import orchestrator.core as core

    def long_run(query, **kw):
        kw["cancel_event"].wait(10)
        return "(cancelled)"

    monkeypatch.setattr(core, "run", long_run)
    monkeypatch.setattr(runner, "_worker_max_seconds", lambda: 60)
    monkeypatch.setattr(runner, "_scheduler", runner._Scheduler(4, 2))
    task = runner.dispatch("qltest-cancel", "loop forever")
    _wait_status(task, {TaskStatus.RUNNING})
    task.cancel_event.set()
    _wait_status(task, {TaskStatus.CANCELLED, TaskStatus.FAILED})
    assert task.status == TaskStatus.CANCELLED


def test_worker_max_seconds_defaults(monkeypatch):
    monkeypatch.delenv("AANYA_DEPLOYMENT", raising=False)
    monkeypatch.delenv("AANYA_WORKER_MAX_SECONDS", raising=False)
    assert runner._worker_max_seconds() == 0  # dev: unlimited, the watchdog only notifies
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    assert runner._worker_max_seconds() == 6 * 3600  # production: 6h cap by default
    monkeypatch.setenv("AANYA_WORKER_MAX_SECONDS", "90")
    assert runner._worker_max_seconds() == 90


@requires_db
def test_task_runs_through_the_scheduler_in_dev_unchanged(dev, probe_users, monkeypatch):
    import orchestrator.core as core

    monkeypatch.setattr(core, "run", lambda query, **kw: "all done")
    monkeypatch.setattr(runner, "_scheduler", runner._Scheduler.from_env())
    task = runner.dispatch("qltest-dev", "do it")
    _wait_status(task, {TaskStatus.DONE, TaskStatus.FAILED})
    assert task.status == TaskStatus.DONE and task.result == "all done"
    _settle(runner._scheduler, running=0)  # the slot is released in the worker's finally


# ------------------------------------------------- limits set from the admin page
def test_saved_default_and_per_user_settings_decide_the_limits(prod, probe_users, monkeypatch):
    monkeypatch.setenv("AANYA_QUOTA_DAILY_UNITS", "0")
    a, b, c = _fresh_uid(probe_users), _fresh_uid(probe_users), _fresh_uid(probe_users)
    # nothing saved: the built-in production default applies to everyone
    assert quota.effective(a)["mode"] == "default" and quota.effective(a)["monthly_units"] == 200_000_000

    quota.save_setting("default", True, {"daily_units": 1000, "monthly_units": 5000, "ask_per_min": 7, "max_tasks": 2})
    assert quota.default_settings()["source"] == "saved"
    # one limit, per month: daily figures and message or task counts are not part of a setting
    assert quota.effective(a) == {"mode": "default", "enabled": True, "monthly_units": 5000, "daily_units": 0}

    quota.save_setting(str(b), False)  # limits off for this person
    assert quota.effective(b)["mode"] == "off" and quota.effective(b)["monthly_units"] == 0

    quota.save_setting(str(c), True, {"monthly_units": 50})
    assert quota.effective(c)["mode"] == "custom" and quota.effective(c)["monthly_units"] == 50
    quota.save_setting(str(c), True, {})  # nothing set: follows the default
    eff = quota.effective(c)
    assert eff["mode"] == "custom" and eff["monthly_units"] == 5000

    quota.clear_setting(str(c))
    assert quota.effective(c)["mode"] == "default"
    quota.save_setting("default", False)  # the default switched off
    assert quota.effective(a)["monthly_units"] == 0 and quota.effective(a)["enabled"] is False
    quota.clear_setting("default")
    assert quota.default_settings()["source"] == "environment"


def test_monthly_allowance_refuses_and_summary_reports_remaining(prod, probe_users, monkeypatch):
    monkeypatch.setenv("AANYA_QUOTA_DAILY_UNITS", "0")
    uid = _fresh_uid(probe_users)
    quota.save_setting(str(uid), True, {"monthly_units": 1000})
    _ledger(uid, input_tokens=250)
    with user_scope.acting_as(uid):
        quota.check()  # 25% used
        s = quota.summary(uid)
    assert s["daily"] is None
    assert s["monthly"]["used_percent"] == 25.0 and s["monthly"]["remaining_percent"] == 75.0
    assert s["monthly"]["remaining_units"] == 750
    _ledger(uid, input_tokens=1200)
    with user_scope.acting_as(uid):
        with pytest.raises(quota.QuotaExceeded) as e:
            quota.check()
    assert "month" in e.value.message


def test_no_task_or_message_count_limit_by_default_in_production(monkeypatch):
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    for k in ("AANYA_MAX_WORKERS_PER_USER", "AANYA_RATE_ASK_PER_MIN", "AANYA_MAX_INFLIGHT_PER_USER"):
        monkeypatch.delenv(k, raising=False)
    from orchestrator.tasks.runner import _Scheduler

    assert _Scheduler.from_env().per_user_cap is None
    monkeypatch.setenv("AANYA_MAX_WORKERS_PER_USER", "4")   # an operator can still set one
    assert _Scheduler.from_env().per_user_cap == 4


def test_admin_limits_api(client, prod, probe_users):
    client = client[0]
    _admin_id, admin = _make_user(probe_users, admin=True)
    uid, user = _make_user(probe_users)
    assert client.get("/admin/limits", headers=user).status_code == 403
    assert client.put("/admin/limits/default", headers=user, json={"enabled": True}).status_code == 403

    r = client.put("/admin/limits/default", headers=admin, json={"enabled": True, "monthly_units": 9000})
    assert r.status_code == 200 and r.json()["default"]["monthly_units"] == 9000
    assert client.get("/admin/limits", headers=admin).json()["default"]["source"] == "saved"

    r = client.put(f"/admin/limits/users/{uid}", headers=admin, json={"enabled": False})
    assert r.json()["limits"]["mode"] == "off"
    row = next(u for u in client.get("/admin/usage", headers=admin).json()["users"] if u["user_id"] == str(uid))
    assert row["limits"]["mode"] == "off" and row["own_setting"]["enabled"] is False and "month" in row

    r = client.put(f"/admin/limits/users/{uid}", headers=admin, json={"enabled": True, "monthly_units": 40})
    assert r.json()["limits"] == {"mode": "custom", "enabled": True, "monthly_units": 40, "daily_units": 0}
    mine = client.get("/usage", headers=user).json()
    assert mine["daily"] is None and mine["monthly"]["limit_units"] == 40

    assert client.delete(f"/admin/limits/users/{uid}", headers=admin).json()["limits"]["mode"] == "default"
    assert client.put("/admin/limits/default", headers=admin, json={"enabled": True, "monthly_units": -1}).status_code == 400
    assert client.put("/admin/limits/users/not-a-user", headers=admin, json={"enabled": True}).status_code == 404
    assert client.delete("/admin/limits/default", headers=admin).status_code == 200


def test_cost_estimate_and_month_breakdown(client, probe_users, monkeypatch):
    """Dollar cost is priced from tokens (uncached, cached, output) and the
    admin page's month block lists each person's cost for every day so far."""
    monkeypatch.delenv("AANYA_COST_INPUT_PER_M", raising=False)
    monkeypatch.delenv("AANYA_COST_CACHED_PER_M", raising=False)
    monkeypatch.delenv("AANYA_COST_OUTPUT_PER_M", raising=False)
    # 1M uncached input, 1M cached input, 1M output at the default prices
    assert quota.cost_usd(2_000_000, 1_000_000, 1_000_000) == pytest.approx(0.14 + 0.0028 + 0.28)
    monkeypatch.setenv("AANYA_COST_OUTPUT_PER_M", "1.00")
    assert quota.cost_usd(0, 0, 1_000_000) == pytest.approx(1.0)
    monkeypatch.setenv("AANYA_COST_OUTPUT_PER_M", "nonsense")
    assert quota.cost_usd(0, 0, 1_000_000) == pytest.approx(0.28)
    monkeypatch.delenv("AANYA_COST_OUTPUT_PER_M", raising=False)

    http, srv = client
    a, ahdr = _make_user(probe_users)
    _ledger(a, input_tokens=1_000_000, cached_tokens=0, output_tokens=1_000_000, model_calls=3, runs=2)
    r = http.get("/admin/usage?days=3", headers=OWNER)
    assert r.status_code == 200
    data = r.json()
    row = {u["user_id"]: u for u in data["users"]}[str(a)]
    assert row["today"]["cost"] == pytest.approx(0.14 + 0.28)
    assert row["month"]["cost"] >= row["today"]["cost"] - 1e-9
    assert data["overall"]["today"]["cost"] >= row["today"]["cost"] - 1e-9

    month = data["month"]
    today = quota._utc_today()
    assert month["days"][0] == today.replace(day=1).isoformat() and month["days"][-1] == today.isoformat()
    assert month["elapsed_days"] == len(month["days"]) == today.day
    assert month["total_days"] >= 28
    mine = {u["user_id"]: u for u in month["users"]}[str(a)]
    assert len(mine["daily"]) == len(month["days"])
    assert mine["daily"][-1]["cost"] == pytest.approx(0.14 + 0.28)
    assert mine["total"]["cost"] == pytest.approx(sum(d["cost"] for d in mine["daily"]))
    assert month["daily"][-1]["cost"] >= mine["daily"][-1]["cost"] - 1e-9
    assert month["total"]["cost"] == pytest.approx(sum(d["cost"] for d in month["daily"]))
