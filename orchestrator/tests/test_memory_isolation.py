"""Cross-user isolation for the memory / context layer.

Proves the entity-graph leak that let a non-owner account pull another user's
memories into their prompt via ``entity_neighborhood``, and that exchange /
assembled-context reads honour ``user_scope`` the same way ``all_memories``
already did.

Style mirrors ``test_auth.py`` (store-level scoping with
``user_scope.set_current_user_id`` against a real DB) and
``test_memory_retrieval.py`` (unique probe markers + teardown, fake
embeddings for the assembled-context path).
"""

from __future__ import annotations

import hashlib
import os
import uuid

import pytest

from orchestrator import user_scope
from orchestrator.memory import retrieval, store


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


_FAKE_DIM = 1536


def _stable_bucket(word: str, n: int) -> int:
    return int(hashlib.md5(word.encode()).hexdigest(), 16) % n


def _fake_embed(text):
    if not text:
        return None
    words = text.lower().split()
    vec = [0.0] * _FAKE_DIM
    for w in words:
        vec[_stable_bucket(w, _FAKE_DIM)] += 1.0
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / norm for v in vec]


@pytest.fixture
def fake_embed(monkeypatch):
    monkeypatch.setattr(retrieval, "embed", _fake_embed)
    return _fake_embed


def _cleanup(memory_ids=(), entity_ids=(), exchange_ids=()):
    import psycopg

    dsn = os.environ["DATABASE_URL"]
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        with conn.cursor() as cur:
            if memory_ids:
                cur.execute(
                    "DELETE FROM memory_entities WHERE memory_id = ANY(%s)",
                    (list(memory_ids),),
                )
                cur.execute("DELETE FROM memories WHERE id = ANY(%s)", (list(memory_ids),))
            if entity_ids:
                cur.execute(
                    "DELETE FROM entity_aliases WHERE entity_id = ANY(%s)",
                    (list(entity_ids),),
                )
                cur.execute(
                    "DELETE FROM relations WHERE from_entity_id = ANY(%s) "
                    "OR to_entity_id = ANY(%s)",
                    (list(entity_ids), list(entity_ids)),
                )
                cur.execute("DELETE FROM entities WHERE id = ANY(%s)", (list(entity_ids),))
            if exchange_ids:
                cur.execute("DELETE FROM exchanges WHERE id = ANY(%s)", (list(exchange_ids),))
        conn.commit()


@requires_db
def test_entity_neighborhood_does_not_leak_another_users_memories():
    """The production leak: all_memories() was scoped, but entity_neighborhood
    force-included every memory linked to a resolvable entity regardless of
    user_id."""
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    marker = f"ISOL-ENT-{uuid.uuid4().hex[:10]}"
    entity_name = f"Project{uuid.uuid4().hex[:8]}"
    memory_ids: list[int] = []
    entity_ids: list[int] = []

    try:
        with user_scope.acting_as(user_a):
            mid = store.insert_memory(
                "project",
                f"{marker} {entity_name} uses postgres",
                _fake_embed(f"{marker} {entity_name}"),
            )
            assert mid is not None
            memory_ids.append(mid)
            eid = store.get_or_create_entity(entity_name)
            assert eid is not None
            entity_ids.append(eid)
            store.link_memory_entity(mid, eid)
            store.update_entity_summary(eid, f"{marker} summary for {entity_name}")

        with user_scope.acting_as(user_b):
            assert all(marker not in (m.get("content") or "") for m in store.all_memories())
            assert store.keyword_search(marker) == []
            assert store.resolve_entities(f"tell me about {entity_name}") == []
            # Even if B somehow held A's entity id, the neighborhood must
            # return zero of A's memories.
            _ids, neigh = store.entity_neighborhood(entity_ids)
            assert all(marker not in (m.get("content") or "") for m in neigh)
            assert all(m["id"] not in memory_ids for m in neigh)
    finally:
        _cleanup(memory_ids=memory_ids, entity_ids=entity_ids)


