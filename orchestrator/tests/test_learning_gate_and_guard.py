"""Novelty gate for post-run learners, the hand-coding guard, parameter
aliases/repair in the registry, and the guided-workflow tolerance."""
import os

import pytest

from orchestrator import core
from orchestrator.memory import learning_gate
from orchestrator.providers.base import Response, ToolCall
from orchestrator.tools import load_tools, registry

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="needs a database (set DATABASE_URL to the scratch DB)"
)


class _Call:
    def __init__(self, name, arguments, id="c1"):
        self.name, self.arguments, self.id = name, arguments, id


# ---------------------------------------------------------------- learning gate
def test_user_runs_always_learn():
    assert learning_gate.should_learn(None, "anything", had_errors=False, kind="t") is True
    assert learning_gate.should_learn("api:1:x", "anything", had_errors=False, kind="t") is True
    assert learning_gate.should_learn("task:t1:title", "anything", had_errors=False, kind="t") is True


def test_repeating_source_learns_first_run_then_only_on_errors():
    q = "Check the inbox for new mail from X and reply — gate test 4242"
    learning_gate.reset(learning_gate.request_hash(q))
    src = "schedule:t1:monitor"
    assert learning_gate.should_learn(src, q, had_errors=False, kind="learn", exchange_id=1) is True
    assert learning_gate.should_learn(src, q, had_errors=False, kind="learn", exchange_id=2) is False
    assert learning_gate.should_learn(src, q, had_errors=False, kind="learn", exchange_id=3) is False
    assert learning_gate.should_learn(src, q, had_errors=True, kind="learn", exchange_id=4) is True
    # a different learner has its own first-run
    assert learning_gate.should_learn(src, q, had_errors=False, kind="consolidate", exchange_id=5) is True
    assert learning_gate.should_learn(src, q, had_errors=False, kind="consolidate", exchange_id=6) is False
    learning_gate.reset(learning_gate.request_hash(q))


def test_precheck_suffix_does_not_change_the_hash():
    base = "Watch the thing and act"
    with_pre = base + "\n\nPrecheck result (already fetched by composio_multi_execute_tool, new items):\n{...live ids...}"
    assert learning_gate.request_hash(base) == learning_gate.request_hash(with_pre)
    assert learning_gate.request_hash(base) != learning_gate.request_hash(base + " differently")


def test_watcher_source_is_repeating_and_task_is_not():
    assert learning_gate.is_repeating_source("watcher:t3:x")
    assert learning_gate.is_repeating_source("schedule:t3:x")
    assert not learning_gate.is_repeating_source("task:t3:x")
    assert not learning_gate.is_repeating_source(None)


# ---------------------------------------------------------------- hand-coding guard
def test_code_profile_reminds_then_refuses_workers_and_resets_after_agent():
    g = core._HandWorkGuard("code", worker=True, agent_available=True)
    shell = _Call("run_shell", {"command": "git status"})
    for _ in range(core._CODE_PROFILE_HAND_CALLS):
        assert g.check(shell) is None
        g.note(shell)
    # past the allowance: a reminder (once), still allowed
    assert g.check(shell) is None
    note = g.warning()
    assert note and "CODE task" in note and "cursor_agent" in note
    assert g.warning() is None
    for _ in range(core._CODE_PROFILE_REFUSE_AT - core._CODE_PROFILE_HAND_CALLS):
        assert g.check(shell) is None
        g.note(shell)
    refused = g.check(shell)
    assert refused and refused.startswith("refused:") and "cursor_agent" in refused
    # an agent call is always allowed and resets the allowance
    agent = _Call("cursor_agent", {"prompt": "do it", "workspace": "/x"})
    assert g.check(agent) is None
    g.note(agent)
    assert g.check(shell) is None


def test_code_profile_never_refuses_the_user_facing_loop():
    g = core._HandWorkGuard("code", worker=False, agent_available=True)
    shell = _Call("run_shell", {"command": "git status"})
    for _ in range(core._CODE_PROFILE_REFUSE_AT + 5):
        assert g.check(shell) is None
        g.note(shell)
    note = g.warning()
    assert note and "CODE task" in note and "refused" not in note


def test_no_coding_agent_available_means_no_refusal_and_one_note():
    """The complaint that motivated this: a person without Cursor/Claude Code
    asked for a document and was told to install one. With no agent available
    nothing is ever refused, and the one note says the work is aanya's own."""
    g = core._HandWorkGuard("code", worker=True, agent_available=False)
    read = _Call("run_shell", {"command": "cat orchestrator/core.py"})
    for _ in range(core._CODE_PROFILE_REFUSE_AT + 10):
        assert g.check(read) is None
        g.note(read)
    note = g.warning()
    assert note and "no coding agent" in note.lower() and "install" in note
    assert "refused" not in note.lower()
    assert g.warning() is None


