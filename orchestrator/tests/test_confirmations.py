"""Ask the person before anything outward or irreversible — enforced in the
tool registry (orchestrator/confirmations.py), not left to the prompt."""

from __future__ import annotations

import pytest

from orchestrator import command_log, confirmations as cf, user_scope
from orchestrator.providers.base import Response, ToolCall
from orchestrator.tools import registry

UID = str(user_scope.OWNER_USER_ID)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("AANYA_CONFIRM_ACTIONS", raising=False)
    cf._reset_for_tests()
    tok = cf.set_request(None)
    yield
    cf.reset_request(tok)
    cf._reset_for_tests()


# ---------------------------------------------------------------- classify


@pytest.mark.parametrize("slug,kind", [
    ("GMAIL_SEND_EMAIL", "send"), ("SLACK_SEND_MESSAGE", "send"), ("GMAIL_REPLY_TO_THREAD", "send"),
    ("TWITTER_CREATE_TWEET", "publish"), ("LINKEDIN_CREATE_POST", "publish"),
    ("STRIPE_CREATE_PAYMENT", "pay"), ("SHOPIFY_PLACE_ORDER", "pay"),
    ("GMAIL_DELETE_MESSAGE", "delete"), ("NOTION_DELETE_PAGE", "delete"),
])
def test_composio_outward_slugs_are_classified(slug, kind):
    hit = cf.classify("composio_multi_execute_tool", {"tools": [{"tool_slug": slug}]})
    assert hit and hit[0] == kind


@pytest.mark.parametrize("slug", ["GMAIL_FETCH_EMAILS", "SLACK_LIST_CHANNELS", "NOTION_SEARCH_PAGES",
                                  "GMAIL_GET_MESSAGE", "GOOGLECALENDAR_FIND_EVENT", "GMAIL_CREATE_DRAFT"])
def test_reads_and_drafts_are_never_gated(slug):
    assert cf.classify("composio_multi_execute_tool", {"tools": [{"tool_slug": slug}]}) is None


def test_most_serious_kind_in_a_batch_wins():
    hit = cf.classify("composio_multi_execute_tool", {"tools": [
        {"tool_slug": "GMAIL_SEND_EMAIL"}, {"tool_slug": "STRIPE_CREATE_PAYMENT"}]})
    assert hit[0] == "pay"


def test_other_outward_tools():
    assert cf.classify("web_api_call", {"url": "https://x.io/a", "method": "DELETE"})[0] == "delete"
    assert cf.classify("web_api_call", {"url": "https://x.io/a", "method": "POST"})[0] == "write"
    assert cf.classify("web_api_call", {"url": "https://x.io/a", "method": "GET"}) is None
    assert cf.classify("zerodha_integration", {"action": "place_order"})[0] == "pay"
    assert cf.classify("zerodha_integration", {"action": "get_holdings"}) is None
    assert cf.classify("aws_integration", {"action": "ec2_terminate_instances"})[0] == "delete"
    assert cf.classify("aws_integration", {"action": "ec2_list_instances"}) is None
    assert cf.classify("godaddy_dns", {"action": "delete_record"})[0] == "delete"
    assert cf.classify("read_file", {"path": "/tmp/x"}) is None


# ---------------------------------------------------------------- the gate


def _send():
    return "composio_multi_execute_tool", {"tools": [{"tool_slug": "GMAIL_SEND_EMAIL"}]}


def test_soft_send_is_held_unless_the_request_asked_for_it():
    assert cf.check(*_send()) is not None                     # nobody asked to send
    cf.set_request("send Sam the sample file")
    assert cf.check(*_send()) is None                         # the person's own words
    cf.set_request("draft a reply to Sam")                    # draft != send
    assert cf.check(*_send()) is not None


def test_hard_kinds_are_held_even_when_the_request_names_them():
    cf.set_request("pay the invoice now")
    held = cf.check("zerodha_integration", {"action": "place_order"})
    assert held and held[0].startswith("hold:") and "go-ahead" in held[0]