@requires_db
def test_recent_work_and_exchanges_do_not_leak_across_users():
    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    marker_a = f"ISOL-EX-A-{uuid.uuid4().hex[:10]}"
    exchange_ids: list[int] = []

    import psycopg

    from orchestrator import logging_store

    try:
        with user_scope.acting_as(user_a):
            eid = logging_store.log_exchange(
                "test", "test-model", marker_a, "answer for A"
            )
            assert eid is not None
            exchange_ids.append(eid)

        with user_scope.acting_as(user_b):
            work = store.recent_work(limit=50, within_hours=24)
            assert all(marker_a not in (w.get("query") or "") for w in work)
            recent = store.recent_exchanges(limit=50, within_minutes=24 * 60)
            assert all(marker_a not in (r.get("query") or "") for r in recent)
            assert store.get_exchange(exchange_ids[0]) is None

        with user_scope.acting_as(user_a):
            recent_a = store.recent_exchanges(limit=50, within_minutes=24 * 60)
            assert any(marker_a in (r.get("query") or "") for r in recent_a)
            assert store.get_exchange(exchange_ids[0]) is not None
    finally:
        _cleanup(exchange_ids=exchange_ids)


@requires_db
def test_assembled_context_isolates_owner_memories_from_other_user(fake_embed):
    """Owner memory linked to an entity named in the query must appear for
    the owner and NEVER for a different user — including via the entity-graph
    path that retrieve() force-includes."""
    marker = f"ISOL-CTX-{uuid.uuid4().hex[:10]}"
    entity_name = f"AcmeWidget{uuid.uuid4().hex[:6]}"
    memory_ids: list[int] = []
    entity_ids: list[int] = []
    other = uuid.uuid4()

    try:
        # Default context = owner.
        mid = store.insert_memory(
            "project",
            f"{marker} {entity_name} is the payment integration",
            _fake_embed(f"{marker} {entity_name} payment integration"),
        )
        assert mid is not None
        memory_ids.append(mid)
        eid = store.get_or_create_entity(entity_name)
        assert eid is not None
        entity_ids.append(eid)
        store.link_memory_entity(mid, eid)
        store.update_entity_summary(eid, f"{marker} entity summary")

        query = f"how's the {entity_name} thing going"

        owner_block = retrieval.relevant_memories(query)
        assert marker in owner_block

        with user_scope.acting_as(other):
            other_block = retrieval.relevant_memories(query)
            assert marker not in other_block
            hits = retrieval.retrieve(query, top_k=20)
            assert all(marker not in (h.get("content") or "") for h in hits)
            assert all(h["id"] != mid for h in hits)
    finally:
        _cleanup(memory_ids=memory_ids, entity_ids=entity_ids)


@requires_db
def test_gather_preflight_pool_isolates_owner_content(fake_embed):
    """The measured live-box leak: a non-owner bound on the calling thread
    still got the owner's memories/work when those lookups ran inside the
    preflight ThreadPoolExecutor (pool threads start with an empty
    contextvar). ``_gather_preflight`` must copy the caller's context into
    every submission so the pool path matches a direct in-thread call.
    """
    from orchestrator.core import _gather_preflight
    from orchestrator import logging_store

    marker = f"ISOL-POOL-{uuid.uuid4().hex[:10]}"
    entity_name = f"PoolWidget{uuid.uuid4().hex[:6]}"
    work_marker = f"ISOL-POOL-WORK-{uuid.uuid4().hex[:10]}"
    memory_ids: list[int] = []
    entity_ids: list[int] = []
    exchange_ids: list[int] = []
    other = uuid.uuid4()

    try:
        mid = store.insert_memory(
            "project",
            f"{marker} {entity_name} is the payment integration",
            _fake_embed(f"{marker} {entity_name} payment integration"),
        )
        assert mid is not None
        memory_ids.append(mid)
        eid = store.get_or_create_entity(entity_name)
        assert eid is not None
        entity_ids.append(eid)
        store.link_memory_entity(mid, eid)
        store.update_entity_summary(eid, f"{marker} entity summary")

        xid = logging_store.log_exchange(
            "test", "test-model", work_marker, "answer for owner"
        )
        assert xid is not None
        exchange_ids.append(xid)

        query = f"how's the {entity_name} thing going"

        # Unbound (= owner default): pool path must still surface owner content.
        (
            _turns,
            owner_memory,
            _wf,
            _lessons,
            _projects,
            owner_work,
            _saved,
            _site,
            _app,
            _global,
            _knowledge,
        ) = _gather_preflight(query, tool_names=[])
        assert marker in owner_memory
        assert work_marker in owner_work

        # Non-owner on the calling thread: pool path must see NONE of it.
        with user_scope.acting_as(other):
            (
                _turns,
                other_memory,
                _wf,
                _lessons,
                _projects,
                other_work,
                _saved,
                _site,
                _app,
                _global,
                _knowledge,
            ) = _gather_preflight(query, tool_names=[])
            assert marker not in other_memory
            assert work_marker not in other_work
    finally:
        _cleanup(
            memory_ids=memory_ids,
            entity_ids=entity_ids,
            exchange_ids=exchange_ids,
        )


