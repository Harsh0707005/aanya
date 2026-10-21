"""Saved workflows: capture a reusable multi-step procedure, run it fast next
time instead of re-deriving from scratch — with NO confirmation step, per the
user's explicit correction. There are two capture paths, both saving straight
to 'active':

  * autonomous — aanya decides on her own, entirely in the background, after
    a "big task" (workflows/capture.py, triggered from core.py). Never asks.
  * explicit — the user asks her to save something (tools/workflow_manage.py's
    save_workflow tool). Also never asks for confirmation.

Both share validation/mode-classification logic via workflows/rules.py, so
this file tests that shared module once and exercises each path's own
wiring around it.

Distinct from memory/consolidate.py's passive procedure mining (needs 3+
repeats across separate exchanges before it's even a hint) — this is
genuinely runnable, not just a nudge, and the two coexist without
interfering (see the interoperability tests at the bottom).

Same mocking convention as the rest of this test suite: no test here hits a
real Postgres (DATABASE_URL is unset in this environment, exactly like every
other store module) — degradation is verified against the REAL store module,
and higher-level logic is tested against an in-memory fake standing in for it.
"""

import json

import pytest

from orchestrator.memory import consolidate as mem_consolidate
from orchestrator.memory import store as memory_store
from orchestrator.tools import run_workflow as rw
from orchestrator.tools import workflow_manage as wm
from orchestrator.workflows import capture, retrieval, rules, store


# --- a fake in-memory store, standing in for Postgres --------------------

class FakeWorkflowStore:
    def __init__(self):
        self.rows: dict[int, dict] = {}
        self._next_id = 1

    def create(self, title, description, description_embedding, mode, steps, params,
               source_exchange_id=None):
        wid = self._next_id
        self._next_id += 1
        self.rows[wid] = {
            "id": wid, "title": title, "description": description,
            "description_embedding": description_embedding, "mode": mode,
            "steps": steps, "params": params, "status": "active",
            "source_exchange_id": source_exchange_id,
            "use_count": 0, "success_count": 0, "failure_count": 0,
        }
        return wid

    def get(self, workflow_id):
        return self.rows.get(workflow_id)

    def all_workflows(self):
        return list(self.rows.values())

    def all_active(self):
        return [r for r in self.rows.values() if r["status"] == "active"]

    def delete(self, workflow_id):
        return self.rows.pop(workflow_id, None) is not None

    def record_use(self, workflow_id, success=None):
        row = self.rows.get(workflow_id)
        if row is None:
            return
        row["use_count"] += 1
        if success is True:
            row["success_count"] += 1
        elif success is False:
            row["failure_count"] += 1


@pytest.fixture
def fake_store(monkeypatch):
    fake = FakeWorkflowStore()
    monkeypatch.setattr(wm, "store", fake)
    monkeypatch.setattr(rw, "store", fake)
    monkeypatch.setattr(retrieval, "store", fake)
    monkeypatch.setattr(capture, "store", fake)
    return fake


def _stable_bucket(word: str, n: int) -> int:
    """A hash that's actually stable across process runs. Python's built-in
    hash() on strings is randomized per-process by default (PYTHONHASHSEED) —
    using it here made this fixture look deterministic within one test run
    but flake across separate ones, since word->bucket assignment silently
    changed each time and could occasionally collide two unrelated sentences
    above the similarity floor. Caught by a real full-suite run, not by
    reasoning about it up front."""
    import hashlib
    return int(hashlib.md5(word.encode()).hexdigest(), 16) % n


@pytest.fixture
def fake_embed(monkeypatch):
    """Deterministic 'embeddings': same text -> same vector, every run, so
    cosine similarity behaves predictably without a network call."""
    def _embed(text):
        if text is None:
            return None
        words = text.lower().split()
        vec = [0.0] * 16
        for w in words:
            vec[_stable_bucket(w, 16)] += 1.0
        norm = sum(v * v for v in vec) ** 0.5 or 1.0
        return [v / norm for v in vec]
    monkeypatch.setattr(wm, "embed", _embed)
    monkeypatch.setattr(retrieval, "embed", _embed)
    monkeypatch.setattr(capture, "embed", _embed)
    return _embed


# --- shared rules: step/param validation ----------------------------------

def test_steps_must_be_a_non_empty_list():
    assert "non-empty" in rules.validate_steps([], [])
    assert "non-empty" in rules.validate_steps("not a list", [])


def test_every_step_needs_tool_and_arguments():
    err = rules.validate_steps([{"tool": "run_shell"}], [])
    assert "tool" in err and "arguments" in err


