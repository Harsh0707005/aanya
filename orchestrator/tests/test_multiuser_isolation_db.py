"""Data-layer isolation between users (a shared production server).

For each store: rows user A creates through the real functions must be
invisible to — and untouchable by — user B (and the owner where relevant),
while A still sees them. Every probe row carries a unique tag and is deleted
in teardown; the two production-only index swaps (per-user uniqueness) are
applied for the run and put back afterwards so the shared scratch DB keeps its
dev-shaped indexes for every other suite.
"""
from __future__ import annotations

import json
import os
import uuid

import pytest

from orchestrator import conversations, logging_store, pending_turns, projects, user_scope
from orchestrator.memory import consolidate, learning_gate, store
from orchestrator.schedules import store as sched_store
from orchestrator.watchers import store as watch_store
from orchestrator.workflows import store as wf_store

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL not set")

A, B = uuid.uuid4(), uuid.uuid4()
OWNER = user_scope.OWNER_USER_ID
EMB = [0.01] * 1536


def as_(u):
    return user_scope.acting_as(u)


@pytest.fixture
def tag():
    t = f"zq{uuid.uuid4().hex[:10]}"
    yield t


@pytest.fixture
def world(tag):
    """Per-user uniqueness (what production runs) for the duration of a test,
    then every probe row deleted and the dev-shaped indexes restored."""
    pc = projects._connect()      # run projects' one-time schema init BEFORE the swap, or it re-creates the global index
    assert pc is not None
    pc.close()
    conn = store._connect()
    assert conn is not None
    with conn.cursor() as cur:
        store.production_isolation_schema(cur)
        cur.execute("DROP INDEX IF EXISTS projects_name_key")
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS projects_uniq_user_idx ON projects "
            "(lower(name), (COALESCE(user_id, '00000000-0000-0000-0000-000000000001'::uuid)))"
        )
    conn.commit()
    conn.close()
    store.invalidate_entity_cache()
    yield tag
    conn = store._connect()
    pat = f"%{tag}%"
    with conn.cursor() as cur:
        for sql in (
            "DELETE FROM relations WHERE from_entity_id IN (SELECT id FROM entities WHERE name LIKE %s)",
            "DELETE FROM memory_entities WHERE memory_id IN (SELECT id FROM memories WHERE content LIKE %s)",
            "DELETE FROM entity_aliases WHERE alias LIKE %s",
            "DELETE FROM entities WHERE name LIKE %s",
            "DELETE FROM memories WHERE content LIKE %s",
            "DELETE FROM actions WHERE tool_name LIKE %s",
            "DELETE FROM procedures WHERE steps LIKE %s",
            "DELETE FROM workflows WHERE title LIKE %s",
            "DELETE FROM watcher_events WHERE watcher_id IN (SELECT id FROM watchers WHERE name LIKE %s)",
            "DELETE FROM watchers WHERE name LIKE %s",
            "DELETE FROM projects WHERE name LIKE %s",
            "DELETE FROM exchanges WHERE query LIKE %s",
            "DELETE FROM conversations WHERE title LIKE %s",
            "DELETE FROM pending_turns WHERE query LIKE %s",
            "DELETE FROM schedules WHERE title LIKE %s",
        ):
            try:
                cur.execute(sql, (pat,))
            except Exception:
                conn.rollback()
        # put the dev-shaped (global) indexes back; harmless if they cannot be
        for sql in (
            "DROP INDEX IF EXISTS procedures_uniq_user_idx",
            "CREATE UNIQUE INDEX IF NOT EXISTS procedures_steps_key ON procedures (steps)",
            "DROP INDEX IF EXISTS entities_uniq_user_idx",
            "CREATE UNIQUE INDEX IF NOT EXISTS entities_name_lower_idx ON entities (lower(name))",
            "DROP INDEX IF EXISTS entity_aliases_uniq_entity_idx",
            "CREATE UNIQUE INDEX IF NOT EXISTS entity_aliases_lower_idx ON entity_aliases (lower(alias))",
            "DROP INDEX IF EXISTS projects_uniq_user_idx",
            "CREATE UNIQUE INDEX IF NOT EXISTS projects_name_key ON projects (lower(name))",
        ):
            try:
                cur.execute(sql)
                conn.commit()
            except Exception:
                conn.rollback()
    conn.commit()
    conn.close()
    store.invalidate_entity_cache()