@requires_db
def test_gather_preflight_propagates_user_id_into_pool_workers(fake_embed, monkeypatch):
    """Inside a preflight pool worker, ``current_user_id()`` must equal the
    id bound by the caller — proof the ContextVar actually crossed the
    thread boundary (not just that the SQL happened to filter somehow).
    """
    from orchestrator.core import _gather_preflight
    from orchestrator.memory import history, retrieval as retrieval_mod
    from orchestrator import app_memory, projects, site_memory
    from orchestrator.workflows import retrieval as saved_workflows

    seen: list[uuid.UUID | None] = []
    other = uuid.uuid4()

    def _capture_memories(query, max_tokens=None):
        seen.append(user_scope.current_user_id())
        return ""

    monkeypatch.setattr(retrieval_mod, "relevant_memories", _capture_memories)
    monkeypatch.setattr(retrieval_mod, "learned_workflows", lambda: "")
    monkeypatch.setattr(retrieval_mod, "tool_lessons", lambda _names: "")
    monkeypatch.setattr(history, "recent_turns", lambda: [])
    monkeypatch.setattr(history, "recent_work", lambda: "")
    monkeypatch.setattr(projects, "prompt_block", lambda: "")
    monkeypatch.setattr(saved_workflows, "relevant_workflows", lambda _q: "")
    monkeypatch.setattr(site_memory, "maps_for_query", lambda _q: "")
    monkeypatch.setattr(app_memory, "maps_for_query", lambda _q: "")

    with user_scope.acting_as(other):
        assert user_scope.current_user_id() == other
        _gather_preflight("anything", tool_names=[])

    assert seen, "relevant_memories was never called from the pool"
    assert seen[0] == other
    assert all(uid == other for uid in seen)


# ---------------------------------------------------------------------
# Background-task surface (list_tasks / GET /tasks) — the live production
# leak: a non-owner asked "what am I working on" and list_tasks surfaced
# another user's research task title via the unscoped registry + store.
# ---------------------------------------------------------------------


