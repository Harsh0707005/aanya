"""Zero-LLM prechecks on scheduled jobs (schedules/spec.py + runner.py +
schedule_task / update_schedule tools).

The decision logic is pure and tested without a DB or tool; the runner path
is tested with the store, the tool registry and the task dispatcher faked, so
nothing here spends a model call or touches a real integration. The store
round-trip tests run only when DATABASE_URL points at a database."""
import json
import os
import time

import pytest

from orchestrator.schedules import runner, spec, store


# ----------------------------------------------------------------- decisions

def test_changed_first_run_records_baseline_and_does_not_fire():
    fire, fp, reason = spec.evaluate_precheck({"fire_when": "changed"}, "hello  world\n", None)
    assert fire is False and fp and "baseline" in reason


def test_changed_fires_only_when_normalized_output_differs():
    pre = {"fire_when": "changed"}
    _, fp, _ = spec.evaluate_precheck(pre, "a  b\nc", None)
    same, fp2, _ = spec.evaluate_precheck(pre, " a b   c ", fp)   # whitespace-only difference
    assert same is False and fp2 == fp
    diff, fp3, reason = spec.evaluate_precheck(pre, "a b d", fp)
    assert diff is True and fp3 != fp and "changed" in reason


def test_fire_on_first_dispatches_on_the_baseline_run():
    fire, _, _ = spec.evaluate_precheck({"fire_when": "changed", "fire_on_first": True}, "x", None)
    assert fire is True


def test_changed_with_regex_ignores_ordering_and_other_fields():
    pre = {"fire_when": "changed", "fingerprint_regex": r'"id":\s*"([0-9a-f]+)"'}
    a = '{"emails":[{"id":"aa","snippet":"x","labelIds":["UNREAD"]},{"id":"bb"}]}'
    b = '{"emails":[{"id":"bb"},{"id":"aa","snippet":"y","labelIds":[]}]}'
    _, fp, _ = spec.evaluate_precheck(pre, a, None)
    fire, fp2, _ = spec.evaluate_precheck(pre, b, fp)
    assert fire is False and fp2 == fp


def test_new_items_fires_on_additions_only():
    pre = {"fire_when": "new_items", "fingerprint_regex": r'"id":\s*"([0-9a-f]+)"'}
    base = '[{"id":"a1"},{"id":"b2"},{"id":"c3"}]'
    fire, fp, reason = spec.evaluate_precheck(pre, base, None)
    assert fire is False and json.loads(fp) == ["a1", "b2", "c3"] and "baseline" in reason
    # one item ages out of the window — NOT a reason to wake a worker
    fire, fp2, reason = spec.evaluate_precheck(pre, '[{"id":"b2"},{"id":"c3"}]', fp)
    assert fire is False and "no new" in reason
    # a genuinely new id appears
    fire, fp3, reason = spec.evaluate_precheck(pre, '[{"id":"c3"},{"id":"d4"}]', fp2)
    assert fire is True and "d4" in reason and json.loads(fp3) == ["c3", "d4"]


def test_new_items_without_regex_uses_lines():
    pre = {"fire_when": "new_items"}
    _, fp, _ = spec.evaluate_precheck(pre, "alpha\nbeta\n", None)
    fire, _, reason = spec.evaluate_precheck(pre, "beta\ngamma", fp)
    assert fire is True and "gamma" in reason


def test_nonempty_and_matches_modes():
    assert spec.evaluate_precheck({"fire_when": "nonempty"}, "   \n", None)[0] is False
    assert spec.evaluate_precheck({"fire_when": "nonempty"}, "1 row", None)[0] is True
    m = {"fire_when": "matches", "expect": "completed completed"}
    assert spec.evaluate_precheck(m, "completed\tcompleted", None)[0] is True   # collapsed whitespace
    assert spec.evaluate_precheck(m, "pending", None)[0] is False
    r = {"fire_when": "matches", "expect": r"status:\s*(ready|done)"}
    assert spec.evaluate_precheck(r, "STATUS: ready", None)[0] is True


def test_error_output_never_fires_and_keeps_the_previous_fingerprint():
    for mode in spec.PRECHECK_MODES:
        pre = {"fire_when": mode, "expect": "error", "fire_on_first": True}
        fire, fp, reason = spec.evaluate_precheck(pre, "error: token expired", "prev-fp")
        assert fire is False and fp == "prev-fp" and "error" in reason
        fire, fp, _ = spec.evaluate_precheck(pre, "refused: nope", None)
        assert fire is False and fp is None


# ---------------------------------------------------------------- validation

def _names():
    return {"composio_multi_execute_tool", "run_shell"}


