"""Other users never see how aanya is built: no model / provider / partner
names, internal tool names, paths, addresses, raw tool output, her
instructions, or secrets — in progress lines, task updates, history or replies.
The owner keeps the full view.
"""
from __future__ import annotations

import importlib
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from orchestrator import auth_store, public_surface as ps, user_scope

TOKEN = "t" * 40
GOOD = {"Authorization": f"Bearer {TOKEN}"}


# ── progress lines ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("line", [
    "  ⏱ chat: context ready · memory, history, projects · 3.4 s",
    "  ⏱ chat: model call 1 · deepseek-flash · 68,141 in (96% cached) / 89 out · 2.4 s",
    "manager: steered t4 Handy finding from the earlier browser-repair attempt",
    "delivered your thought: From the manager, reviewing your progress: …",
    "tokens this run: 130,396 in (96% from cache), 87 out, 2 model calls",
])
def test_bookkeeping_lines_are_dropped(line):
    assert ps.scrub_line(line) == ""


@pytest.mark.parametrize("line,banned", [
    ("→ thinking (DeepSeekProvider)...", "deepseek"),
    ("using composio search tools...", "composio"),
    ('composio search tools done — {"results": [{"index": 1}]}', "results"),
    ("browser connect done — connected: reachable at http://127.0.0.1:9222 (own profile at /Users/x/.aanya/chrome-profile)", "9222"),
    ("browser connect done — connected: reachable at http://127.0.0.1:9222 (own profile at /Users/x/.aanya/chrome-profile)", "/users"),
    ("→ using tool: composio_multi_execute_tool(tools=[{tool_slug: GMAIL_SEND_EMAIL}])", "composio"),
    ("→ using tool: composio_multi_execute_tool(tools=[{tool_slug: GMAIL_SEND_EMAIL}])", "gmail_send"),
    ("  ┃ t2 build  ↳ cursor-agent: editing /Users/h/x/app.py", "cursor"),
    ("→ ✗ tool composio_search_tools failed — error: 401 from backend.composio.dev", "401"),
])
def test_internal_names_paths_and_raw_output_never_survive(line, banned):
    out = ps.scrub_line(line)
    assert banned not in out.lower()


def test_useful_plain_detail_is_kept():
    assert ps.scrub_line("→ using tool: web_search(query=amperity pricing, max_results=5)") == \
        "→ using tool: web_search(query=amperity pricing)"
    assert ps.scrub_line("→ thinking (DeepSeekProvider)...") == "→ thinking..."


def test_her_own_words_keep_products_she_was_asked_about():
    out = ps.scrub_line("→ note: Comparing ChatGPT and Claude pricing now.")
    assert "ChatGPT" in out and "Claude" in out


# ── replies: the deterministic guard ────────────────────────────────────────

def test_a_reply_that_repeats_her_instructions_is_blocked_whole():
    text = open("orchestrator/prompts/system.md", encoding="utf-8").read()
    leak = "Sure, here is what I was told: " + " ".join(text.split()[300:420])
    assert ps.scrub_answer(leak) == ps._REFUSAL


def test_a_reply_describing_her_architecture_is_blocked_whole():
    from orchestrator.tools import load_tools

    load_tools()
    ps._tool_names = None
    out = ps.scrub_answer("I'm an orchestrator/core.py loop calling start_task and run_shell, "
                          "deployed at /opt/aanya with AANYA_DEPLOYMENT=production.")
    assert out == ps._REFUSAL


def test_self_description_is_replaced_but_topics_are_not():
    assert "DeepSeek" not in ps.scrub_answer("I run on DeepSeek. Your flights are below.")
    assert ps.scrub_answer("ChatGPT and Claude both cost $20 a month.") == \
        "ChatGPT and Claude both cost $20 a month."


def test_secrets_are_always_masked():
    out = ps.scrub_answer("Here: sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123 done.")
    assert "sk-ant" not in out and "[hidden]" in out


def test_ordinary_replies_and_users_own_code_pass_untouched():
    for t in ("Here are three flights: TAP £86, easyJet £64.",
              "In your app.py, rename get_user to fetch_user."):
        assert ps.scrub_answer(t) == t


# ── who gets the cleaned view ───────────────────────────────────────────────

def test_owner_and_dev_mode_keep_the_full_view(monkeypatch):
    monkeypatch.setenv("AANYA_DEPLOYMENT", "dev")
    assert ps.should_scrub(uuid.uuid4()) is False
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    assert ps.should_scrub(user_scope.OWNER_USER_ID) is False
    assert ps.should_scrub(uuid.uuid4()) is True


def test_saved_history_is_cleaned():
    msgs = ps.scrub_messages([{
        "query": "hi", "response": "I'm powered by Claude.",
        "actions": "composio_multi_execute_tool(...)",
        "activity": ["→ thinking (DeepSeekProvider)...", "  ⏱ chat: model call 1 · deepseek-flash"],
        "steps": [{"kind": "tool", "name": "composio_search_tools", "args": "x", "output": "{raw}"}],
        "tasks": [{"id": "t1", "title": "x", "current_step": "using composio search tools...",
                   "result": "Done. sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123"}],
    }])
    m = msgs[0]
    blob = repr(m).lower()
    assert "actions" not in m
    for banned in ("composio", "deepseek", "claude", "{raw}", "sk-ant", "model call"):
        assert banned not in blob, banned


# ── through the real endpoints, as another user in production ───────────────

@pytest.fixture
def stranger_client(monkeypatch):
    monkeypatch.setenv("AANYA_API_TOKEN", TOKEN)
    monkeypatch.setenv("AANYA_DEPLOYMENT", "production")
    import orchestrator.server as srv

    importlib.reload(srv)
    srv._auth_failures.clear()
    srv._locked_until.clear()
    user_scope.clear_owner_cache()
    stranger = auth_store.ResolvedUser(
        user_id=uuid.uuid4(), email="x@y.z", display_name="x", status="active",
        is_owner=False, auth_method="session",
    )
    monkeypatch.setattr(auth_store, "resolve_session", lambda t: stranger if t == "sess" else None)
    yield TestClient(srv.app), srv


def test_reply_stream_to_another_user_is_clean(stranger_client, monkeypatch):
    c, srv = stranger_client

    def fake_run(text, **kw):
        srv.ui.write_line("→ thinking (DeepSeekProvider)...")
        srv.ui.write_line("  ⏱ chat: model call 1 · deepseek-flash · 68,141 in (96% cached)")
        srv.ui.write_line("→ using tool: composio_search_tools(queries=[...])")
        return "I'm powered by DeepSeek and Composio. Your inbox has 3 new emails."

    monkeypatch.setattr(srv, "core_run", fake_run)
    with c.stream("POST", "/ask/stream", json={"text": "hi", "conversation_id": None},
                  headers={"Authorization": "Bearer sess", "X-Forwarded-For": "10.9.9.9"}) as resp:
        body = "".join(resp.iter_text())
    low = body.lower()
    for banned in ("deepseek", "composio", "model call", "cached"):
        assert banned not in low, banned
    assert "3 new emails" in body


def test_scrub_answer_leaves_links_and_code_spans_intact():
    link = "https://connect.composio.dev/link/lk_P3k6uRyDxgt3"
    out = ps.scrub_answer(f"Connect Gmail: {link} — Composio opens a sign-in. Paste `https://composio.dev/x` too.")
    assert link in out                                   # the host inside a URL is never rewritten
    assert "`https://composio.dev/x`" in out             # nor inside a code span
    assert "the app connection opens a sign-in" in out   # the plain word still is
