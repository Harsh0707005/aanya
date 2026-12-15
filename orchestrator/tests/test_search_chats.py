"""Something planned in one chat can be found from another, by its owner only."""
import os
import uuid

import pytest

from orchestrator import user_scope
from orchestrator.logging_store import log_exchange
from orchestrator.memory import store
from orchestrator.tools import memory_self

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")


def test_past_chats_are_found_by_their_owner_only(monkeypatch):
    monkeypatch.setattr(memory_self.retrieval, "retrieve", lambda *a, **k: [])
    me, other = uuid.uuid4(), uuid.uuid4()
    try:
        with user_scope.acting_as(me):
            log_exchange("t", "t", "plan a birthday party for my daughter Zorvika, 27 december", "A jungle safari theme works well for Zorvika's party.")
            log_exchange("t", "t", "what is 2+2", "4")
            out = memory_self._search_memory("when is Zorvika's birthday and what did we plan")
            assert "27 december" in out and "jungle safari" in out and "2+2" not in out
        with user_scope.acting_as(other):
            assert "Zorvika" not in memory_self._search_memory("Zorvika birthday")
            assert store.search_exchanges("a !! ' | & ()") == []
    finally:
        conn = store._connect()
        with conn.cursor() as cur:
            cur.execute("DELETE FROM exchanges WHERE user_id IN (%s, %s)", (me, other))
        conn.commit(); conn.close()