def _validate(tool, args):
    if tool == "run_shell" and "command" not in args:
        return "missing required parameter(s): command"
    if "bogus" in args:
        return "unknown parameter(s): bogus"
    return None


def test_build_precheck_returns_none_when_nothing_requested():
    assert spec.build_precheck("", None, "", "", "", False, _names(), _validate) is None


def test_build_precheck_validates_tool_args_mode_and_expect():
    with pytest.raises(ValueError, match="registered tool"):
        spec.build_precheck("nope_tool", {}, "changed", "", "", False, _names(), _validate)
    with pytest.raises(ValueError, match="not valid for run_shell"):
        spec.build_precheck("run_shell", {"bogus": 1}, "changed", "", "", False, _names(), _validate)
    with pytest.raises(ValueError, match="fire_when"):
        spec.build_precheck("run_shell", {"command": "ls"}, "whenever", "", "", False, _names(), _validate)
    with pytest.raises(ValueError, match="check_expect"):
        spec.build_precheck("run_shell", {"command": "ls"}, "matches", "", "", False, _names(), _validate)
    with pytest.raises(ValueError, match="regex"):
        spec.build_precheck("run_shell", {"command": "ls"}, "changed", "", "([", False, _names(), _validate)


def test_build_precheck_accepts_json_string_args_and_defaults_mode():
    pre = spec.build_precheck("run_shell", '{"command": "ls"}', "", "", "", "true", _names(), _validate)
    assert pre == {"tool": "run_shell", "args": {"command": "ls"}, "fire_when": "changed", "fire_on_first": True}


# -------------------------------------------------------------------- runner

class _Spy:
    def __init__(self):
        self.dispatched = []
        self.checks = []

    def dispatch(self, job, request):
        self.dispatched.append((job["id"], request))

    def record_check(self, sid, fingerprint, failed=False, fired=False):
        self.checks.append((sid, fingerprint, failed, fired))
        return True


@pytest.fixture
def spy(monkeypatch):
    s = _Spy()
    monkeypatch.setattr(runner, "_dispatch", s.dispatch)
    monkeypatch.setattr(runner.store, "record_check", s.record_check)
    return s


def _job(**over):
    base = {"id": 7, "title": "mon", "request": "Check the thing.", "kind": "interval",
            "spec": {"seconds": 600}, "precheck": None, "last_check_fingerprint": None,
            "check_failures": 0}
    base.update(over)
    return base


def test_job_without_precheck_dispatches_exactly_as_before(spy):
    assert runner._run_job(_job()) is True
    assert spy.dispatched == [(7, "Check the thing.")]
    assert spy.checks == []


def test_precheck_that_finds_nothing_records_and_does_not_dispatch(spy, monkeypatch):
    monkeypatch.setattr(runner, "run_precheck_tool", lambda tool, args, timeout=0, user_id=None: '[{"id":"a1"}]')
    pre = {"tool": "t", "args": {}, "fire_when": "new_items", "fingerprint_regex": r'"id":"(\w+)"'}
    # first run: baseline
    assert runner._run_job(_job(precheck=pre)) is False
    assert spy.dispatched == []
    sid, fp, failed, fired = spy.checks[-1]
    assert (sid, failed, fired) == (7, False, False) and json.loads(fp) == ["a1"]
    # unchanged run
    assert runner._run_job(_job(precheck=pre, last_check_fingerprint=fp)) is False
    assert spy.dispatched == []


def test_precheck_that_fires_dispatches_with_output_in_the_brief(spy, monkeypatch):
    monkeypatch.setattr(runner, "run_precheck_tool",
                        lambda tool, args, timeout=0, user_id=None: '[{"id":"a1"},{"id":"z9","subject":"hi"}]')
    pre = {"tool": "t", "args": {}, "fire_when": "new_items", "fingerprint_regex": r'"id":"(\w+)"'}
    assert runner._run_job(_job(precheck=pre, last_check_fingerprint=json.dumps(["a1"]))) is True
    (sid, req), = spy.dispatched
    assert req.startswith("Check the thing.")
    assert "Precheck result" in req and '"z9"' in req and "1 new item(s): z9" in req
    assert spy.checks[-1][3] is True  # fired recorded


