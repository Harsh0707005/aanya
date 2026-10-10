import uuid
from orchestrator import user_scope
from orchestrator.memory import retrieval
def test_episode_lookup_runs_as_the_caller(monkeypatch):
    seen = []
    monkeypatch.setattr(retrieval, "retrieve", lambda *a, **k: [])
    monkeypatch.setattr(retrieval, "embed", lambda q: [0.1] * 8)
    monkeypatch.setattr(retrieval, "relevant_episodes", lambda *a, **k: seen.append(user_scope.current_user_id()) or [])
    uid = uuid.uuid4()
    with user_scope.acting_as(uid):
        retrieval.relevant_memories("what did we do")
    assert seen == [uid]
