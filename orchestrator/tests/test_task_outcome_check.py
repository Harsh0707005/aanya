"""Every task ends by checking it actually worked.

The cheap reviewer pass now runs on every non-media task (not only code
tasks); a success claimed without the real effect being verified is a severe
concern that goes to adjudication (which has tools to re-check), and a severe
concern records a durable outcome lesson.
"""

from __future__ import annotations

import os

import pytest

from orchestrator import core
from orchestrator.tasks import review, runner
from orchestrator.tasks.registry import TaskStatus


def _run(monkeypatch, request, review_result, *, record=None):
    """Run a non-code task (the worker calls no coding tool) through the real
    runner with the provider, persistence and emit stubbed."""
    reviewed = []
    adjudicated = []

    def fake_core_run(query, **kw):
        return "All done — the email has been sent."

    monkeypatch.setattr(core, "run", fake_core_run)
    monkeypatch.setattr(runner, "_worker_attachments", lambda s, c: [])
    monkeypatch.setattr(runner, "_persist", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_persist_chat_trail", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_emit", lambda *a, **k: None)
    monkeypatch.setattr(review, "review", lambda req, res: reviewed.append(req) or review_result)
    monkeypatch.setattr(review, "adjudicate", lambda *a, **k: adjudicated.append(a) or "re-checked: actually sent")
    monkeypatch.setattr(review, "record_outcome_lesson", record if record is not None else (lambda *a, **k: None))

    task = runner._registry.create("send the note", request)
    runner._run_task_body(task, voice=False)
    return task, reviewed, adjudicated


def test_a_non_code_task_is_now_reviewed(monkeypatch):
    task, reviewed, _ = _run(monkeypatch, "send Leo the sample", ("ok", "", ""))
    assert reviewed == ["send Leo the sample"]   # previously skipped — only code tasks were reviewed
    assert task.status == TaskStatus.DONE


def test_a_severe_concern_adjudicates_and_records_a_lesson(monkeypatch):
    lessons = []
    task, reviewed, adjudicated = _run(
        monkeypatch, "send Leo the sample", ("concerns", "major", "claims the email sent without verifying it"),
        record=lambda request, note: lessons.append((request, note)),
    )
    assert reviewed and adjudicated                 # the reviewer ran AND adjudication re-checked
    assert lessons == [("send Leo the sample", "claims the email sent without verifying it")]
    assert task.result == "re-checked: actually sent"
    assert task.rechecked is True


def test_a_minor_concern_is_a_caveat_not_a_recheck_or_lesson(monkeypatch):
    lessons = []
    task, _, adjudicated = _run(
        monkeypatch, "summarise the inbox", ("concerns", "minor", "one thread was ambiguous"),
        record=lambda *a, **k: lessons.append(a),
    )
    assert adjudicated == [] and lessons == []      # minor stays a caveat
    assert task.status == TaskStatus.DONE
    assert task.review == ("concerns", "minor", "one thread was ambiguous")


def test_media_tasks_still_skip_review(monkeypatch):
    reviewed = []
    monkeypatch.setattr(core, "run", lambda q, **kw: "here's the film")
    monkeypatch.setattr(runner, "_worker_attachments", lambda s, c: [{"id": "a" * 32, "filename": "demo.mp4", "content_type": "video/mp4"}])
    monkeypatch.setattr(runner, "_persist", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_persist_chat_trail", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_emit", lambda *a, **k: None)
    monkeypatch.setattr(review, "review", lambda req, res: reviewed.append(req) or ("ok", "", ""))
    task = runner._registry.create("demo film", "make the launch film")
    runner._run_task_body(task, voice=False)
    assert reviewed == [] and task.status == TaskStatus.DONE


def test_reviewer_uses_the_cheap_utility_model(monkeypatch):
    import orchestrator.config as config

    seen = {}

    class FakeProvider:
        def __init__(self, model=None):
            seen["model"] = model

        def complete(self, messages, tools=None, system=None, **kw):
            from orchestrator.providers.base import Response
            return Response(model=seen["model"] or "x", content="OK")

    # Force the utility role to resolve to a stub provider with a known cheap
    # model, and confirm review() goes through provider_for_role("utility").
    monkeypatch.setenv("DEEPSEEK_API_KEY", "x")
    monkeypatch.setenv("AANYA_UTILITY_ORDER", "deepseek")
    monkeypatch.setenv("AANYA_UTILITY_MODEL_DEEPSEEK", "cheap-test-model")
    monkeypatch.setitem(config._PROVIDERS, "deepseek", FakeProvider)
    monkeypatch.setattr(config, "_ORIGINAL_LOAD_PROVIDER", config.load_provider)
    config._unhealthy.clear()
    verdict, _, _ = review.review("req", "res")
    assert seen["model"] == "cheap-test-model"
    assert verdict == "ok"