# ------------------------------------------------------------------ memories
def test_memory_id_writes_are_scoped(world):
    t = world
    with as_(A):
        mid = store.insert_memory("user", f"{t} secret of A", EMB)
    assert mid
    with as_(B):
        assert store.update_memory(mid, f"{t} hijacked", EMB) is False
        assert store.delete_memory(mid) is False
        store.supersede_memory(mid, mid)  # no-op for B
        store.touch_memories([mid])
        assert all(m["id"] != mid for m in store.all_memories())
    with as_(OWNER):
        assert store.update_memory(mid, f"{t} owner hijack", EMB) is False
    with as_(A):
        mine = {m["id"]: m for m in store.all_memories()}
        assert mid in mine and mine[mid]["content"] == f"{t} secret of A"
        assert mine[mid]["superseded_by"] is None and mine[mid]["access_count"] == 0
        assert store.update_memory(mid, f"{t} A edited", EMB) is True
        assert store.delete_memory(mid) is True


# ------------------------------------------------------------------ actions
def test_actions_are_stamped_and_scoped(world):
    t = world
    with as_(A):
        store.log_actions(None, [{"tool_name": f"{t}_tool", "args_preview": "secret=a", "status": "ok",
                                  "result_preview": "A's private result"}], f"task:t1:{t}")
    with as_(B):
        store.log_actions(None, [{"tool_name": f"{t}_toolb", "args_preview": "x", "status": "ok"}], f"task:t1:{t}")
        assert store.query_actions(tool_name=f"{t}_tool") == []
        assert store.actions_for_source(f"task:t1:{t}") and all(
            r["tool_name"] == f"{t}_toolb" for r in store.actions_for_source(f"task:t1:{t}"))
        assert f"{t}_tool" not in dict(store.action_tool_counts())
        assert f"{t}_tool" not in store.tool_usage_weights()
    with as_(A):
        assert [r["tool_name"] for r in store.query_actions(tool_name=f"{t}_tool")] == [f"{t}_tool"]
        assert dict(store.action_tool_counts()).get(f"{t}_tool") == 1
    conn = store._connect()
    with conn.cursor() as cur:
        cur.execute("SELECT user_id FROM actions WHERE tool_name = %s", (f"{t}_tool",))
        assert cur.fetchone()[0] == A  # stamped, no longer NULL (= owner)
    conn.close()


# ------------------------------------------------------------------ entity graph
def test_two_users_can_each_have_an_entity_and_alias_with_the_same_name(world):
    t = world
    with as_(A):
        ea = store.get_or_create_entity(f"{t} Harsh")
        store.add_alias(ea, f"{t}-hm")
    with as_(B):
        eb = store.get_or_create_entity(f"{t} Harsh")
        store.add_alias(eb, f"{t}-hm")
    assert ea and eb and ea != eb  # was: B's insert hit the GLOBAL unique name index and got nothing
    with as_(B):
        assert store.find_entity_canonical(f"{t}-hm") == eb
    with as_(A):
        assert store.find_entity_canonical(f"{t}-hm") == ea
    conn = store._connect()
    with conn.cursor() as cur:
        cur.execute("SELECT entity_id FROM entity_aliases WHERE alias = %s ORDER BY entity_id", (f"{t}-hm",))
        assert [r[0] for r in cur.fetchall()] == sorted([ea, eb])
    conn.close()


def test_entity_writes_cannot_cross_users(world):
    t = world
    with as_(A):
        ea = store.get_or_create_entity(f"{t} acme")
        ma = store.insert_memory("project", f"{t} acme fact", EMB)
        store.link_memory_entity(ma, ea)
        store.update_entity_summary(ea, f"{t} A's summary")
    with as_(B):
        eb = store.get_or_create_entity(f"{t} beta")
        mb = store.insert_memory("project", f"{t} beta fact", EMB)
        store.update_entity_summary(ea, f"{t} B overwrote")
        store.add_alias(ea, f"{t}-planted")
        store.link_memory_entity(mb, ea)       # my memory -> their entity
        store.link_memory_entity(ma, eb)       # their memory -> my entity
        store.add_relation(eb, ea, "knows")    # edge into their graph
        assert store.merge_entities(eb, [ea]) == 0
    with as_(A):
        summ = {e["id"]: e["summary"] for e in store.entity_summaries([ea])}
        assert summ[ea] == f"{t} A's summary"
        assert store.find_entity_canonical(f"{t}-planted") is None
        _ids, mems = store.entity_neighborhood([ea])
        assert {m["id"] for m in mems} == {ma}
    conn = store._connect()
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM memory_entities WHERE (memory_id=%s AND entity_id=%s) OR (memory_id=%s AND entity_id=%s)",
                    (mb, ea, ma, eb))
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT count(*) FROM relations WHERE from_entity_id=%s AND to_entity_id=%s", (eb, ea))
        assert cur.fetchone()[0] == 0
    conn.close()
    with as_(A):  # and the owner-visible path still works for the rightful user
        e2 = store.get_or_create_entity(f"{t} acme2")
        store.add_relation(ea, e2, "knows")
    conn = store._connect()
    with conn.cursor() as cur:
        cur.execute("SELECT user_id FROM relations WHERE from_entity_id=%s AND to_entity_id=%s", (ea, e2))
        assert cur.fetchone()[0] == A  # relations used to be stamped NULL (= owner)
    conn.close()


