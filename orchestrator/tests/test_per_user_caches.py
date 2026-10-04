"""Process-wide caches must be keyed by user: one shared slot leaks one user's
data into another's prompt (vocabulary hints, usage weights) or makes users
evict each other (entity terms, history anchors) on a multi-user server."""
import uuid

from orchestrator import tool_selection, user_scope
from orchestrator.memory import history, store
from orchestrator.voice import vocabulary

A, B = uuid.uuid4(), uuid.uuid4()


def test_vocabulary_hint_cache_is_per_user(monkeypatch):
    vocabulary._cached.clear()
    built = {}

    def fake_build():
        uid = str(user_scope.effective_user_id())
        built[uid] = built.get(uid, 0) + 1
        return f"hints-for-{uid}"

    monkeypatch.setattr(vocabulary, "build_hint", fake_build)
    with user_scope.acting_as(A):
        a1 = vocabulary.hint()
    with user_scope.acting_as(B):
        b1 = vocabulary.hint()
    with user_scope.acting_as(A):
        a2 = vocabulary.hint()
    assert a1 == a2 == f"hints-for-{A}" and b1 == f"hints-for-{B}"
    assert built[str(A)] == 1 and built[str(B)] == 1  # A's second call was a cache hit, B never read A's


def test_tool_usage_weights_cache_is_per_user(monkeypatch):
    tool_selection.reset_cache()
    monkeypatch.setattr(store, "tool_usage_weights", lambda: {str(user_scope.effective_user_id()): 1.0})
    with user_scope.acting_as(A):
        wa = tool_selection._usage_weights()
    with user_scope.acting_as(B):
        wb = tool_selection._usage_weights()
    assert list(wa) == [str(A)] and list(wb) == [str(B)]


def test_history_anchors_do_not_collide_between_users():
    history.reset_windows()
    ex = lambda ids: [{"id": i, "query": "q", "response": "r"} for i in ids]
    with user_scope.acting_as(A):
        wa = history._stable_window("recent", ex(range(1, 11)), 4)
    with user_scope.acting_as(B):
        wb = history._stable_window("recent", ex(range(100, 111)), 4)
    with user_scope.acting_as(A):
        wa2 = history._stable_window("recent", ex(range(1, 12)), 4)
    assert [e["id"] for e in wa] == [7, 8, 9, 10]
    assert [e["id"] for e in wb] == [107, 108, 109, 110]
    assert wa2[0]["id"] == 7  # A kept ITS anchor although B used the same key in between


def test_entity_term_cache_holds_one_entry_per_user(monkeypatch):
    store._entity_terms_cache.clear()
    loads = []
    real = store._connect
    monkeypatch.setattr(store, "_connect", lambda: loads.append(1) or real())
    with user_scope.acting_as(A):
        store._entity_terms()
    with user_scope.acting_as(B):
        store._entity_terms()
    n = len(loads)
    with user_scope.acting_as(A):
        store._entity_terms()
    with user_scope.acting_as(B):
        store._entity_terms()
    assert len(loads) == n  # alternating users no longer evict each other
