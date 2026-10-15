"""Cursor / Claude Code run only after the person allowed them once, on a card."""

import threading
import time

import pytest

from orchestrator import agent_permissions, user_input
from orchestrator.memory import scratchpad
from orchestrator.tools import registry

_REAL_ROUTED = registry._execute_routed


def _wipe():
    for mod, table in ((user_input, "input_requests"), (agent_permissions, "agent_permissions")):
        conn = mod._connect()
        if conn is not None:
            with conn.cursor() as cur:
                cur.execute(f"DELETE FROM {table}")
            conn.commit()
            conn.close()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    user_input._MEMORY.clear()
    user_input._WAITERS.clear()
    _wipe()
    ran = []
    # The step after both guards: record instead of starting a real agent.
    monkeypatch.setattr(registry, "_execute_routed", lambda name, args, ce, info: ran.append(name) or "agent ran")
    yield ran
    _wipe()


def test_main_reply_shows_a_card_and_answer_allows(_clean):
    ran = _clean
    scratchpad.set_current("run:fg")
    out = registry.execute("cursor_agent", {"prompt": "add a dark mode toggle", "workspace": "/tmp"})
    assert out.startswith("refused") and "card" in out and not ran
    card = user_input.pending()[0]
    p = card["payload"] if isinstance(card["payload"], dict) else __import__("json").loads(card["payload"])
    assert p["app"] == {"name": "Cursor", "logo": "cursor"} and p["grant"] == "cursor_agent"
    assert [o["label"] for o in p["options"]] == ["Allow", "Not now"]
    user_input.answer(card["id"], ["Allow"], "")
    assert agent_permissions.status("cursor_agent") is True
    assert registry.execute("cursor_agent", {"prompt": "x", "workspace": "/tmp"}) == "agent ran"
    assert agent_permissions.status("claude_code") is False  # each agent is asked on its own


def test_worker_waits_on_the_card_then_runs(_clean):
    ran = _clean
    box = {}

    def work():
        scratchpad.set_current("task:t42:fix login")
        box["out"] = registry.execute("claude_code", {"prompt": "fix the login bug"}, threading.Event())

    th = threading.Thread(target=work, daemon=True)
    th.start()
    for _ in range(60):
        rows = user_input.pending()
        if rows:
            break
        time.sleep(0.05)
    assert rows and rows[0]["waiting"]
    user_input.answer(rows[0]["id"], ["Allow"], "")
    th.join(5)
    assert box["out"] == "agent ran" and ran == ["claude_code"]


def test_not_now_blocks_and_nothing_is_saved(_clean):
    ran = _clean
    box = {}

    def work():
        scratchpad.set_current("task:t43:x")
        box["out"] = registry.execute("cursor_agent", {"prompt": "x"}, threading.Event())

    th = threading.Thread(target=work, daemon=True)
    th.start()
    for _ in range(60):
        rows = user_input.pending()
        if rows:
            break
        time.sleep(0.05)
    user_input.answer(rows[0]["id"], ["Not now"], "")
    th.join(5)
    assert box["out"].startswith("refused") and not ran
    assert agent_permissions.status("cursor_agent") is False


def test_model_cannot_grant_itself_permission(_clean, monkeypatch):
    monkeypatch.setattr(registry, "_execute_routed", _REAL_ROUTED)  # the real parameter check
    scratchpad.set_current("run:sneaky")
    out = registry.execute("ask_user", {"question": "ok?", "kind": "approval", "grant": "cursor_agent"})
    assert out.startswith("error") and "grant" in out
    assert agent_permissions.status("cursor_agent") is False


def test_revoke_asks_again(_clean):
    agent_permissions.grant("cursor_agent")
    assert registry.execute("cursor_agent", {"prompt": "x"}) == "agent ran"
    agent_permissions.revoke("cursor_agent")
    scratchpad.set_current("run:again")
    assert registry.execute("cursor_agent", {"prompt": "x"}).startswith("refused")


def test_switch_off_with_env(monkeypatch, _clean):
    monkeypatch.setenv("AANYA_AGENT_PERMISSION", "0")
    assert registry.execute("cursor_agent", {"prompt": "x"}) == "agent ran"


def test_connector_endpoints(monkeypatch):
    import importlib

    from fastapi.testclient import TestClient

    monkeypatch.setenv("AANYA_API_TOKEN", "unit-test-token")
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    c = TestClient(srv.app)
    h = {"Authorization": "Bearer unit-test-token"}
    got = c.get("/connectors/agents", headers=h).json()["agents"]
    assert {a["agent"]: a["allowed"] for a in got} == {"cursor_agent": False, "claude_code": False}
    got = c.post("/connectors/agents/claude_code/allow", headers=h).json()["agents"]
    assert {a["agent"]: a["allowed"] for a in got}["claude_code"] is True
    got = c.post("/connectors/agents/claude_code/revoke", headers=h).json()["agents"]
    assert {a["agent"]: a["allowed"] for a in got}["claude_code"] is False
    assert c.post("/connectors/agents/rm_rf/allow", headers=h).status_code == 404
    assert c.get("/connectors/agents").status_code == 401