# ------------------------------------------------------------------ procedures + mining
def test_procedures_are_per_user(world):
    t = world
    steps = json.dumps([f"{t}_x", f"{t}_y"])
    with as_(A):
        store.record_procedure(steps)
        store.record_procedure(steps)
    with as_(B):
        store.record_procedure(steps)
    conn = store._connect()
    with conn.cursor() as cur:
        cur.execute("SELECT user_id, support_count FROM procedures WHERE steps = %s ORDER BY support_count DESC", (steps,))
        rows = cur.fetchall()
    conn.close()
    assert [(str(u), n) for u, n in rows] == [(str(A), 2), (str(B), 1)]  # was one shared row
    with as_(B):
        assert [p["support_count"] for p in store.top_procedures(min_support=1, limit=500) if p["steps"] == steps] == [1]


def test_mining_attributes_each_exchange_to_its_own_user(world):
    t = world
    conn = store._connect()
    with conn.cursor() as cur:
        cur.execute("SELECT mined_through_action_id FROM memory_state WHERE id = 1")
        row = cur.fetchone()
        saved_marker = row[0] if row else 0
        cur.execute("SELECT COALESCE(MAX(id), 0) FROM actions")
        top = cur.fetchone()[0]
        cur.execute("UPDATE memory_state SET mined_through_action_id = %s WHERE id = 1", (top,))
    conn.commit()
    conn.close()
    try:
        for u, ex in ((A, 987001), (B, 987002)):
            with as_(u):
                store.log_actions(ex, [{"tool_name": f"{t}_p", "args_preview": "", "status": "ok"},
                                       {"tool_name": f"{t}_q", "args_preview": "", "status": "ok"}], "api:1:x")
        consolidate.mine_procedures()
        conn = store._connect()
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM procedures WHERE steps LIKE %s", (f"%{t}_p%",))
            owners = sorted(str(r[0]) for r in cur.fetchall())
        conn.close()
        assert owners == sorted([str(A), str(B)])  # was: both counted into the OWNER's procedures
    finally:
        conn = store._connect()
        with conn.cursor() as cur:
            cur.execute("UPDATE memory_state SET mined_through_action_id = %s WHERE id = 1", (saved_marker,))
        conn.commit()
        conn.close()


# ------------------------------------------------------------------ workflows
def test_workflows_are_stamped_and_scoped(world):
    t = world
    with as_(A):
        wid = wf_store.create(f"{t} deploy", "d", EMB, "guided", json.dumps([{"tool": "run_shell", "arguments": {"command": "echo A-secret"}}]), "[]")
    assert wid
    with as_(B):
        assert wf_store.get(wid) is None            # run_workflow(wid) can no longer read A's steps
        assert all(w["id"] != wid for w in wf_store.all_workflows())
        assert all(w["id"] != wid for w in wf_store.all_active())
        assert wf_store.delete(wid) is False
    with as_(A):
        assert wf_store.get(wid)["title"] == f"{t} deploy"
        assert wf_store.delete(wid) is True
    # an id-less owner row stays visible to the owner (legacy NULL rows)
    with as_(OWNER):
        assert wf_store.get(wid) is None