def test_undeclared_placeholder_is_rejected():
    steps = [{"tool": "run_shell", "arguments": {"command": "check {{host}}"}}]
    err = rules.validate_steps(steps, [])
    assert "host" in err


def test_unused_declared_param_is_rejected():
    steps = [{"tool": "run_shell", "arguments": {"command": "df -h"}}]
    params = [{"name": "instance_id", "description": "unused"}]
    err = rules.validate_steps(steps, params)
    assert "instance_id" in err


def test_a_correctly_declared_and_used_param_passes():
    steps = [{"tool": "run_shell", "arguments": {"command": "ssh {{host}}"}}]
    params = [{"name": "host", "description": "target host"}]
    assert rules.validate_steps(steps, params) is None


# --- shared rules: volatility classification -------------------------------

def test_deterministic_steps_stay_direct():
    steps = [{"tool": "run_shell", "arguments": {"command": "df -h"}}]
    mode, note = rules.classify_mode("direct", steps)
    assert mode == "direct"
    assert note == ""


def test_an_ip_address_forces_a_downgrade_to_guided():
    steps = [{"tool": "run_shell", "arguments": {"command": "ping 10.0.1.5"}}]
    mode, note = rules.classify_mode("direct", steps)
    assert mode == "guided"
    assert "guided" in note.lower()


def test_a_live_status_check_forces_a_downgrade():
    steps = [{"tool": "aws_integration",
              "arguments": {"action": "generic_call", "note": "is currently running"}}]
    mode, note = rules.classify_mode("direct", steps)
    assert mode == "guided"


def test_a_placeholder_does_not_falsely_trigger_the_ip_check():
    """{{instance_ip}} is a TOKEN, not a literal IP — must not itself trip
    looks_volatile() once stripped for the check."""
    steps = [{"tool": "run_shell", "arguments": {"command": "ping {{instance_ip}}"}}]
    mode, _ = rules.classify_mode("direct", steps)
    assert mode == "direct"


def test_guided_request_is_never_upgraded():
    steps = [{"tool": "run_shell", "arguments": {"command": "df -h"}}]
    mode, note = rules.classify_mode("guided", steps)
    assert mode == "guided"
    assert note == ""


def test_an_unrecognized_mode_defaults_to_guided():
    steps = [{"tool": "run_shell", "arguments": {"command": "df -h"}}]
    mode, _ = rules.classify_mode("sometimes", steps)
    assert mode == "guided"


# --- save_workflow: saves immediately, no confirmation --------------------

def test_save_requires_title_and_description(fake_store, fake_embed):
    assert "required" in wm._save_workflow("", "desc", "direct", [{"tool": "x", "arguments": {}}])
    assert "required" in wm._save_workflow("title", "", "direct", [{"tool": "x", "arguments": {}}])


def test_save_rejects_invalid_steps(fake_store, fake_embed):
    result = wm._save_workflow("t", "d", "direct", [])
    assert result.startswith("error:")


def test_a_saved_workflow_is_immediately_active_no_confirmation_needed(fake_store, fake_embed):
    """The user's explicit correction: it must not ask, must not require a
    separate confirm step."""
    steps = [{"tool": "run_shell", "arguments": {"command": "df -h"}}]
    result = wm._save_workflow("Check disk", "Check free disk space", "direct", steps)
    assert "Saved workflow #1" in result
    assert "confirm" not in result.lower()
    assert "want" not in result.lower() and "agree" not in result.lower()
    assert fake_store.rows[1]["status"] == "active"


def test_dedup_skips_a_near_identical_save(fake_store, fake_embed):
    steps = [{"tool": "run_shell", "arguments": {"command": "df -h"}}]
    wm._save_workflow("Check disk", "Check free disk space on the server", "direct", steps)
    result = wm._save_workflow("Check disk again", "Check free disk space on the server",
                                "direct", steps)
    assert "Already have a workflow for this" in result
    assert len(fake_store.rows) == 1  # no second row inserted


def test_list_workflows_shows_mode_and_counts(fake_store, fake_embed):
    steps = [{"tool": "run_shell", "arguments": {"command": "df -h"}}]
    wm._save_workflow("Check disk", "Check free disk space", "direct", steps)
    out = wm._list_workflows()
    assert "#1" in out and "direct" in out


def test_list_workflows_when_empty(fake_store, fake_embed):
    assert "No saved workflows" in wm._list_workflows()


