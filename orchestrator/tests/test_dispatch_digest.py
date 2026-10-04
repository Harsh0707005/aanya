"""Hermetic tests for the multi-worker live/final status digest (B) and for the
task-trail ownership rule (A) — a task may only ever write its trail/outcome
onto a conversation it is genuinely owned by.
"""

from __future__ import annotations

import orchestrator.logging_store as logging_store
import orchestrator.tasks.runner as runner
from orchestrator.tasks.registry import Task, TaskStatus
from orchestrator.tasks.runner import dispatch_digest


# ============================================================ (B) the digest

def test_empty():
    assert dispatch_digest([]) == ""
    assert dispatch_digest(None) == ""  # type: ignore[arg-type]


def test_single_done_returns_raw_result():
    assert (
        dispatch_digest(
            [{"id": "t1", "title": "count files", "status": "done", "result": "42"}]
        )
        == "42"
    )


def test_single_failed_returns_error():
    out = dispatch_digest(
        [{"id": "t1", "title": "x", "status": "failed", "error": "boom"}]
    )
    assert out == "Task failed: boom"


def test_single_running_turn_is_an_informative_handover():
    out = dispatch_digest(
        [
            {
                "id": "t1",
                "title": "Build the Monitors surface",
                "status": "running",
                "elapsed_seconds": 95,
                "activity": [
                    {"text": "using cursor agent..."},
                    {"text": "cursor agent done — app/monitors.jsx"},
                ],
            }
        ]
    )
    # plain-words opening, not just a count of running/finished
    assert "Handed this off to **1 background worker**" in out
    assert "still working on it now" in out
    assert "Build the Monitors surface" in out
    assert "running · 1m 35s" in out               # state + how long
    assert "now: cursor agent done — app/monitors.jsx" in out  # doing right now
    assert "so far: using cursor agent..." in out              # recent history
    assert "running, " not in out                  # not the old thin header


def test_progress_while_some_still_running():
    out = dispatch_digest(
        [
            {"id": "t1", "title": "alpha", "status": "done", "result": "ok A",
             "elapsed_seconds": 74},
            {"id": "t2", "title": "beta", "status": "started", "elapsed_seconds": 41,
             "activity": [{"text": "using browser navigate..."}]},
            {"id": "t3", "title": "gamma", "status": "queued"},
        ]
    )
    assert "Handed this off to **3 background workers**" in out
    assert "**1** finished, **2** still running" in out
    # finished worker carries its outcome
    assert "✓ **alpha** — done · 1m 14s" in out
    assert "ok A" in out
    # running workers carry their state + current step
    assert "… **beta** — starting · 41s" in out
    assert "now: using browser navigate..." in out
    assert "… **gamma** — queued" in out
    assert "running, " not in out


def test_final_consolidates_all_outcomes():
    out = dispatch_digest(
        [
            {"id": "t1", "title": "alpha", "status": "done", "result": "ok A"},
            {"id": "t2", "title": "beta", "status": "failed", "error": "nope"},
            {"id": "t3", "title": "gamma", "status": "cancelled"},
        ]
    )
    assert "All **3 background workers** finished" in out
    assert "**alpha** — done" in out and "ok A" in out
    assert "**beta** — failed" in out and "nope" in out
    assert "**gamma** — cancelled" in out
    assert "running," not in out


def test_failure_shows_the_actual_error_plainly():
    out = dispatch_digest(
        [
            {"id": "t1", "title": "Migrate the DB", "status": "failed",
             "error": "psycopg.OperationalError: could not connect to server "
                      "(port 5432)"},
            {"id": "t2", "title": "Write release notes", "status": "done",
             "result": "done"},
        ]
    )
    assert "failed" in out
    assert "psycopg.OperationalError: could not connect to server (port 5432)" in out


def test_truncated_result_still_reads_as_prose_not_a_fragment():
    long = "Here is the summary of what I found. " + ("longword " * 400)
    out = dispatch_digest(
        [
            {"id": "t1", "title": "Long one", "status": "done", "result": long},
            {"id": "t2", "title": "Second", "status": "done", "result": "short"},
        ]
    )
    assert "**Long one** — done" in out              # the title supplies context
    assert "Here is the summary of what I found." in out  # meaningful opening kept
    body = out.split("**Long one** — done\n", 1)[1].split("\n\n", 1)[0]
    assert body.rstrip().endswith("longword …")      # elision marked, cut on a
    assert "\nlongword longword …" not in body       # whole word — never a fragment
    assert "longwor …" not in body


# =================================================== (A) trail ownership