def test_backstop_warns_then_refuses_workers_only():
    read = _Call("run_shell", {"command": "cat orchestrator/core.py"})
    worker = core._HandWorkGuard(None, worker=True)
    user = core._HandWorkGuard(None, worker=False)
    for _ in range(core._HAND_CODING_WARN_AT):
        for g in (worker, user):
            assert g.check(read) is None
            g.note(read)
    assert worker.warning() and worker.warning() is None  # once
    assert user.warning()
    for _ in range(core._HAND_CODING_REFUSE_AT - core._HAND_CODING_WARN_AT):
        for g in (worker, user):
            g.note(read)
    assert worker.check(read) and worker.check(read).startswith("refused:")
    assert user.check(read) is None  # the user-facing loop is never refused


def test_source_touch_detection_is_about_code_files_not_any_shell():
    t = core._HandWorkGuard.touches_source
    assert t(_Call("run_shell", {"command": "sed -n '1,40p' orchestrator/core.py"}))
    assert t(_Call("terminal", {"action": "run", "command": "cat > lib/foo.js <<'EOF'\nx\nEOF"}))
    assert t(_Call("read_file", {"path": "/repo/app/main.ts"}))
    assert not t(_Call("run_shell", {"command": "ls ~/Downloads | wc -l"}))
    assert not t(_Call("run_shell", {"command": "git status && git log -1"}))
    assert not t(_Call("read_file", {"path": "/tmp/notes.md"}))
    assert not t(_Call("run_shell", {"command": "pytest orchestrator/tests/test_x.py -q"}))


def test_run_loop_with_code_profile_refuses_then_delegates(monkeypatch):
    """A code-profile worker that hand-reads past the refusal point gets
    refused results, and a cursor_agent call still goes through."""
    monkeypatch.setenv("AANYA_NO_LEARN", "1")
    monkeypatch.setenv("AANYA_PLAN_GATE", "0")   # this test is about the hand-work guard alone
    monkeypatch.setattr(core, "coding_agent_available", lambda: True)
    calls_made = []

    def fake_execute(name, arguments, cancel_event=None):
        calls_made.append(name)
        return f"ok {name}"

    monkeypatch.setattr(core, "execute", fake_execute)
    n = core._CODE_PROFILE_REFUSE_AT

    class Provider:
        def __init__(self):
            self.turn = 0

        def complete(self, messages, tools=None, system=None):
            self.turn += 1
            if self.turn <= n + 2:
                return Response(content="", model="fake", tool_calls=[
                    ToolCall(id=f"c{self.turn}", name="run_shell", arguments={"command": f"cat a{self.turn}.py"})])
            if self.turn == n + 3:
                return Response(content="", model="fake", tool_calls=[
                    ToolCall(id="agent", name="cursor_agent", arguments={"prompt": "do it", "workspace": "/w"})])
            return Response(content="done", model="fake", tool_calls=[])

    monkeypatch.setattr(core, "load_provider", lambda *a, **k: Provider())
    monkeypatch.setattr(core, "detect_provider_override", lambda q: None)
    monkeypatch.setattr(core, "_gather_preflight", lambda *a, **k: ([], "", "", "", "", "", "", "", "", "", ""))
    monkeypatch.setattr(core, "log_exchange", lambda *a, **k: None)
    monkeypatch.setattr(core, "merge_exchange_trace", lambda *a, **k: None)
    monkeypatch.setattr(core, "should_consolidate", lambda: False)
    monkeypatch.setattr(core, "_flush_lessons", lambda *a, **k: None)
    monkeypatch.setattr(core, "_status", lambda *a, **k: None)
    out = core.run("Repo work", source="task:t1:code", profile="code")
    assert out == "done"
    # exactly n hand calls executed, the next two were refused (not executed), then the agent ran
    assert calls_made.count("run_shell") == n
    assert calls_made[-1] == "cursor_agent"


# ---------------------------------------------------------------- registry aliases / repair
def test_alias_renames_and_reports():
    load_tools()
    out = registry.execute("read_file", {"file_path": "/etc/hosts"})
    assert "[note:" in out and "'file_path' is called 'path'" in out
    assert "localhost" in out