# ---------------------------------------------------------------- real DB


pytestmark_db = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL not set")


@pytestmark_db
def test_record_outcome_lesson_writes_and_dedups(monkeypatch):
    import uuid

    from orchestrator import db
    from orchestrator.memory import consolidate, embeddings

    tag = f"zq{uuid.uuid4().hex[:10]}"
    monkeypatch.setattr(embeddings, "embed", lambda text: [0.01] * 1536)
    monkeypatch.setattr(consolidate, "embed", lambda text: [0.01] * 1536)

    def count():
        conn = db.connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) FROM memories WHERE content LIKE %s", (f"%{tag}%",))
                return cur.fetchone()[0]
        finally:
            conn.close()

    try:
        review.record_outcome_lesson(f"send the {tag} report", f"claimed sent, never checked {tag}")
        assert count() == 1
        # Same lesson again -> deduped by the memory store, no second row.
        review.record_outcome_lesson(f"send the {tag} report", f"claimed sent, never checked {tag}")
        assert count() == 1
        # Empty note -> no-op.
        review.record_outcome_lesson(f"{tag} x", "")
        rows = count()
        assert rows == 1
    finally:
        conn = db.connect()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM memories WHERE content LIKE %s", (f"%{tag}%",))
        conn.commit()
        conn.close()


def test_adjudication_keeps_only_the_answer_written_to_the_person():
    """The adjudicated result lands in the person's chat as the task's result;
    everything the model says to the reviewer before FINAL ANSWER: is dropped
    (a live run showed "Fair catch — the reviewer is right…" as the result)."""
    from orchestrator.tasks.review import final_answer_for_user

    raw = ("Fair catch — the path and commit line in my last message were wrong.\n\n"
           "FINAL ANSWER:\nDone. The tool is in your private repo: https://github.com/x/y (29 tests pass).")
    assert final_answer_for_user(raw) == "Done. The tool is in your private repo: https://github.com/x/y (29 tests pass)."
    assert final_answer_for_user("**Final answer:** All built.") == "All built."
    assert final_answer_for_user("No marker, unchanged.") == "No marker, unchanged."


def test_a_quick_read_only_errand_skips_the_review(monkeypatch):
    from orchestrator.tasks import runner
    from orchestrator.tasks.registry import Task

    t = Task(id="t1", title="HN", request="Depth: quick\n\nGoal: report the top 3")
    rows = lambda *r: monkeypatch.setattr("orchestrator.memory.store.actions_for_source", lambda s: list(r))  # noqa: E731
    sh = lambda c: {"tool_name": "run_shell", "args_preview": c}  # noqa: E731
    rows({"tool_name": "lookup", "args_preview": "action=run"}, sh("curl -s https://x.test/api 2>/dev/null | head -c 200"))
    assert runner._is_read_only_errand(t, "task:t1:HN") is True
    rows(sh("curl -s -X POST https://x.test/send"))
    assert runner._is_read_only_errand(t, "task:t1:HN") is False        # a write
    rows(sh("echo hi > /tmp/x"))
    assert runner._is_read_only_errand(t, "task:t1:HN") is False
    rows({"tool_name": "cursor_agent", "args_preview": "x"})
    assert runner._is_read_only_errand(t, "task:t1:HN") is False        # a coding agent
    rows({"tool_name": "composio_multi_execute_tool", "args_preview": "x"})
    assert runner._is_read_only_errand(t, "task:t1:HN") is False        # an unknown tool is reviewed
    rows()
    assert runner._is_read_only_errand(t, "task:t1:HN") is False        # nothing logged: do not guess
    t2 = Task(id="t2", title="x", request="Depth: standard\n\nGoal: ...")
    rows({"tool_name": "lookup", "args_preview": "action=run"})
    assert runner._is_read_only_errand(t2, "task:t2:x") is False         # only quick errands