class _FakeStore:
    """A tiny in-memory stand-in for the ``exchanges`` table + the logging_store
    helpers ``_persist_pwa_trail`` uses. The two source helpers mirror the real
    SQL: the OLD one matches the source string alone (the bug), the NEW one also
    scopes by conversation ownership.
    """

    def __init__(self):
        self.rows: dict[int, dict] = {}
        self._next = 1
        self.touched: list[tuple[int, dict]] = []
        self.parent_for: dict[tuple[str, str], int] = {}

    def insert(self, source, conversation_id, trace=None) -> int:
        rid = self._next
        self._next += 1
        self.rows[rid] = {
            "source": source,
            "conversation_id": conversation_id,
            "trace": trace if trace is not None else {},
        }
        return rid

    # --- logging_store.latest_exchange_id_for_source (the OLD, buggy lookup):
    #     matches the source string alone, ignoring the conversation.
    def old_source_only(self, source):
        ids = [i for i, r in self.rows.items() if r["source"] == source]
        return max(ids) if ids else None

    # --- logging_store.latest_worker_exchange_id_for_source (the FIX): source
    #     AND the task's conversation (NULL for a conversation-less task).
    def worker_scoped(self, source, conversation_id):
        if conversation_id:
            ids = [i for i, r in self.rows.items()
                   if r["source"] == source and r["conversation_id"] == conversation_id]
        else:
            ids = [i for i, r in self.rows.items()
                   if r["source"] == source and r["conversation_id"] is None]
        return max(ids) if ids else None

    def merge(self, eid, patch):
        row = self.rows.get(eid)
        if row is None:
            return
        self.touched.append((eid, patch))
        tr = row["trace"]
        if patch.get("activity"):
            tr.setdefault("activity", []).extend(patch["activity"])
        if patch.get("tasks"):
            by_id = {t.get("id") or t.get("task_id"): t
                     for t in tr.get("tasks") or [] if isinstance(t, dict)}
            for t in patch["tasks"]:
                tid = t.get("id") or t.get("task_id")
                prev = dict(by_id.get(tid) or {})
                prev.update({k: v for k, v in t.items() if v is not None})
                prev["id"] = tid
                by_id[tid] = prev
            tr["tasks"] = list(by_id.values())
        if patch.get("outcome"):
            tr["outcome"] = patch["outcome"]

    def find_parent(self, conversation_id, task_id):
        return self.parent_for.get((conversation_id, task_id))

    def get_trace(self, eid):
        row = self.rows.get(eid)
        return dict(row["trace"]) if row else {}

    def touched_ids(self):
        return {eid for eid, _ in self.touched}


def _install_fake_store(monkeypatch) -> _FakeStore:
    fake = _FakeStore()
    # both names are patched: the fixed code must use the scoped one, and if it
    # ever regresses to the source-only one the leak test below fails.
    monkeypatch.setattr(logging_store, "latest_exchange_id_for_source", fake.old_source_only)
    monkeypatch.setattr(logging_store, "latest_worker_exchange_id_for_source", fake.worker_scoped)
    monkeypatch.setattr(logging_store, "merge_exchange_trace", fake.merge)
    monkeypatch.setattr(logging_store, "find_parent_exchange_for_task", fake.find_parent)
    monkeypatch.setattr(logging_store, "get_exchange_trace", fake.get_trace)
    return fake


def _task(tid, title, *, status=TaskStatus.DONE, result=None, error=None,
          conversation_id=None):
    t = Task(id=tid, title=title, request="do it")
    t.conversation_id = conversation_id
    t.status = status
    t.result = result
    t.error = error
    t.activity = [{"ts": 1.0, "message": "using run shell..."}]
    t.started_at = 1000.0
    t.finished_at = 1100.0  # 100s elapsed
    return t


def test_conversation_less_task_never_writes_onto_a_conversation(monkeypatch):
    """(A): a watcher/schedule task (no conversation_id) whose source string
    collides with a conversation exchange must write NOTHING to that
    conversation — the reused local id + repeated title case."""
    fake = _install_fake_store(monkeypatch)
    src = "task:t7:Send the report"
    conv_eid = fake.insert(source=src, conversation_id="conv-A",
                           trace={"tasks": []})

    runner._persist_pwa_trail(
        _task("t7", "Send the report", result="RESULT-FOR-CONV-A?"),
        src,
        None,  # no conversation of its own
    )

    assert fake.touched == []                                   # nothing written
    assert fake.rows[conv_eid]["trace"] == {"tasks": []}        # conv-A untouched


def test_conversation_less_task_writes_only_its_own_record(monkeypatch):
    """It may persist to its OWN conversation-less source record — just never to
    a conversation exchange."""
    fake = _install_fake_store(monkeypatch)
    src = "watcher:t3:Watcher: email monitor"
    own = fake.insert(source=src, conversation_id=None)          # its own row
    stale = fake.insert(source=src, conversation_id="conv-A")    # a reused source
    runner._persist_pwa_trail(
        _task("t3", "Watcher: email monitor", result="nothing new"), src, None
    )
    assert own in fake.touched_ids()
    assert stale not in fake.touched_ids()


def test_conversation_owned_task_still_persists_and_refreshes_parent(monkeypatch):
    """No regression on the legit path: a task dispatched FROM a conversation
    still writes its own in-conversation exchange AND rebuilds the multi-worker
    digest on the parent manager turn."""
    fake = _install_fake_store(monkeypatch)
    src = "task:t2:Owned work"
    own = fake.insert(source=src, conversation_id="conv-B")
    parent = fake.insert(
        source="api",
        conversation_id="conv-B",
        trace={"tasks": [
            {"id": "t2", "title": "Owned work", "status": "running"},
            {"id": "t3", "title": "Sibling", "status": "done", "result": "sib ok",
             "elapsed_seconds": 10},
        ]},
    )
    fake.parent_for[("conv-B", "t2")] = parent

    runner._persist_pwa_trail(
        _task("t2", "Owned work", result="owned ok", conversation_id="conv-B"),
        src,
        "conv-B",
    )

    assert own in fake.touched_ids()       # its own row in the conversation
    assert parent in fake.touched_ids()    # the manager turn
    outcome = fake.rows[parent]["trace"].get("outcome") or ""
    assert "owned ok" in outcome           # its own result included
    assert "Sibling" in outcome            # the sibling digest rebuilt too