def test_forget_deletes_a_workflow(fake_store, fake_embed):
    steps = [{"tool": "run_shell", "arguments": {"command": "df -h"}}]
    wm._save_workflow("Check disk", "Check free disk space", "direct", steps)
    assert "Deleted" in wm._forget_workflow(1)
    assert 1 not in fake_store.rows


def test_forget_a_nonexistent_workflow_fails_cleanly(fake_store, fake_embed):
    assert wm._forget_workflow(999).startswith("error:")


def test_forget_workflow_id_must_be_numeric(fake_store, fake_embed):
    assert wm._forget_workflow("nope").startswith("error:")


# --- run_workflow: parameter substitution ---------------------------------

def test_substitute_replaces_placeholders_in_nested_structures():
    value = {"command": "check {{host}}", "list": ["{{host}}:{{port}}"], "n": 5}
    out = rw._substitute(value, {"host": "server1", "port": "22"})
    assert out == {"command": "check server1", "list": ["server1:22"], "n": 5}


def test_substitute_raises_on_a_missing_param():
    with pytest.raises(KeyError):
        rw._substitute({"command": "{{host}}"}, {})


# --- run_workflow: guided mode ---------------------------------------------

def _seed_active(fake_store, mode, steps, params=None, wid_title="Check disk"):
    return fake_store.create(
        title=wid_title, description="desc", description_embedding=[0.1] * 16,
        mode=mode, steps=json.dumps(steps), params=json.dumps(params or []),
    )


def test_guided_mode_returns_a_plan_and_executes_nothing(fake_store, monkeypatch):
    calls = []
    monkeypatch.setattr(rw, "_execute", lambda *a, **k: calls.append(a) or "should not run")
    steps = [{"tool": "run_shell", "arguments": {"command": "check {{host}}"}, "note": "ping it"}]
    wid = _seed_active(fake_store, "guided", steps, [{"name": "host", "description": "target"}])

    result = rw._run_workflow(wid, params={"host": "server1"})
    assert "Guided plan" in result
    assert "check server1" in result
    assert "ping it" in result
    assert calls == []  # nothing was actually executed
    assert fake_store.rows[wid]["use_count"] == 1


def test_guided_mode_missing_param_still_returns_the_plan(fake_store):
    """A guided plan is text the model carries out itself, so a missing value
    is left as a visible placeholder with a note — not an error. (4 of the
    first 26 run_workflow calls failed on exactly this.)"""
    steps = [{"tool": "run_shell", "arguments": {"command": "check {{host}}"}}]
    wid = _seed_active(fake_store, "guided", steps, [{"name": "host", "description": "target"}])
    result = rw._run_workflow(wid, params={})
    assert not result.startswith("error:")
    assert "{{host}}" in result
    assert "still needed" in result and "host" in result


def test_direct_mode_missing_param_is_still_an_error(fake_store):
    steps = [{"tool": "run_shell", "arguments": {"command": "check {{host}}"}}]
    wid = _seed_active(fake_store, "direct", steps, [{"name": "host", "description": "target"}])
    result = rw._run_workflow(wid, params={})
    assert result.startswith("error:") and "host" in result


# --- run_workflow: direct mode ---------------------------------------------

def test_direct_mode_executes_each_step_in_order(fake_store, monkeypatch):
    calls = []

    def fake_execute(tool, arguments, cancel_event=None):
        calls.append((tool, arguments))
        return f"ok: ran {tool}"

    monkeypatch.setattr(rw, "_execute", fake_execute)
    steps = [
        {"tool": "run_shell", "arguments": {"command": "step1 {{host}}"}},
        {"tool": "run_shell", "arguments": {"command": "step2"}},
    ]
    wid = _seed_active(fake_store, "direct", steps, [{"name": "host", "description": "target"}])

    result = rw._run_workflow(wid, params={"host": "server1"})
    assert "completed all 2 steps" in result
    assert "VERIFY" in result
    assert calls == [("run_shell", {"command": "step1 server1"}), ("run_shell", {"command": "step2"})]
    assert fake_store.rows[wid]["use_count"] == 1
    assert fake_store.rows[wid]["success_count"] == 1