def test_alias_never_overrides_an_explicit_canonical_value(tmp_path):
    load_tools()
    real = tmp_path / "a.txt"
    real.write_text("REAL")
    out = registry.execute("read_file", {"path": str(real), "file_path": "/nonexistent"})
    # the canonical value stays; the unknown alias is reported as an error (validation), not silently dropped
    assert "REAL" in out or out.startswith("error:")


def test_repair_redirects_run_shell_timeout_to_terminal():
    load_tools()
    out = registry.execute("run_shell", {"command": "echo repaired", "timeout_seconds": 20})
    assert out.startswith("[note: redirected:")
    assert "repaired" in out
    out2 = registry.execute("run_shell", {"command": "echo plain"})
    assert out2.strip() == "plain"


# ---------------------------------------------------------------- guided workflows tolerate missing params
def test_guided_workflow_missing_param_returns_plan_not_error(monkeypatch):
    from orchestrator.tools import run_workflow as rw

    wf = {"id": 7, "title": "T", "status": "active", "mode": "guided", "params": "[]",
          "steps": '[{"tool": "run_shell", "arguments": {"command": "echo {{host}} {{port}}"}}]'}
    monkeypatch.setattr(rw.store, "get", lambda wid: wf)
    monkeypatch.setattr(rw.store, "record_use", lambda wid: None)
    out = rw._run_workflow(7, params={"host": "h"})
    assert not out.startswith("error:")
    assert "{{port}}" in out and "port" in out.split("\n")[1]


# ---------------------------------------------------------------- duplicate entity summaries collapse
def test_assemble_drops_a_paraphrased_duplicate_entity_summary():
    from orchestrator.memory import context_budget as cb

    base = ("Ishita Master is Harsh's sister, a PhD candidate in Clinical Bioanalytical Chemistry at "
            "Cleveland State University finishing December 2026, now on the job market for Ohio research roles.")
    para = ("Ishita Rohit Master is Harsh's sister and a PhD candidate in Clinical Bioanalytical Chemistry at "
            "Cleveland State University (finishing December 2026), now on the job market for Ohio research roles.")
    other = ("aanya-server is the EC2 box in Mumbai that hosts the orchestrator API behind Caddy, deployed from the "
             "main branch by the webhook, with a persistent spot request and an elastic IP.")
    out = cb.assemble(
        [{"id": 1, "type": "person", "name": "Ishita Master", "summary": base},
         {"id": 2, "type": "person", "name": "Ishita Rohit Master", "summary": para},
         {"id": 3, "type": "thing", "name": "aanya-server", "summary": other}],
        [], [],
    )
    assert out.count("PhD candidate") == 1
    assert "aanya-server" in out


# ---------------------------------------------------------------- consolidation skips quiet repeats, marker still advances
def test_consolidation_skips_repeat_monitor_runs_but_advances_marker(monkeypatch):
    from orchestrator import logging_store
    from orchestrator.memory import consolidate, store

    q = "Monitor the widget feed and act — consolidation gate test 9191"
    learning_gate.reset(learning_gate.request_hash(q))
    # drain the backlog first so only our rows are in play
    ex, mx = store.exchanges_since_marker()
    if mx:
        store.advance_consolidation_marker(mx)
    ids = [
        logging_store.log_exchange("fake", "fake", q, "nothing new", source="schedule:t1:widget"),
        logging_store.log_exchange("fake", "fake", q, "nothing new", source="schedule:t1:widget"),
        logging_store.log_exchange("fake", "fake", "what is 2+2", "4", source="api:1:user"),
    ]
    assert all(ids)
    seen_groups = []

    def fake_group(provider, exchanges):
        seen_groups.append([e["id"] for e in exchanges])
        return True, {"exchanges": len(exchanges), "saved": 0, "entities": 0, "episodes": 0,
                      "episodes_dup": 0, "lessons": 0, "lessons_merged": 0, "procedures_merged": 0,
                      "archived": 0, "procedures_mined": 0}

    monkeypatch.setattr(consolidate, "_consolidate_group", fake_group)
    monkeypatch.setattr(consolidate, "load_provider", lambda: object())
    monkeypatch.setattr(consolidate, "mine_procedures", lambda: 0)
    consolidate._consolidate()
    passed = {i for g in seen_groups for i in g}
    assert ids[0] in passed          # first run of the monitor request: learned from
    assert ids[1] not in passed      # quiet repeat: skipped
    assert ids[2] in passed          # the user's own turn: always
    _, after = store.exchanges_since_marker()
    assert not _, "every exchange, skipped or not, counts as processed"
    learning_gate.reset(learning_gate.request_hash(q))