def test_precheck_errors_are_counted_and_surfaced_after_three(spy, monkeypatch):
    monkeypatch.setattr(runner, "run_precheck_tool", lambda tool, args, timeout=0, user_id=None: "error: token expired")
    pre = {"tool": "t", "args": {}, "fire_when": "changed"}
    assert runner._run_job(_job(precheck=pre, last_check_fingerprint="keep", check_failures=0)) is False
    assert runner._run_job(_job(precheck=pre, last_check_fingerprint="keep", check_failures=1)) is False
    assert spy.dispatched == []
    # fingerprint untouched (None => COALESCE keeps it), failure counted
    assert all(c[1] is None and c[2] is True for c in spy.checks)
    assert runner._run_job(_job(precheck=pre, last_check_fingerprint="keep", check_failures=2)) is True
    (sid, req), = spy.dispatched
    assert "failed 3 times in a row" in req and "token expired" in req
    assert spy.checks[-1] == (7, None, False, True)


def test_run_precheck_tool_times_out_as_an_error(monkeypatch):
    import orchestrator.tools.registry as reg
    import orchestrator.tools as toolpkg
    monkeypatch.setattr(toolpkg, "load_tools", lambda: None)
    monkeypatch.setattr(reg, "execute", lambda name, args: time.sleep(2) or "late")
    out = runner.run_precheck_tool("slow", {}, timeout=0.2)
    assert out.startswith("error:") and "did not finish" in out


def test_run_precheck_tool_runs_the_registry_directly(monkeypatch):
    import orchestrator.tools.registry as reg
    import orchestrator.tools as toolpkg
    seen = {}
    monkeypatch.setattr(toolpkg, "load_tools", lambda: None)
    monkeypatch.setattr(reg, "execute", lambda name, args: seen.update(name=name, args=args) or "out")
    assert runner.run_precheck_tool("x", {"a": 1}) == "out"
    assert seen == {"name": "x", "args": {"a": 1}}


def test_tick_counts_only_dispatched_workers(spy, monkeypatch):
    jobs = [_job(id=1), _job(id=2, precheck={"tool": "t", "args": {}, "fire_when": "nonempty"})]
    monkeypatch.setattr(runner.store, "claim_due", lambda: jobs.pop(0) if jobs else None)
    monkeypatch.setattr(runner, "run_precheck_tool", lambda tool, args, timeout=0, user_id=None: "")
    assert runner.tick() == 1
    assert [d[0] for d in spy.dispatched] == [1]


# --------------------------------------------------------------------- tools

def test_schedule_task_rejects_bad_precheck_and_stores_good_one(monkeypatch):
    from orchestrator.tools import schedule_task as st
    from orchestrator.tools import load_tools
    load_tools()
    created = {}
    monkeypatch.setattr(st.store, "create", lambda t, r, k, s, n, **kw: created.update(spec=s) or 42)
    bad = st._schedule_task("m", "Check mail.", "interval", every_seconds=600,
                            check_tool="composio_multi_execute_tool", check_args={"bogus": 1}, fire_when="changed")
    assert bad.startswith("error:") and "unknown parameter" in bad
    bad2 = st._schedule_task("m", "Check mail.", "interval", every_seconds=600,
                             check_tool="run_shell", check_args={"command": "ls"}, fire_when="matches")
    assert "check_expect" in bad2
    bad3 = st._schedule_task("m", "Check mail.", "interval", every_seconds=600,
                             check_tool="not_a_tool", check_args={}, fire_when="changed")
    assert "registered tool" in bad3
    ok = st._schedule_task("m", "Check mail.", "interval", every_seconds=600,
                           check_tool="run_shell", check_args='{"command": "ls ~/inbox"}',
                           fire_when="new_items")
    assert ok.startswith("Scheduled 'm' (#42)") and "precheck" in ok and "baseline" in ok
    assert created["spec"]["precheck"] == {"tool": "run_shell", "args": {"command": "ls ~/inbox"},
                                           "fire_when": "new_items"}
    plain = st._schedule_task("m", "Check mail.", "interval", every_seconds=600)
    assert plain.startswith("Scheduled") and "precheck" not in created["spec"]


def test_update_schedule_sets_and_removes_precheck(monkeypatch):
    from orchestrator.tools import update_schedule as us
    from orchestrator.tools import load_tools
    load_tools()
    state = {"precheck": None}
    monkeypatch.setattr(us.store, "get_schedule",
                        lambda sid: {"id": sid, "title": "mon"} if sid == 5 else None)
    monkeypatch.setattr(us.store, "update_precheck", lambda sid, pre: state.update(precheck=pre) or True)
    assert "no scheduled task" in us._update_schedule(99, check_tool="run_shell", check_args={"command": "x"})
    assert "nothing to change" in us._update_schedule(5)
    out = us._update_schedule(5, check_tool="run_shell", check_args={"command": "ls"},
                              fire_when="matches", check_expect="new")
    assert out.startswith("Updated #5") and state["precheck"]["fire_when"] == "matches"
    out = us._update_schedule(5, remove_precheck=True)
    assert out.startswith("Removed") and state["precheck"] is None