def test_approval_needs_a_user_turn_after_the_hold(monkeypatch):
    tool, args = _send()
    assert cf.check(tool, args) is not None                  # held, asked at T
    assert cf.check(tool, args) is not None                  # same run: still held
    cf.note_user_turn(UID, "yes, go ahead")                  # the person replied
    assert cf.check(tool, args) is None                      # allowed now
    assert cf.check(tool, args) is None                      # ...for the window (3 recipients)


def test_a_user_turn_before_the_hold_does_not_count():
    cf.note_user_turn(UID, "send it")                        # the turn that STARTED the run
    tool, args = _send()
    assert cf.check(tool, args) is not None                  # hold happens after; not approved


def test_a_no_clears_the_hold():
    tool, args = _send()
    assert cf.check(tool, args) is not None
    cf.note_user_turn(UID, "no, don't send that")
    assert cf.check(tool, args) is not None                  # still held (re-asked)


def test_approval_window_and_ask_ttl(monkeypatch):
    tool, args = _send()
    cf.check(tool, args)
    cf.note_user_turn(UID, "yes")
    monkeypatch.setattr(cf.time, "time", lambda: 1e12)       # far future
    assert cf.check(tool, args) is not None                  # window passed -> ask again


def test_kill_switch(monkeypatch):
    monkeypatch.setenv("AANYA_CONFIRM_ACTIONS", "0")
    assert cf.check("zerodha_integration", {"action": "place_order"}) is None


# ---------------------------------------------------------------- registry + log


def test_registry_holds_before_the_handler_and_logs_it(monkeypatch):
    tool = registry._REGISTRY["web_api_call"]
    calls = []
    monkeypatch.setattr(tool, "handler", lambda **kw: calls.append(kw) or "ok-deleted")
    args = {"url": "https://example.com/item/1", "method": "DELETE"}
    before = len(command_log.tail(command_log.SCOPE_SERVER))
    out = registry.execute("web_api_call", args)
    assert out.startswith("hold:") and "example.com" in out
    assert calls == []                                       # the handler never ran
    rows = command_log.tail(command_log.SCOPE_SERVER)
    asked = [r for r in rows[before - len(rows) - 1:] if r["status"] == "asked"]
    assert asked and asked[-1]["tool"] == "web_api_call"
    assert asked[-1]["summary"].startswith("Asked you first")
    # The person says yes -> the same call goes through to the handler.
    cf.note_user_turn(UID, "yes delete it")
    out2 = registry.execute("web_api_call", args)
    assert out2 == "ok-deleted" and len(calls) == 1


def test_two_turn_flow_through_core_run(monkeypatch):
    """Turn 1: the model tries to delete -> hold -> it asks. Turn 2: the person
    says yes -> the same call runs."""
    from orchestrator import core

    tool = registry._REGISTRY["web_api_call"]
    done = []
    monkeypatch.setattr(tool, "handler", lambda **kw: done.append(kw) or "ok-deleted")
    monkeypatch.setattr(core, "log_exchange", lambda **k: None)
    monkeypatch.setattr(core, "should_consolidate", lambda: False)
    monkeypatch.setattr(core, "trigger_background_consolidation", lambda: None)
    call = ToolCall(id="c", name="web_api_call",
                    arguments={"url": "https://example.com/item/1", "method": "DELETE"})
    seen = []

    class Fake:
        def complete(self, messages, tools=None, system=None, **kw):
            last = messages[-1]
            seen.append(getattr(last, "content", ""))
            if last.role == "tool":
                text = last.content or ""
                return Response(model="f", content="Shall I delete item 1 on example.com?" if text.startswith("hold:") else "Deleted it.")
            return Response(model="f", content="", tool_calls=[call])

    monkeypatch.setattr(core, "load_provider", lambda *a, **k: Fake())
    a1 = core.run("clean up the old item")                   # no delete word; hard kind anyway
    assert "Shall I delete" in a1 and done == []
    a2 = core.run("yes")                                     # the person's go-ahead
    assert a2 == "Deleted it." and len(done) == 1