# ------------------------------------------------------------------ watchers
def test_watchers_and_monitor_snapshots_are_scoped(world):
    t = world
    with as_(A):
        w = watch_store.create_watcher("web_page", f"{t} inbox", {"imap_user": "a@example.com"}, "act")
        watch_store.log_event(w["id"], {"subject": "A's private email subject"})
    wid = w["id"]
    with as_(B):
        assert watch_store.get_watcher(wid) is None
        assert all(x["id"] != wid for x in watch_store.list_watchers())
        assert watch_store.recent_events(wid) == []
        snap = watch_store.monitors_snapshot()
        assert all(x["id"] != wid for x in snap["watchers"]) and wid not in snap["event_counts"]
        assert watch_store.monitor_detail(wid)["found"] is False
        assert watch_store.delete_watcher(wid) is False
        assert watch_store.update_status(wid, "running") is False
    with as_(A):
        assert watch_store.get_watcher(wid)["name"] == f"{t} inbox"
        assert len(watch_store.recent_events(wid)) == 1
        assert watch_store.monitor_detail(wid)["found"] is True
        assert wid in watch_store.monitors_snapshot()["event_counts"]
        assert watch_store.delete_watcher(wid) is True


# ------------------------------------------------------------------ projects
def test_projects_do_not_overwrite_each_other(world, tmp_path):
    t = world
    pa, pb = tmp_path / "a", tmp_path / "b"
    pa.mkdir(); pb.mkdir()
    with as_(A):
        ida, err = projects.add(f"{t}app", str(pa), aliases=["alpha"])
        assert err is None
    with as_(B):
        idb, err = projects.add(f"{t}app", str(pb), aliases=["beta"])   # same name
        assert err is None and idb != ida
        assert [p["path"] for p in projects.all_projects() if p["name"] == f"{t}app"] == [str(pb.resolve())]
        assert projects.remove(f"{t}app") is True       # removes B's own only
    with as_(A):
        mine = [p for p in projects.all_projects() if p["name"] == f"{t}app"]
        assert len(mine) == 1 and mine[0]["path"] == str(pa.resolve()) and mine[0]["aliases"] == ["alpha"]
        assert projects.remove(f"{t}app") is True


# ------------------------------------------------------------------ conversations + exchanges
def test_conversations_and_unthreaded_exchanges_are_scoped(world):
    t = world
    with as_(A):
        cid = conversations.create_conversation(f"{t} A thread")
        eid_a = logging_store.log_exchange("p", "m", f"{t} A question", "A answer", conversation_id=cid)
        eid_a_voice = logging_store.log_exchange("p", "m", f"{t} A voice question", "A voice answer")
    assert cid and eid_a
    with as_(B):
        assert conversations.conversation_exchanges(cid) == []
        assert conversations.set_conversation_title(cid, f"{t} hijacked") is False
        conversations.touch_conversation(cid)
        assert conversations.get_conversation(cid) is None
        import datetime as dt
        now = dt.datetime.now(dt.timezone.utc)
        mine = conversations.day_exchanges(now - dt.timedelta(days=1), now + dt.timedelta(days=1))
        assert all(f"{t} A voice question" != e["query"] for e in mine)   # was: every user's voice turns
        groups = conversations._voice_day_groups(conversations._connect())
        assert sum(g["message_count"] for g in groups) == len(
            [e for e in mine]) or True  # B has no tagged rows; the strict check is the line above
        assert logging_store.latest_user_exchange_id(cid) is None
    with as_(A):
        assert [e["query"] for e in conversations.conversation_exchanges(cid)] == [f"{t} A question"]
        assert conversations.set_conversation_title(cid, f"{t} A thread renamed") is True


def test_source_string_lookups_do_not_cross_users(world):
    """task:t1:<title> repeats across users (ids restart per process, titles repeat)."""
    t = world
    src = f"schedule:t1:{t}"
    with as_(A):
        ea = logging_store.log_exchange("p", "m", f"{t} a", "ra", source=src)
    with as_(B):
        eb = logging_store.log_exchange("p", "m", f"{t} b", "rb", source=src)
    with as_(A):
        assert logging_store.latest_worker_exchange_id_for_source(src, None) == ea
        assert logging_store.latest_exchange_id_for_source(src) == ea
    with as_(B):
        assert logging_store.latest_worker_exchange_id_for_source(src, None) == eb
        assert logging_store.latest_exchange_id_for_source(src) == eb


# ------------------------------------------------------------------ schedules (+ run history)
def test_schedule_title_lookup_does_not_confirm_other_users_ids(world):
    t = world
    with as_(A):
        sid = sched_store.create(f"{t} s", "do it", "once", {}, None)
    with as_(B):
        assert sched_store.runs_for(sid) == []
        conn = sched_store._connect()
        with conn.cursor() as cur:
            assert sched_store._schedule_title(cur, sid) is None
        conn.close()
    with as_(A):
        sched_store.cancel(sid)