def test_list_schedules_shows_precheck_state(monkeypatch):
    from orchestrator.tools import list_schedules as ls
    rows = [{
        "id": 3, "title": "mon", "cadence": "every 10 minute(s)", "next_run_at": None,
        "enabled": True, "kind": "interval", "request": "Check mail.",
        "precheck": {"tool": "run_shell", "args": {"command": "ls"}, "fire_when": "changed"},
        "last_check_at": None, "last_fired_at": None, "check_failures": 2,
    }, {
        "id": 4, "title": "bare", "cadence": "daily at 09:00", "next_run_at": None,
        "enabled": True, "kind": "daily", "request": "Do it.", "precheck": None,
    }]
    monkeypatch.setattr(ls.store, "all_schedules", lambda: rows)
    text = ls._list_schedules()
    assert "precheck: run_shell(command=ls) fires when changed" in text
    assert "2 failing check(s)" in text
    assert "no precheck" in text.split("#4")[1]


# --------------------------------------------------------------------- store

needs_db = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs DATABASE_URL")


@needs_db
def test_store_round_trip_claim_record_update():
    from datetime import timedelta
    sid = store.create("precheck-test", "Check.", "interval", {"seconds": 600,
                       "precheck": {"tool": "run_shell", "args": {"command": "ls"}, "fire_when": "changed"}},
                       spec.local_now() - timedelta(seconds=1))
    assert sid
    try:
        job = store.claim_due()
        while job and job["id"] != sid:   # another due row in the scratch DB
            job = store.claim_due()
        assert job and job["precheck"]["tool"] == "run_shell"
        assert job["last_check_fingerprint"] is None and job["check_failures"] == 0
        assert store.record_check(sid, None, failed=True)
        assert store.record_check(sid, None, failed=True)
        row = store.get_schedule(sid)
        assert row["check_failures"] == 2 and row["last_check_fingerprint"] is None
        assert store.record_check(sid, "fp-1", failed=False, fired=True)
        row = store.get_schedule(sid)
        assert (row["check_failures"], row["last_check_fingerprint"]) == (0, "fp-1")
        assert row["last_fired_at"] is not None and row["last_check_at"] is not None
        assert store.update_precheck(sid, {"tool": "run_shell", "args": {"command": "x"}, "fire_when": "nonempty"})
        row = store.get_schedule(sid)
        assert row["precheck"]["fire_when"] == "nonempty" and row["last_check_fingerprint"] is None
        assert store.update_precheck(sid, None)
        assert store.get_schedule(sid)["precheck"] is None
        assert store.update_precheck(10**8, None) is False
    finally:
        store.cancel(sid)


# --- a fired job runs AS its owner, never as the scheduler's own identity ---

def test_fired_job_dispatches_as_its_owner(monkeypatch):
    import uuid

    from orchestrator import user_scope
    from orchestrator.tasks import runner as task_runner

    seen = []
    monkeypatch.setattr(task_runner, "dispatch",
                        lambda **kw: seen.append(user_scope.effective_user_id()))
    other = uuid.uuid4()
    runner._dispatch({"id": 1, "title": "t", "request": "r", "user_id": other}, "r")
    runner._dispatch({"id": 2, "title": "t", "request": "r", "user_id": None}, "r")
    assert seen == [other, user_scope.OWNER_USER_ID]


def test_precheck_runs_under_the_owners_identity(monkeypatch):
    import uuid

    from orchestrator import user_scope
    from orchestrator.tools import registry

    other = uuid.uuid4()
    seen = []
    monkeypatch.setattr(registry, "execute",
                        lambda name, args, cancel_event=None: seen.append(user_scope.effective_user_id()) or "ok")
    out = runner.run_precheck_tool("anything", {}, user_id=other)
    assert out == "ok" and seen == [other]


def test_schedules_are_stamped_and_scoped_per_user():
    import uuid

    from orchestrator import user_scope
    from orchestrator.schedules import store as sched_store

    a, b = uuid.uuid4(), uuid.uuid4()
    with user_scope.acting_as(a):
        sid = sched_store.create("scope-test", "do a thing", "once", {}, None)
    assert sid
    try:
        with user_scope.acting_as(b):
            assert sched_store.get_schedule(sid) is None          # b cannot see a's schedule
            assert sched_store.cancel(sid) is False                # ...cancel it
            assert sched_store.set_enabled(sid, False) is False    # ...or disable it
            assert sched_store.update_precheck(sid, None) is False
        with user_scope.acting_as(a):
            assert sched_store.get_schedule(sid)["title"] == "scope-test"
    finally:
        with user_scope.acting_as(a):
            sched_store.cancel(sid)