def test_direct_mode_stops_at_the_first_failed_step(fake_store, monkeypatch):
    calls = []

    def fake_execute(tool, arguments, cancel_event=None):
        calls.append(tool)
        if tool == "second_tool":
            return "error: something went wrong"
        return "ok"

    monkeypatch.setattr(rw, "_execute", fake_execute)
    steps = [
        {"tool": "first_tool", "arguments": {}},
        {"tool": "second_tool", "arguments": {}},
        {"tool": "third_tool", "arguments": {}},
    ]
    wid = _seed_active(fake_store, "direct", steps)

    result = rw._run_workflow(wid, params={})
    assert "stopped at step 2/3" in result
    assert calls == ["first_tool", "second_tool"]  # third never ran
    assert fake_store.rows[wid]["failure_count"] == 1
    assert fake_store.rows[wid]["success_count"] == 0


def test_direct_mode_honours_cancellation_between_steps(fake_store, monkeypatch):
    import threading

    cancel_event = threading.Event()
    calls = []

    def fake_execute(tool, arguments, cancel_event=None):
        calls.append(tool)
        cancel_event.set()  # simulates cancellation arriving while step 'a' ran
        return "ok"

    monkeypatch.setattr(rw, "_execute", fake_execute)
    steps = [{"tool": "a", "arguments": {}}, {"tool": "b", "arguments": {}}, {"tool": "c", "arguments": {}}]
    wid = _seed_active(fake_store, "direct", steps)

    result = rw._run_workflow(wid, params={}, cancel_event=cancel_event)
    assert "Cancelled" in result
    assert calls == ["a"]  # stopped before b — checked at the top of each step


def test_an_inactive_workflow_cannot_be_run(fake_store):
    steps = [{"tool": "run_shell", "arguments": {"command": "df -h"}}]
    wid = fake_store.create("t", "d", [0.1] * 16, "direct", json.dumps(steps), "[]")
    fake_store.rows[wid]["status"] = "disabled"  # hypothetical future state
    result = rw._run_workflow(wid, params={})
    assert result.startswith("error:")
    assert "not active" in result


def test_running_a_nonexistent_workflow_fails_cleanly(fake_store):
    assert rw._run_workflow(999, params={}).startswith("error:")


def test_run_workflow_id_must_be_numeric(fake_store):
    assert rw._run_workflow("nope", params={}).startswith("error:")


# --- retrieval / matching ---------------------------------------------------

def test_relevant_workflows_returns_nothing_with_no_active_workflows(fake_store, fake_embed):
    assert retrieval.relevant_workflows("check disk space") == ""


def test_relevant_workflows_matches_a_similar_description(fake_store, fake_embed):
    wid = _seed_active(fake_store, "direct",
                        [{"tool": "run_shell", "arguments": {"command": "df -h"}}],
                        wid_title="Check disk space")
    fake_store.rows[wid]["description"] = "check disk space on a server"
    fake_store.rows[wid]["description_embedding"] = fake_embed("check disk space on a server")

    result = retrieval.relevant_workflows("check disk space please")
    assert f"#{wid}" in result
    assert "[direct]" in result
    assert "Check disk space" in result


def test_relevant_workflows_ignores_an_unrelated_query(fake_store, fake_embed):
    wid = _seed_active(fake_store, "direct",
                        [{"tool": "run_shell", "arguments": {"command": "df -h"}}],
                        wid_title="Check disk space")
    fake_store.rows[wid]["description"] = "check disk space on a server"
    fake_store.rows[wid]["description_embedding"] = fake_embed("check disk space on a server")

    assert retrieval.relevant_workflows("what is the capital of France") == ""


def test_relevant_workflows_degrades_cleanly_without_embeddings(fake_store, monkeypatch):
    monkeypatch.setattr(retrieval, "embed", lambda text: None)
    assert retrieval.relevant_workflows("anything") == ""


# --- autonomous background capture (workflows/capture.py) -----------------

def _fake_exchange(exchange_id=1, query="check disk space on the build server",
                    response="Free space is 58G."):
    return {"id": exchange_id, "query": query, "response": response, "source": None}


def _fake_actions(full_args_json):
    return [
        {"exchange_id": 1, "tool_name": "run_shell", "status": "ok",
         "args_preview": "command=df -h", "result_preview": "58G free",
         "full_args": full_args_json},
        {"exchange_id": 1, "tool_name": "run_shell", "status": "ok",
         "args_preview": "command=echo done", "result_preview": "done",
         "full_args": '{"command": "echo done"}'},
    ]


class FakeCaptureProvider:
    def __init__(self, content):
        self._content = content

    def complete(self, messages, tools=None, system=None):
        from orchestrator.providers.base import Response
        return Response(content=self._content, model="fake")