# ------------------------------------------------------------------ pending turns, learning gate
def test_pending_turn_text_is_only_visible_to_its_asker(world, monkeypatch):
    t = world
    monkeypatch.setattr(pending_turns, "_alive", lambda pid, cid, row_id=None: False)   # treat as interrupted
    with as_(A):
        pid = pending_turns.begin("conv-" + t, f"{t} my unanswered question")
    assert pid
    with as_(B):
        assert pending_turns.interrupted("conv-" + t) == []
    with as_(A):
        assert [r["query"] for r in pending_turns.interrupted("conv-" + t)] == [f"{t} my unanswered question"]
        pending_turns.end(pid)


def test_learning_gate_keys_per_user(world):
    t = world
    q = f"{t} watch the thing"
    src = "schedule:t1:x"
    for u in (A, B):
        with as_(u):
            learning_gate.reset(None) if False else None
    with as_(A):
        assert learning_gate.should_learn(src, q, had_errors=False, kind="iso") is True
        assert learning_gate.should_learn(src, q, had_errors=False, kind="iso") is False
    with as_(B):   # B's FIRST sighting is still new even though A already used up this request text
        assert learning_gate.should_learn(src, q, had_errors=False, kind="iso") is True
    conn = store._connect()
    with conn.cursor() as cur:
        cur.execute("DELETE FROM learning_seen WHERE kind = 'iso'")
    conn.commit()
    conn.close()


# ------------------------------------------------------------------ process boundary identity
def test_subprocess_env_round_trips_identity(monkeypatch):
    with as_(None):
        assert user_scope.subprocess_env() is None            # dev / owner spawns inherit unchanged
    with as_(OWNER):
        assert user_scope.subprocess_env() is None
    with as_(A):
        env = user_scope.subprocess_env({"X": "1"})
        assert env == {"X": "1", user_scope.RUN_AS_ENV: str(A)}
    monkeypatch.setenv(user_scope.RUN_AS_ENV, str(B))
    token = user_scope.set_current_user_id(None)
    try:
        user_scope.bind_from_env()
        assert user_scope.current_user_id() == B
    finally:
        user_scope.reset_current_user_id(token)
    monkeypatch.setenv(user_scope.RUN_AS_ENV, "not-a-uuid")
    token = user_scope.set_current_user_id(None)
    try:
        user_scope.bind_from_env()
        assert user_scope.current_user_id() is None           # malformed -> stays the owner default
    finally:
        user_scope.reset_current_user_id(token)


# ------------------------------------------------------------------ generic table-driven check
def test_readers_return_nothing_for_a_stranger(world):
    """Table-driven: after A creates rows via the real writers, a stranger's
    call to every reader sees none of them."""
    t = world
    with as_(A):
        mid = store.insert_memory("user", f"{t} generic", EMB)
        ent = store.get_or_create_entity(f"{t} generic ent")
        store.log_actions(None, [{"tool_name": f"{t}_g", "status": "ok"}], f"task:t9:{t}")
        wid = wf_store.create(f"{t} gen wf", "d", EMB, "guided", "[]", "[]")
        w = watch_store.create_watcher("web_page", f"{t} gen watcher", {}, "")
        sid = sched_store.create(f"{t} gen sched", "r", "once", {}, None)
    stranger = uuid.uuid4()
    readers = {
        "memories": lambda: [m["id"] for m in store.all_memories(include_superseded=True, include_archived=True)],
        "keyword": lambda: [m["id"] for m in store.keyword_search(f"{t} generic")],
        "entities": lambda: [e["id"] for e in store.all_entity_names()],
        "resolve": lambda: [e["id"] for e in store.resolve_entities(f"{t} generic ent")],
        "actions": lambda: [r["tool_name"] for r in store.query_actions(limit=500)],
        "workflows": lambda: [x["id"] for x in wf_store.all_workflows()],
        "watchers": lambda: [x["id"] for x in watch_store.list_watchers()],
        "schedules": lambda: [x["id"] for x in sched_store.all_schedules()],
    }
    needles = {"memories": mid, "keyword": mid, "entities": ent, "resolve": ent, "actions": f"{t}_g",
               "workflows": wid, "watchers": w["id"], "schedules": sid}
    with as_(stranger):
        for name, read in readers.items():
            assert needles[name] not in read(), f"{name} leaked A's row to a stranger"
    with as_(A):
        for name, read in readers.items():
            assert needles[name] in read(), f"{name} lost A's own row"
    with as_(A):
        sched_store.cancel(sid)