@requires_db
def test_list_tasks_does_not_leak_another_users_titles():
    """A second user's list_tasks output must contain none of the first
    user's task titles — neither from the live registry nor from the
    durable recent_tasks shadow."""
    from orchestrator.tasks import runner
    from orchestrator.tasks import store as tasks_store
    from orchestrator.tools.list_tasks import _list_tasks

    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    marker_a = f"ISOL-TASK-A-{uuid.uuid4().hex[:8]}"
    marker_b = f"ISOL-TASK-B-{uuid.uuid4().hex[:8]}"
    # Fake pid so teardown can't touch real task history.
    fake_pid = 9_880_000 + (os.getpid() % 10_000)
    other_pid = fake_pid + 1

    reg = runner.registry()
    saved = dict(reg._tasks)
    reg._tasks.clear()
    row_ids: list[int] = []
    try:
        with user_scope.acting_as(user_a):
            ta = reg.create(title=marker_a, request="do a")
            ta.user_id = user_a
            rid = tasks_store.upsert(
                pid=other_pid,
                local_id="tx-a",
                source=f"task:tx-a:{marker_a}",
                title=marker_a,
                request="do a",
                status=tasks_store.INTERRUPTED,
            )
            assert rid is not None
            row_ids.append(rid)

        with user_scope.acting_as(user_b):
            tb = reg.create(title=marker_b, request="do b")
            tb.user_id = user_b
            out = _list_tasks()
            assert marker_a not in out
            assert marker_b in out
            # B's own durable row — proves the scoped read still returns
            # the caller's rows while excluding A's.
            rid_b = tasks_store.upsert(
                pid=other_pid + 1,
                local_id="tx-b",
                source=f"task:tx-b:{marker_b}",
                title=marker_b,
                request="do b",
                status="done",
            )
            assert rid_b is not None
            row_ids.append(rid_b)
            recent_b = tasks_store.recent_tasks(limit=50)
            assert any(r["id"] == rid_b for r in recent_b)
            assert all(r["id"] != rid for r in recent_b)
            assert all(marker_a not in (r.get("title") or "") for r in recent_b)

        with user_scope.acting_as(user_a):
            out = _list_tasks()
            assert marker_a in out
            assert marker_b not in out
    finally:
        reg._tasks.clear()
        reg._tasks.update(saved)
        if row_ids:
            import psycopg

            with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5) as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM tasks WHERE id = ANY(%s)", (row_ids,))
                conn.commit()


@requires_db
def test_http_tasks_endpoint_404_for_other_users_task_owner_keeps_own():
    """GET /tasks/{id} for another user's task must 404 (not merely hide
    from the list). The owner (unbound / master-token semantics) still
    fetches their own NULL-scoped tasks exactly as today."""
    from fastapi import HTTPException

    from orchestrator import server
    from orchestrator.tasks import runner

    user_a = uuid.uuid4()
    user_b = uuid.uuid4()
    marker = f"ISOL-HTTP-TASK-{uuid.uuid4().hex[:8]}"
    owner_marker = f"ISOL-HTTP-OWNER-{uuid.uuid4().hex[:8]}"

    reg = runner.registry()
    saved = dict(reg._tasks)
    reg._tasks.clear()
    try:
        with user_scope.acting_as(user_a):
            ta = reg.create(title=marker, request="r")
            ta.user_id = user_a

        # Legacy/CLI shape: unbound creator → user_id None (owner scope).
        owner_t = reg.create(title=owner_marker, request="r")
        owner_t.user_id = None

        with user_scope.acting_as(user_b):
            with pytest.raises(HTTPException) as ei:
                server.get_task(ta.id)
            assert ei.value.status_code == 404
            with pytest.raises(HTTPException) as ei2:
                server.get_task(owner_t.id)
            assert ei2.value.status_code == 404
            listed = server.list_tasks()
            titles = {t.get("title") for t in listed["tasks"]}
            assert marker not in titles
            assert owner_marker not in titles
            with pytest.raises(HTTPException) as ei3:
                server.cancel_task(ta.id)
            assert ei3.value.status_code == 404

        # Unbound = owner default: own NULL-scoped task still works.
        assert user_scope.current_user_id() is None
        got = server.get_task(owner_t.id)
        assert got["id"] == owner_t.id
        assert got["title"] == owner_marker
        owner_list = server.list_tasks()
        assert any(t["id"] == owner_t.id for t in owner_list["tasks"])

        # Owner scope does not include another account's stamped rows.
        with pytest.raises(HTTPException) as ei4:
            server.get_task(ta.id)
        assert ei4.value.status_code == 404

        with user_scope.acting_as(user_a):
            got_a = server.get_task(ta.id)
            assert got_a["title"] == marker
    finally:
        reg._tasks.clear()
        reg._tasks.update(saved)