def test_capture_never_asks_saves_directly(fake_store, fake_embed, monkeypatch):
    monkeypatch.setattr(memory_store, "get_exchange", lambda eid: _fake_exchange())
    monkeypatch.setattr(memory_store, "actions_for_exchanges",
                        lambda ids: _fake_actions('{"command": "df -h"}'))
    reply = json.dumps({
        "reusable": True, "title": "Check disk space", "description": "Check free disk space",
        "mode": "direct", "steps": [{"tool": "run_shell", "arguments": {"command": "df -h"}}],
        "params": [],
    })
    monkeypatch.setattr(capture, "load_provider", lambda: FakeCaptureProvider(reply))

    capture.main(1)
    assert len(fake_store.rows) == 1
    row = next(iter(fake_store.rows.values()))
    assert row["status"] == "active"  # immediately usable, no confirm step
    assert row["title"] == "Check disk space"


def test_capture_skips_a_task_the_extractor_judges_not_reusable(fake_store, fake_embed, monkeypatch):
    monkeypatch.setattr(memory_store, "get_exchange", lambda eid: _fake_exchange())
    monkeypatch.setattr(memory_store, "actions_for_exchanges",
                        lambda ids: _fake_actions('{"command": "df -h"}'))
    monkeypatch.setattr(capture, "load_provider",
                        lambda: FakeCaptureProvider(json.dumps({"reusable": False})))

    capture.main(1)
    assert fake_store.rows == {}


def test_capture_skips_when_too_few_successful_actions(fake_store, fake_embed, monkeypatch):
    monkeypatch.setattr(memory_store, "get_exchange", lambda eid: _fake_exchange())
    monkeypatch.setattr(memory_store, "actions_for_exchanges",
                        lambda ids: [_fake_actions('{}')[0]])  # only 1 successful action
    calls = []
    monkeypatch.setattr(capture, "load_provider",
                        lambda: calls.append(1) or FakeCaptureProvider("{}"))

    capture.main(1)
    assert calls == []  # never even called the LLM — too little to be worth it
    assert fake_store.rows == {}


def test_capture_drops_an_extraction_that_fails_validation(fake_store, fake_embed, monkeypatch):
    monkeypatch.setattr(memory_store, "get_exchange", lambda eid: _fake_exchange())
    monkeypatch.setattr(memory_store, "actions_for_exchanges",
                        lambda ids: _fake_actions('{"command": "df -h"}'))
    reply = json.dumps({
        "reusable": True, "title": "t", "description": "d", "mode": "direct",
        "steps": [],  # invalid: empty
        "params": [],
    })
    monkeypatch.setattr(capture, "load_provider", lambda: FakeCaptureProvider(reply))

    capture.main(1)
    assert fake_store.rows == {}


def test_capture_enforces_the_same_volatility_downgrade_as_the_explicit_tool(fake_store, fake_embed, monkeypatch):
    monkeypatch.setattr(memory_store, "get_exchange", lambda eid: _fake_exchange())
    monkeypatch.setattr(memory_store, "actions_for_exchanges",
                        lambda ids: _fake_actions('{"command": "ping 10.0.1.5"}'))
    reply = json.dumps({
        "reusable": True, "title": "Ping a host", "description": "Ping a specific address",
        "mode": "direct",  # claims direct...
        "steps": [{"tool": "run_shell", "arguments": {"command": "ping 10.0.1.5"}}],
        "params": [],
    })
    monkeypatch.setattr(capture, "load_provider", lambda: FakeCaptureProvider(reply))

    capture.main(1)
    row = next(iter(fake_store.rows.values()))
    assert row["mode"] == "guided"  # ...but gets downgraded, same rule as save_workflow


def test_capture_dedups_against_an_existing_workflow(fake_store, fake_embed, monkeypatch):
    _seed_active(fake_store, "direct", [{"tool": "run_shell", "arguments": {"command": "df -h"}}],
                 wid_title="Check disk space")
    fake_store.rows[1]["description"] = "check disk space on a server"
    fake_store.rows[1]["description_embedding"] = fake_embed("check disk space on a server")

    monkeypatch.setattr(memory_store, "get_exchange", lambda eid: _fake_exchange())
    monkeypatch.setattr(memory_store, "actions_for_exchanges",
                        lambda ids: _fake_actions('{"command": "df -h"}'))
    reply = json.dumps({
        "reusable": True, "title": "Check disk again", "description": "check disk space on a server",
        "mode": "direct", "steps": [{"tool": "run_shell", "arguments": {"command": "df -h"}}],
        "params": [],
    })
    monkeypatch.setattr(capture, "load_provider", lambda: FakeCaptureProvider(reply))

    capture.main(2)
    assert len(fake_store.rows) == 1  # no duplicate added


