"""Memory you can see and trust: the Memory API, check-by dates, sources,
forgetting older wordings, per-user isolation, and the cleanup pass.

Runs against the scratch database. Every probe row carries a unique tag and is
deleted afterwards; users A and B are fresh UUIDs, so nothing touches the
owner's real memories.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from orchestrator import db, logging_store, memory_api as api, user_scope
from orchestrator.memory import context_budget, freshness, hygiene, provenance, store

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="DATABASE_URL not set")

A, B = uuid.uuid4(), uuid.uuid4()
EMB = [0.01] * 1536


def as_(u):
    return user_scope.acting_as(u)


def _sql(q, params=()):
    conn = db.connect()
    try:
        with conn.cursor() as cur:
            cur.execute(q, params)
            rows = cur.fetchall() if cur.description else None
        conn.commit()
        return rows
    finally:
        conn.close()


@pytest.fixture
def tag():
    t = f"zq{uuid.uuid4().hex[:10]}"
    yield t
    _sql("DELETE FROM memories WHERE content LIKE %s", (f"%{t}%",))
    _sql("DELETE FROM exchanges WHERE query LIKE %s", (f"%{t}%",))
    _sql("DELETE FROM procedures WHERE steps LIKE %s", (f"%{t}%",))
    _sql("DELETE FROM lessons WHERE lesson LIKE %s", (f"%{t}%",))
    _sql("DELETE FROM site_landmarks WHERE note LIKE %s", (f"%{t}%",))
    _sql("DELETE FROM workflows WHERE title LIKE %s", (f"%{t}%",))


def _mem(type_, text, user=A, conf=0.9):
    with as_(user):
        return store.insert_memory(type_, text, EMB, conf)


# ---------------------------------------------------------------- freshness


def test_time_sensitive_wording_gets_a_check_by_date(tag):
    ts = _mem("project", f"{tag} the migration still needs running")
    plain = _mem("project", f"{tag} the repo uses Postgres 15")
    rows = dict(_sql("SELECT id, valid_until FROM memories WHERE id = ANY(%s)", ([ts, plain],)))
    assert rows[plain] is None
    left = rows[ts] - datetime.now(timezone.utc)
    assert timedelta(days=29) < left <= timedelta(days=30)


def test_freshness_detector():
    assert freshness.is_time_sensitive("As of today the server is running")
    assert freshness.is_time_sensitive("the PR is still pending review")
    assert not freshness.is_time_sensitive("Harsh prefers short answers")


def test_recalled_facts_show_their_age():
    now = datetime.now(timezone.utc)
    block = context_budget.assemble([], [
        {"type": "user", "content": "likes tea", "confidence": 1.0, "created_at": now - timedelta(days=2)},
        {"type": "project", "content": "deploy still pending", "confidence": 0.9, "created_at": now - timedelta(days=52)},
    ], [])
    assert "- (user) likes tea" in block
    assert "(project, noted 52 days ago, may have changed) deploy still pending" in block


# ---------------------------------------------------------------- listing


def test_sections_list_the_right_kinds(tag):
    _mem("user", f"{tag} lives in Ahmedabad")
    _mem("project", f"{tag} works on Acme Reports")
    _mem("feedback", f"{tag} wants short answers")
    with as_(A):
        about = api.list_items(section="about", q=tag)
        work = api.list_items(section="work", q=tag)
        prefs = api.list_items(section="preferences", q=tag)
        summary = api.memory_summary()
    assert [i["text"] for i in about["items"]] == [f"{tag} lives in Ahmedabad"]
    assert [i["text"] for i in work["items"]] == [f"{tag} works on Acme Reports"]
    assert [i["text"] for i in prefs["items"]] == [f"{tag} wants short answers"]
    counts = {s["key"]: s["count"] for s in summary["sections"]}
    assert counts["about"] >= 1 and counts["work"] >= 1 and counts["preferences"] >= 1
    with pytest.raises(HTTPException):
        api.list_items(section="nonsense")


def test_search_escapes_wildcards(tag):
    _mem("user", f"{tag} has 100% uptime")
    with as_(A):
        assert api.list_items(section="about", q=f"{tag} has 100%")["total"] == 1
        assert api.list_items(section="about", q=f"{tag}_x")["total"] == 0


def test_outdated_facts_show_for_review_and_confirm_restores_them(tag):
    mid = _mem("project", f"{tag} build is currently broken")
    _sql("UPDATE memories SET valid_until = now() - interval '1 day' WHERE id = %s", (mid,))
    with as_(A):
        review = api.list_items(section="review", q=tag)
        assert [i["id"] for i in review["items"]] == [mid]
        assert review["items"][0]["status"] == "may_be_outdated"
        assert api.memory_summary()["needs_review"] >= 1
        item = api.confirm_item(mid)
    assert item["status"] == "current" and item["confirmed"] is True
    with as_(A):
        assert api.list_items(section="review", q=tag)["total"] == 0


# ---------------------------------------------------------------- edit / delete


def test_edit_rewrites_and_trusts_the_fact(tag, monkeypatch):
    import orchestrator.memory.embeddings as embeddings

    monkeypatch.setattr(embeddings, "embed", lambda text: EMB)
    mid = _mem("user", f"{tag} lives in Pune", conf=0.6)
    with as_(A):
        item = api.edit_item(mid, api.EditRequest(text=f"{tag} lives in Ahmedabad"))
        assert item["text"] == f"{tag} lives in Ahmedabad" and item["confirmed"] is True
        with pytest.raises(HTTPException) as e:
            api.edit_item(mid, api.EditRequest(text="   "))
    assert e.value.status_code == 400


def test_a_stated_fact_is_saved_once_and_scoped(tag, monkeypatch):
    """POST /memory/items (the desktop's first-run setup): saved as the caller's
    own `user` memory, trusted fully; the same words again do not add a second
    row; another user cannot see it; bad input is refused."""
    import orchestrator.memory.consolidate as consolidate
    import orchestrator.memory.embeddings as embeddings

    monkeypatch.setattr(embeddings, "embed", lambda text: EMB)
    monkeypatch.setattr(consolidate, "embed", lambda text: EMB)
    text = f"{tag} mainly wants help with email and calendar"
    with as_(A):
        first = api.create_item(api.CreateRequest(text=text))
        assert first["created"] is True and first["text"] == text and first["confirmed"] is True
        again = api.create_item(api.CreateRequest(text=text))
        assert again["created"] is False and again["id"] == first["id"]
        with pytest.raises(HTTPException) as e:
            api.create_item(api.CreateRequest(text="  "))
        assert e.value.status_code == 400
        with pytest.raises(HTTPException) as e:
            api.create_item(api.CreateRequest(text=f"{tag} x", type="project"))
        assert e.value.status_code == 400
    rows = _sql("SELECT user_id, type, confidence FROM memories WHERE content = %s", (text,))
    assert len(rows) == 1 and rows[0][0] == A and rows[0][1] == "user" and float(rows[0][2]) == 1.0
    with as_(B):
        assert all(i["text"] != text for i in api.list_items("about", q=tag)["items"])


def test_edit_reports_when_it_cannot_save(tag, monkeypatch):
    import orchestrator.memory.embeddings as embeddings

    monkeypatch.setattr(embeddings, "embed", lambda text: None)
    mid = _mem("user", f"{tag} x")
    with as_(A), pytest.raises(HTTPException) as e:
        api.edit_item(mid, api.EditRequest(text=f"{tag} y"))
    assert e.value.status_code == 503


def test_forgetting_also_removes_older_wordings(tag):
    old = _mem("user", f"{tag} works at Acme")
    older = _mem("user", f"{tag} works at Acme Inc")
    new = _mem("user", f"{tag} works at Globex")
    with as_(A):
        store.supersede_memory(older, old)
        store.supersede_memory(old, new)
        api.delete_item(new)
    left = _sql("SELECT id FROM memories WHERE id = ANY(%s)", ([old, older, new],))
    assert left == []


# ---------------------------------------------------------------- isolation


def test_another_user_cannot_see_edit_confirm_or_delete(tag, monkeypatch):
    import orchestrator.memory.embeddings as embeddings

    monkeypatch.setattr(embeddings, "embed", lambda text: EMB)
    mid = _mem("user", f"{tag} A's private fact", user=A)
    with as_(B):
        assert api.list_items(section="about", q=tag)["total"] == 0
        for call in (lambda: api.edit_item(mid, api.EditRequest(text=f"{tag} hijacked")),
                     lambda: api.confirm_item(mid),
                     lambda: api.delete_item(mid)):
            with pytest.raises(HTTPException) as e:
                call()
            assert e.value.status_code == 404
    row = _sql("SELECT content FROM memories WHERE id = %s", (mid,))
    assert row == [(f"{tag} A's private fact",)]


# ---------------------------------------------------------------- sources


def test_memories_saved_during_a_turn_get_its_exchange(tag):
    with as_(A):
        token = provenance.begin()
        try:
            mid = store.insert_memory("user", f"{tag} saved mid-turn", EMB, 1.0)
            ex = logging_store.log_exchange("p", "m", f"{tag} q", "r", source="task:t1:Fix the deck")
            provenance.attach(ex)
        finally:
            provenance.end(token)
        item = api.list_items(section="about", q=tag)["items"][0]
    assert item["id"] == mid
    assert item["source"]["kind"] == "task"
    assert item["source"]["label"] == "While working on: Fix the deck"


def test_memory_without_a_turn_is_labelled_unknown(tag):
    mid = _mem("user", f"{tag} from long ago")
    with as_(A):
        item = api.list_items(section="about", q=tag)["items"][0]
    assert item["id"] == mid and item["source"]["kind"] == "direct"


# ---------------------------------------------------------------- places / routines


def test_places_list_and_forget(tag):
    # In dev, maps are saved under the owner (single-user machine); the
    # production per-user path is covered by site_memory's own tests.
    with as_(user_scope.OWNER_USER_ID):
        from orchestrator import site_memory

        site_memory.add("example-zq.test", f"{tag} inbox is /mail", kind="path")
        places = api.list_places()["places"]
        mine = [p for p in places if p["name"] == "example-zq.test"]
        assert mine and mine[0]["kind"] == "site"
        assert api.forget_place(api.ForgetPlaceRequest(kind="site", name="example-zq.test", note=f"{tag} inbox is /mail"))["deleted"] == 1
        with pytest.raises(HTTPException):
            api.forget_place(api.ForgetPlaceRequest(kind="site", name="example-zq.test", note="nothing"))


def test_routine_delete_is_scoped(tag):
    with as_(A):
        from orchestrator.workflows import store as wf

        rid = wf.create(f"{tag} weekly report", "d", None, "guided", "[]", "[]")
    with as_(B), pytest.raises(HTTPException):
        api.delete_routine(rid)
    with as_(A):
        assert api.delete_routine(rid)["deleted"] is True


# ---------------------------------------------------------------- cleanup pass


def test_cleanup_sets_check_by_and_prunes_only_stale_derived_data(tag):
    stale_fact = _mem("project", f"{tag} deploy is pending")
    _sql("UPDATE memories SET valid_until = NULL, created_at = now() - interval '40 days' WHERE id = %s", (stale_fact,))
    keep_fact = _mem("project", f"{tag} uses FastAPI")
    old = datetime.now(timezone.utc) - timedelta(days=90)
    _sql("INSERT INTO procedures (steps, support_count, last_seen_at, user_id) VALUES (%s,1,%s,%s),(%s,5,%s,%s)",
         (f'["{tag}-a"]', old, A, f'["{tag}-b"]', old, A))
    _sql("INSERT INTO lessons (tool_name, lesson, support_count, last_seen_at, created_at, user_id) "
         "VALUES ('t', %s, 1, %s, %s, %s), ('t', %s, 1, now(), now(), %s)",
         (f"{tag} stale lesson", old, old, A, f"{tag} fresh lesson", A))
    with as_(A):
        dry = hygiene.run(dry_run=True)
        assert dry["check_by_set"] >= 1 and dry["procedures_pruned"] >= 1 and dry["lessons_pruned"] >= 1
        hygiene.run()
    vu = dict(_sql("SELECT id, valid_until FROM memories WHERE id = ANY(%s)", ([stale_fact, keep_fact],)))
    assert vu[keep_fact] is None
    assert vu[stale_fact] is not None and vu[stale_fact] < datetime.now(timezone.utc)
    procs = [r[0] for r in _sql("SELECT steps FROM procedures WHERE steps LIKE %s", (f"%{tag}%",))]
    assert procs == [f'["{tag}-b"]']           # well-supported one kept
    lessons = [r[0] for r in _sql("SELECT lesson FROM lessons WHERE lesson LIKE %s", (f"%{tag}%",))]
    assert lessons == [f"{tag} fresh lesson"]


def test_cleanup_never_touches_another_users_rows(tag):
    old = datetime.now(timezone.utc) - timedelta(days=90)
    _sql("INSERT INTO procedures (steps, support_count, last_seen_at, user_id) VALUES (%s,1,%s,%s)",
         (f'["{tag}-b-user"]', old, B))
    with as_(A):
        hygiene.run()
    assert _sql("SELECT count(*) FROM procedures WHERE steps LIKE %s", (f"%{tag}-b-user%",)) == [(1,)]


def test_cleanup_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("AANYA_MEMORY_HYGIENE", "0")
    assert hygiene.run() == {"check_by_set": 0, "procedures_pruned": 0, "lessons_pruned": 0}


# ---------------------------------------------------------------- HTTP


def test_memory_routes_require_sign_in(monkeypatch):
    import importlib

    from fastapi.testclient import TestClient

    monkeypatch.setenv("AANYA_API_TOKEN", "memtest-token")
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    c = TestClient(srv.app)
    assert c.get("/memory").status_code == 401
    r = c.get("/memory", headers={"Authorization": "Bearer memtest-token"})
    assert r.status_code == 200 and {s["key"] for s in r.json()["sections"]} == {"about", "work", "preferences"}


# ---------------------------------------------------------------- end to end


def test_remember_during_a_real_turn_gets_that_turns_exchange(tag, monkeypatch):
    """The path that left 519 memories without a source: the model calls the
    `remember` tool mid-turn, before the turn's exchange exists."""
    from orchestrator import core
    from orchestrator.memory import consolidate, embeddings
    from orchestrator.providers.base import Response, ToolCall

    monkeypatch.setattr(embeddings, "embed", lambda text: EMB)
    monkeypatch.setattr(consolidate, "embed", lambda text: EMB)
    # A logged turn can start background learners that call a real model.
    monkeypatch.setattr(core, "should_consolidate", lambda: False)
    monkeypatch.setattr(core, "trigger_background_consolidation", lambda: None)

    replies = [
        Response(content="", model="fake", tool_calls=[ToolCall(
            id="c1", name="remember", arguments={"content": f"{tag} prefers tea over coffee", "type": "user"})]),
        Response(content="Noted.", model="fake"),
    ]

    class Fake:
        def complete(self, messages, tools=None, system=None, **kw):
            return replies.pop(0)

    monkeypatch.setattr(core, "load_provider", lambda *a, **k: Fake())
    assert core.run(f"{tag} remember that I prefer tea") == "Noted."
    rows = _sql(
        "SELECT m.source_exchange_id, e.query FROM memories m LEFT JOIN exchanges e ON e.id = m.source_exchange_id "
        "WHERE m.content = %s", (f"{tag} prefers tea over coffee",))
    assert len(rows) == 1
    source_id, query = rows[0]
    assert source_id is not None and query == f"{tag} remember that I prefer tea"


# ---------------------------------------------------------------- the map (graph)

def _graph_fixture(tag, user=A):
    """Three connected things and one fact, all tagged."""
    with as_(user):
        ada = store.get_or_create_entity(f"Ada {tag}", "person")
        proj = store.get_or_create_entity(f"Lumen {tag}", "software project")
        tool = store.get_or_create_entity(f"Stripe {tag}", "payment service")
        lone = store.get_or_create_entity(f"Nobody {tag}", "thing")
        store.add_relation(ada, proj, "works_on")
        store.add_relation(proj, tool, "uses")
        mid = store.insert_memory("project", f"Lumen {tag} ships on Friday", EMB, 0.9)
        store.link_memory_entity(mid, proj)
    return ada, proj, tool, lone, mid


@pytest.fixture
def graph_tag(tag):
    yield tag
    _sql("DELETE FROM entities WHERE name LIKE %s", (f"%{tag}%",))


def test_graph_lists_connected_things_and_their_links(graph_tag):
    ada, proj, tool, lone, _ = _graph_fixture(graph_tag)
    with as_(A):
        g = api.memory_graph()
    by_id = {n["id"]: n for n in g["nodes"]}
    assert {ada, proj, tool} <= set(by_id)
    assert lone not in by_id, "something with no facts and no links is not on the map"
    assert by_id[ada]["kind"] == "person" and by_id[proj]["kind"] == "project" and by_id[tool]["kind"] == "tool"
    assert by_id[proj]["facts"] == 1 and by_id[proj]["links"] == 2
    pairs = {(e["source"], e["target"]): e["labels"] for e in g["edges"]}
    assert pairs[(ada, proj)] == ["works on"] and pairs[(proj, tool)] == ["uses"]
    assert g["total"] >= 4 and g["shown"] == len(g["nodes"])


def test_graph_search_shows_the_match_and_its_neighbours(graph_tag):
    ada, proj, tool, _, _ = _graph_fixture(graph_tag)
    with as_(A):
        g = api.memory_graph(q=f"Ada {graph_tag}")
    by_id = {n["id"]: n for n in g["nodes"]}
    assert by_id[ada]["match"] is True
    assert proj in by_id and by_id[proj]["match"] is False, "a direct neighbour comes along"
    assert tool not in by_id, "two steps away does not"
    with as_(A):
        assert api.memory_graph(q="100%_nothing")["nodes"] == []


def test_graph_node_has_its_facts_and_links(graph_tag):
    ada, proj, tool, _, mid = _graph_fixture(graph_tag)
    with as_(A):
        n = api.memory_graph_node(proj)
    assert n["name"] == f"Lumen {graph_tag}" and n["kind"] == "project"
    assert [f["id"] for f in n["facts"]] == [mid]
    links = {l["id"]: l for l in n["links"]}
    assert links[ada]["label"] == "works on" and links[ada]["outgoing"] is False
    assert links[tool]["label"] == "uses" and links[tool]["outgoing"] is True


def test_graph_is_private_to_its_owner(graph_tag):
    ada, proj, _, _, _ = _graph_fixture(graph_tag)
    with as_(B):
        assert all(graph_tag not in n["name"] for n in api.memory_graph()["nodes"])
        assert api.memory_graph(q=graph_tag)["nodes"] == []
        with pytest.raises(HTTPException) as e:
            api.memory_graph_node(proj)
    assert e.value.status_code == 404


def test_kinds_fold_free_text_types():
    assert api._kind("Person") == "person"
    assert api._kind("company") == "organization"
    assert api._kind("web app") == "project"
    assert api._kind("AWS service") == "tool"
    assert api._kind("city") == "place"
    assert api._kind("") == "other" and api._kind(None) == "other"


def test_graph_loads_a_piece_at_a_time(graph_tag):
    ada, proj, tool, _, _ = _graph_fixture(graph_tag)
    with as_(A):
        first = api.memory_graph(limit=5)
        assert len(first["nodes"]) <= 5
        # Opening one dot brings it and its direct neighbours, nothing else.
        opened = api.memory_graph(around=ada)
        assert {n["id"] for n in opened["nodes"]} == {ada, proj}
        # What is already on the map is not sent again, but its links are.
        grown = api.memory_graph(around=proj, have=f"{ada},{proj}")
        assert [n["id"] for n in grown["nodes"]] == [tool]
        assert [(e["source"], e["target"]) for e in grown["edges"]] == [(proj, tool)]
        with pytest.raises(HTTPException) as e:
            api.memory_graph(around=999999999)
    assert e.value.status_code == 404
    with as_(B), pytest.raises(HTTPException):
        api.memory_graph(around=ada)


def test_graph_pages_do_not_repeat(graph_tag):
    _graph_fixture(graph_tag)
    with as_(A):
        one = api.memory_graph(limit=5, offset=0)
        ids = ",".join(str(n["id"]) for n in one["nodes"])
        if one["next_offset"] is not None:
            two = api.memory_graph(limit=5, offset=one["next_offset"], have=ids)
            assert not ({n["id"] for n in one["nodes"]} & {n["id"] for n in two["nodes"]})
        else:
            assert one["more"] is False