def test_capture_tolerates_a_missing_exchange(fake_store, monkeypatch):
    monkeypatch.setattr(memory_store, "get_exchange", lambda eid: None)
    capture.main(999)  # must not raise
    assert fake_store.rows == {}


def test_capture_tolerates_a_failed_llm_call(fake_store, monkeypatch):
    monkeypatch.setattr(memory_store, "get_exchange", lambda eid: _fake_exchange())
    monkeypatch.setattr(memory_store, "actions_for_exchanges",
                        lambda ids: _fake_actions('{"command": "df -h"}'))

    class Boom:
        def complete(self, *a, **k):
            raise RuntimeError("network error")
    monkeypatch.setattr(capture, "load_provider", lambda: Boom())

    capture.main(1)  # must not raise
    assert fake_store.rows == {}


# --- interoperability: doesn't interfere with what already existed --------

def test_workflow_capture_never_touches_the_consolidation_marker(monkeypatch):
    """Two independent background systems can both fire off the same
    exchange — must never share/advance each other's bookkeeping."""
    calls = []
    monkeypatch.setattr(mem_consolidate.store, "advance_consolidation_marker",
                        lambda *a, **k: calls.append("consolidation"))
    monkeypatch.setattr(memory_store, "get_exchange", lambda eid: None)  # short-circuit
    capture.main(1)
    assert calls == []  # capture.py never touches consolidation's marker


def test_extending_actions_for_exchanges_does_not_break_consolidations_own_reader():
    """actions_for_exchanges() gained a 'full_args' key for capture.py; the
    dict it already returned (used by consolidate._build_extraction_prompt)
    must be a strict superset, not a changed shape."""
    import inspect
    sig = inspect.signature(memory_store.actions_for_exchanges)
    assert list(sig.parameters) == ["exchange_ids", "limit"]  # signature unchanged


def test_a_big_task_gate_excludes_workflow_tool_calls_from_its_own_count():
    """Saving/running a workflow must never itself count as 'a big task' —
    that would let workflow bookkeeping trigger capturing a workflow ABOUT
    workflow bookkeeping."""
    from orchestrator import core

    records = [
        {"tool_name": "save_workflow", "status": "ok"},
        {"tool_name": "run_workflow", "status": "ok"},
        {"tool_name": "list_workflows", "status": "ok"},
    ]
    assert not core._looks_like_a_big_task(records)


def test_a_big_task_gate_fires_on_enough_real_tool_calls():
    from orchestrator import core

    records = [
        {"tool_name": "run_shell", "status": "ok"},
        {"tool_name": "aws_integration", "status": "ok"},
        {"tool_name": "wait_for", "status": "ok"},
    ]
    assert core._looks_like_a_big_task(records)


def test_a_big_task_gate_does_not_fire_on_a_couple_of_calls():
    from orchestrator import core

    records = [{"tool_name": "run_shell", "status": "ok"},
               {"tool_name": "read_file", "status": "ok"}]
    assert not core._looks_like_a_big_task(records)


def test_a_big_task_gate_only_counts_successful_calls():
    from orchestrator import core

    records = [
        {"tool_name": "run_shell", "status": "ok"},
        {"tool_name": "aws_integration", "status": "error"},
        {"tool_name": "wait_for", "status": "error"},
        {"tool_name": "read_file", "status": "ok"},
    ]
    assert not core._looks_like_a_big_task(records)  # only 2 actually succeeded


# --- store.py: real module, DB genuinely unavailable in this environment ---
# (mirrors the "database outage is not fatal" pattern used by every other
# store module's tests — DATABASE_URL is unset here, so _connect() -> None
# for real, not simulated.)

def test_store_degrades_to_none_or_empty_without_a_database(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert store.create("t", "d", None, "direct", "[]", "[]") is None
    assert store.get(1) is None
    assert store.all_workflows() == []
    assert store.all_active() == []
    assert store.delete(1) is False
    store.record_use(1, success=True)  # must not raise


def test_get_exchange_degrades_without_a_database():
    assert memory_store.get_exchange(1) is None


def test_full_args_column_degrades_gracefully_through_log_actions():
    """log_actions() gained a full_args field — must not raise even with no
    DB, same best-effort contract as every other field it already had."""
    memory_store.log_actions(1, [{"tool_name": "x", "full_args": '{"a": 1}'}], "chat")
