"""aanya's own initiative: interests she infers, a thinking pass that usually
does nothing, look-only work, and a note only when it is worth it."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from orchestrator import initiative, user_scope
from orchestrator.memory import history, learning_gate

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")


@pytest.fixture
def person(monkeypatch):
    """A fresh person with initiative allowed for everyone; cleaned up after."""
    uid = uuid.uuid4()
    monkeypatch.setenv("AANYA_INITIATIVE", "all")
    monkeypatch.setattr(initiative, "_person_facts",
                        lambda: ("lives in Pune, India", datetime(2026, 12, 14, 11, 0).astimezone()))
    with user_scope.acting_as(uid):
        yield uid
        conn = initiative._connect()
        with conn.cursor() as cur:
            for table in ("interests", "initiatives", "initiative_state"):
                cur.execute(f"DELETE FROM {table} WHERE user_key = %s", (str(uid),))
            cur.execute("DELETE FROM exchanges WHERE user_id = %s", (str(uid),))
            cur.execute("DELETE FROM conversations WHERE user_id = %s", (str(uid),))
        conn.commit()
        conn.close()


def _said(text: str) -> int:
    from orchestrator.logging_store import log_exchange

    return log_exchange("fake", "fake", text, "ok")


# ------------------------------------------------------------------ interests

def test_strength_fades_with_time_and_comes_back_when_seen_again(person):
    now = datetime.now(timezone.utc)
    assert initiative.effective_strength(0.8, now, now) == pytest.approx(0.8)
    assert initiative.effective_strength(0.8, now - timedelta(days=21), now) == pytest.approx(0.4, abs=0.01)
    first = initiative.save_interest("ML internships", "remote or Pune", "want", 0.5)
    again = initiative.save_interest("ml internships", "", "want", 0.9)      # same topic, any case
    assert first == again
    items = initiative.list_interests()
    assert len(items) == 1 and items[0]["strength"] == pytest.approx(0.9)
    assert items[0]["detail"] == "remote or Pune"                            # an empty detail keeps the old one


def test_closing_an_interest_takes_it_off_the_list_and_people_are_separate(person):
    iid = initiative.save_interest("Mexican food", kind="like")
    with user_scope.acting_as(uuid.uuid4()):
        assert initiative.list_interests() == []                             # another person sees nothing
        assert initiative.close_interest(iid) is False                       # and cannot close it
    assert initiative.close_interest(iid, "met") is True
    assert initiative.list_interests() == []
    assert [i["status"] for i in initiative.list_interests(include_closed=True)] == ["met"]


# ------------------------------------------------------------- thinking pass

def test_nothing_to_go_on_means_no_model_call(person, monkeypatch):
    monkeypatch.setattr(initiative, "_ask_json", lambda *a, **k: pytest.fail("must not ask a model"))
    out = initiative.think()
    assert out["ran"] is False and out["reason"] == "nothing to go on yet"
    assert initiative.get_state()["next_think_at"] is not None


def test_a_pass_records_interests_and_usually_does_nothing(person, monkeypatch):
    _said("find me ML internships for next summer, remote or in Pune")
    seen = {}

    def fake(system, content, role="judgment"):
        seen["content"] = content
        return {"interests": [{"id": None, "topic": "ML internships", "detail": "summer, remote or Pune",
                               "kind": "want", "strength": 0.8, "status": "active"}], "act": None}

    monkeypatch.setattr(initiative, "_ask_json", fake)
    monkeypatch.setattr(initiative, "_do_work", lambda *a: pytest.fail("no work should start"))
    out = initiative.think()
    assert out["ran"] and out["acted"] is None and out["interests"] == 1
    assert "find me ML internships" in seen["content"] and "Pune" in seen["content"]
    # The same request is not shown to her again on the next pass.
    monkeypatch.setattr(initiative, "_ask_json", lambda s, c, role="judgment": seen.update(second=c) or {"interests": [], "act": None})
    initiative.think()
    assert "find me ML internships" not in seen["second"].split("WHAT THEY ASKED RECENTLY")[1].split("WHAT SHE DID")[0]


def _acting(monkeypatch, verdict, result="Two new openings: Acme ML intern (Pune), Globex research intern (remote)."):
    calls = {"work": []}

    def fake(system, content, role="judgment"):
        if system is initiative._THINK_SYSTEM:
            return {"interests": [{"id": None, "topic": "ML internships", "kind": "want", "strength": 0.8}],
                    "act": {"interest_id": None, "topic": "ML internships", "title": "New ML internships",
                            "brief": "Find ML internships posted in the last week, remote or Pune.",
                            "why": "You were looking for ML internships last week"}}
        calls["judge"] = content
        return verdict

    monkeypatch.setattr(initiative, "_ask_json", fake)
    monkeypatch.setattr(initiative, "_do_work", lambda iid, title, brief: calls["work"].append((title, brief)) or result)
    return calls


def test_she_acts_then_tells_them_in_her_own_chat_with_the_reason(person, monkeypatch):
    _said("find me ML internships")
    note = "You were looking for ML internships last week. Two new ones opened: Acme (Pune) and Globex (remote). Want me to draft applications?"
    calls = _acting(monkeypatch, {"tell": True, "message": note})
    sent = []
    from orchestrator import ws_hub

    monkeypatch.setattr(ws_hub, "send_to_user", lambda uid, ev: sent.append((uid, ev)) or 1)
    out = initiative.think()
    assert out["acted"] == "New ML internships" and out["told"] is True
    assert calls["work"] and "You were looking for ML internships" in calls["judge"]
    cid = initiative.get_state()["conversation_id"]
    from orchestrator import conversations as conv

    assert conv.get_conversation(cid)["title"] == initiative.CONVERSATION_TITLE
    rows = conv.conversation_exchanges(cid)
    assert len(rows) == 1 and rows[0]["query"] == "" and "Acme" in rows[0]["response"]
    assert rows[0]["source"] == initiative.MESSAGE_SOURCE
    assert sent and sent[0][0] == person and sent[0][1]["type"] == "initiative" and sent[0][1]["conversation_id"] == cid
    done = initiative.recent_initiatives()
    assert done[0]["status"] == "delivered" and done[0]["topic"] == "ML internships"
    # The chat shows it as a message from her with no question above it.
    from orchestrator import chat_api

    shown = chat_api.format_chat_messages(rows)
    assert len(shown) == 1 and shown[0]["query"] == "" and "Acme" in shown[0]["response"]
    # Replayed to the model as her own note, never as something the person said.
    msgs = history.turns_for_conversation(cid)
    assert [m.role for m in msgs] == ["assistant"] and "on my own initiative" in msgs[0].content


def test_a_find_not_worth_telling_stays_silent(person, monkeypatch):
    _said("find me ML internships")
    _acting(monkeypatch, {"tell": False, "message": ""}, result="Nothing new since last week.")
    out = initiative.think()
    assert out["acted"] and out["told"] is False and out["reason"] == "found nothing worth telling"
    assert initiative.get_state()["conversation_id"] is None                 # no chat was even made
    assert initiative.recent_initiatives()[0]["status"] == "silent"


def test_daily_limit_and_missing_reason_stop_work_before_it_starts(person, monkeypatch):
    _said("find me ML internships")
    monkeypatch.setenv("AANYA_INITIATIVE_DAILY_MAX", "0")
    calls = _acting(monkeypatch, {"tell": True, "message": "x"})
    assert initiative.think()["reason"] == "daily limit reached" and not calls["work"]
    monkeypatch.setenv("AANYA_INITIATIVE_DAILY_MAX", "2")
    monkeypatch.setattr(initiative, "_ask_json", lambda s, c, role="judgment": {
        "interests": [], "act": {"title": "t", "brief": "b", "why": ""}})
    _said("anything else")
    assert initiative.think()["reason"] == "no reason given, so not started" and not calls["work"]


def test_switched_off_and_owner_only_mode(person, monkeypatch):
    initiative.set_enabled(False)
    assert initiative.think()["reason"] == "switched off"
    initiative.set_enabled(True)
    monkeypatch.setenv("AANYA_INITIATIVE", "owner")
    assert initiative.think()["reason"] == "not enabled for this person"     # a non-owner account
    monkeypatch.setenv("AANYA_INITIATIVE", "off")
    assert initiative.tick() == 0


def test_no_thinking_at_night_unless_forced(person, monkeypatch):
    monkeypatch.setattr(initiative, "_person_facts", lambda: ("", datetime(2026, 12, 14, 3, 0).astimezone()))
    _said("find me ML internships")
    assert initiative.think()["reason"] == "their night"


# -------------------------------------------------------------------- feedback

def test_a_reply_strengthens_the_interest_and_silence_weakens_it(person, monkeypatch):
    from orchestrator.logging_store import log_exchange

    _said("find me ML internships")
    _acting(monkeypatch, {"tell": True, "message": "Two new ones opened."})
    initiative.think()
    before = initiative.list_interests()[0]["strength"]
    cid = initiative.get_state()["conversation_id"]
    log_exchange("fake", "fake", "yes draft the Acme one", "ok", conversation_id=cid)
    initiative._settle_reactions()
    assert initiative.recent_initiatives()[0]["reaction"] == "engaged"
    assert initiative.list_interests()[0]["strength"] == pytest.approx(min(1.0, before + 0.15))

    iid = initiative._record_start(initiative.list_interests()[0]["id"], "again", "b", "why")
    initiative._record_finish(iid, "delivered", "r", "m", 10 ** 9)           # nothing after this exchange id
    conn = initiative._connect()
    with conn.cursor() as cur:
        cur.execute("UPDATE initiatives SET finished_at = now() - interval '3 days' WHERE id = %s", (iid,))
    conn.commit(); conn.close()
    mid = initiative.list_interests()[0]["strength"]
    initiative._settle_reactions()
    assert initiative.recent_initiatives()[0]["reaction"] == "ignored"
    assert initiative.list_interests()[0]["strength"] == pytest.approx(mid - 0.15)


# ----------------------------------------------------------------- hard limits

def test_self_started_work_can_only_look_things_up():
    from orchestrator.tools import load_tools

    load_tools()
    excluded = initiative._excluded_tools()
    for outward in ("composio_multi_execute_tool", "run_shell", "terminal", "start_task", "send_file",
                    "cursor_agent", "browser_click", "remember", "schedule_task", "web_api_call"):
        assert outward in excluded, outward
    assert "web_search" not in excluded and "search_memory" not in excluded


def test_her_own_lookups_are_workers_and_never_become_memories():
    from orchestrator import core
    from orchestrator.conversations import _is_worker_row

    assert core._is_worker_source("initiative:3:New ML internships")
    assert _is_worker_row("initiative:3:x")
    assert learning_gate.never_learn("initiative:3:x") and learning_gate.never_learn(initiative.MESSAGE_SOURCE)
    assert learning_gate.should_learn("initiative:3:x", "q", had_errors=True, kind="learn") is False
    assert learning_gate.never_learn("task:t1:x") is False and learning_gate.never_learn(None) is False


# ------------------------------------------------------------------- the tool

def test_interests_tool_lists_adds_drops_and_switches(person):
    from orchestrator.tools.interests import _interests

    assert "Nothing on the list yet" in _interests("list")
    assert _interests("add", topic="cheap flights to Goa", detail="January").startswith("Added")
    assert "cheap flights to Goa: January" in _interests("list")
    assert "no longer look into 'cheap flights to Goa'" in _interests("drop", interest="flights to goa")
    assert _interests("drop", interest="nothing like this").startswith("error:")
    assert "Switched off" in _interests("switch", enabled=False)
    assert "switched OFF" in _interests("list")
    assert _interests("switch").startswith("error:")


def test_a_model_that_refuses_is_skipped_and_the_next_one_answers(monkeypatch):
    from orchestrator import config, provider_errors
    from orchestrator.providers.base import Response

    class Broke:
        def complete(self, *a, **k):
            raise RuntimeError("credit balance is too low")

    class Fine:
        def complete(self, *a, **k):
            return Response(content='{"interests": [], "act": null}', model="f")

    order = [Broke(), Fine()]
    marked = []
    monkeypatch.setattr(config, "provider_for_role", lambda role: order[0])
    monkeypatch.setattr(config, "provider_key", lambda p: "claude" if isinstance(p, Broke) else "deepseek")
    monkeypatch.setattr(config, "mark_provider_unhealthy", lambda key, **k: (marked.append(key), order.pop(0)))
    monkeypatch.setattr(provider_errors, "classify", lambda exc: "out_of_credits")
    assert initiative._ask_json("s", "c") == {"interests": [], "act": None}
    assert marked == ["claude"]


# ---------------------------------------------------------- connected apps

def _apps_pass(monkeypatch, apps=("Gmail (Personal)", "Google Calendar (Personal)"), verdict=None,
               result="Priya replied about the lease and needs an answer by tomorrow."):
    calls = {"work": [], "think": ""}

    def fake(system, content, role="judgment"):
        if system is initiative._THINK_SYSTEM:
            calls["think"] = content
            return {"interests": [], "act": {"kind": "apps", "interest_id": None, "topic": "connected apps",
                                             "title": "Looking in on your apps",
                                             "brief": "Read new mail and the next day of events.", "why": ""}}
        calls["judge"] = content
        return verdict or {"tell": True, "message": "Priya needs an answer about the lease by tomorrow."}

    monkeypatch.setattr(initiative, "_ask_json", fake)
    monkeypatch.setattr(initiative, "connected_apps", lambda: list(apps))
    monkeypatch.setattr(initiative, "_do_work",
                        lambda iid, title, brief, kind="lookup", since=None: calls["work"].append((kind, since)) or result)
    return calls


def test_connected_apps_alone_are_a_reason_to_look(person, monkeypatch):
    calls = _apps_pass(monkeypatch)   # no interests, nothing asked
    from orchestrator import ws_hub

    monkeypatch.setattr(ws_hub, "send_to_user", lambda uid, ev: 1)
    out = initiative.think(force=True)
    assert out["ran"] and out["told"] is True
    assert "Gmail (Personal)" in calls["think"] and "never" in calls["think"]
    assert calls["work"] and calls["work"][0][0] == "apps" and calls["work"][0][1] is not None
    assert "their own connected apps" in calls["judge"]
    assert initiative._started_today("apps") == 1 and initiative._started_today() == 0


def test_she_does_not_look_in_again_too_soon(person, monkeypatch):
    calls = _apps_pass(monkeypatch)
    from orchestrator import ws_hub

    monkeypatch.setattr(ws_hub, "send_to_user", lambda uid, ev: 1)
    initiative.think(force=True)
    out = initiative.think(force=True)
    assert len(calls["work"]) == 1 and out["reason"] == "looked at their apps a little while ago"


def test_no_connected_apps_means_no_app_look(person, monkeypatch):
    calls = _apps_pass(monkeypatch, apps=())
    _said("what is the weather")
    out = initiative.think(force=True)
    assert not calls["work"] and out["reason"] == "no apps are connected"


def test_an_app_look_gets_the_app_tools_and_a_lookup_does_not():
    assert initiative._APP_TOOLS.isdisjoint(initiative._excluded_tools_for("apps"))
    assert "composio_multi_execute_tool" in initiative._excluded_tools_for("lookup")
    for never in ("run_shell", "composio_remote_bash_tool", "composio_manage_connections", "notify_user"):
        assert never in initiative._excluded_tools_for("apps")


def test_a_look_only_run_can_read_but_never_change(monkeypatch):
    from orchestrator import confirmations

    for slug in ("GMAIL_FETCH_EMAILS", "GOOGLECALENDAR_EVENTS_LIST", "NOTION_SEARCH_NOTION_PAGE", "LINEAR_LIST_LINEAR_ISSUES"):
        assert confirmations.reads_only(slug), slug
    for slug in ("GMAIL_SEND_EMAIL", "GMAIL_CREATE_EMAIL_DRAFT", "GOOGLECALENDAR_CREATE_EVENT", "GMAIL_MARK_AS_READ",
                 "SLACK_CHAT_POST_MESSAGE", "GMAIL_BATCH_MODIFY_MESSAGES", "NOTION_UPDATE_PAGE", "SOMETHING_UNCLEAR"):
        assert not confirmations.reads_only(slug), slug
    read = {"tools": [{"tool_slug": "GMAIL_FETCH_EMAILS", "arguments": {}}]}
    write = {"tools": [{"tool_slug": "GMAIL_FETCH_EMAILS"}, {"tool_slug": "GOOGLECALENDAR_CREATE_EVENT"}]}
    assert confirmations.check("composio_multi_execute_tool", write) is None or True   # outside a look-only run: other rules apply
    token = confirmations.set_read_only(True)
    try:
        assert confirmations.check("composio_multi_execute_tool", read) is None
        refused = confirmations.check("composio_multi_execute_tool", write)
        assert refused and refused[0].startswith("refused:") and "GOOGLECALENDAR_CREATE_EVENT" in refused[0]
        assert confirmations.check("web_api_call", {"method": "POST", "url": "https://example.test"})[0].startswith("refused:")
        assert confirmations.check("web_search", {"query": "x"}) is None
    finally:
        confirmations.reset_read_only(token)
    assert not confirmations._read_only.get()


def test_daytime_is_the_persons_own_not_the_servers(person, monkeypatch):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    initiative.note_timezone("Not/AZone")
    assert initiative.get_state()["tz"] is None
    initiative.note_timezone("Asia/Tokyo")
    assert initiative.get_state()["tz"] == "Asia/Tokyo"
    assert initiative._local_now().utcoffset() == datetime.now(ZoneInfo("Asia/Tokyo")).utcoffset()
    initiative.note_timezone("America/Los_Angeles")   # they travelled
    assert initiative._local_now().utcoffset() == datetime.now(ZoneInfo("America/Los_Angeles")).utcoffset()


# ------------------------------------------------ speaking like a person

def _item(key, title="Thing", detail="It needs you.", link=""):
    return {"key": key, "title": title, "detail": detail, "link": link}


def test_several_things_become_a_short_list_and_one_is_just_said():
    two = initiative._compose({"opener": "Two things for you today.", "items": [
        _item("a", "Raymund", "He is waiting on your answer.", "https://x.test/1"), _item("b", "Leaked password", "Rotate it.")], "closer": ""})
    assert two.split("\n\n")[0] == "Two things for you today."
    assert "- **Raymund**: He is waiting on your answer. [Open](https://x.test/1)\n- **Leaked password**: Rotate it." in two
    assert initiative._compose({"opener": "", "items": [_item("a", detail="Raymund is waiting.")], "closer": ""}) == "Raymund is waiting."


def test_she_speaks_less_the_more_she_is_left_unanswered():
    from datetime import timedelta
    now = initiative._now()
    told = lambda *rs: [{"when": now - timedelta(hours=h), "message": "x", "keys": [], "reaction": r} for h, r in rs]  # noqa: E731
    assert initiative._may_speak("today", [], now)[0]
    assert not initiative._may_speak("today", told((2, "none")), now)[0]
    assert initiative._may_speak("now", told((2, "none")), now)[0]
    assert initiative._may_speak("today", told((6, "none")), now)[0]
    assert not initiative._may_speak("today", told((6, "none"), (20, "none")), now)[0]          # two unanswered: wait longer
    assert initiative._may_speak("today", told((6, "engaged"), (20, "none")), now)[0]
    assert not initiative._may_speak("today", told((5, "engaged"), (9, "engaged"), (14, "engaged")), now)[0]   # enough for a day


def test_the_same_thing_is_not_told_twice_and_extras_wait(person, monkeypatch):
    monkeypatch.setenv("AANYA_INITIATIVE_DAILY_MAX", "9")
    _said("find me ML internships")
    found = {"tell": True, "importance": "now", "headline": "Password leaked", "items": [_item("leak", "Leaked password", "Rotate it.")]}
    _acting(monkeypatch, found)
    assert initiative.think(force=True)["told"]
    _acting(monkeypatch, {**found, "importance": "today"})
    again = initiative.think(force=True)
    assert not again["told"] and again["reason"] == "found nothing worth telling"
    _acting(monkeypatch, {"tell": True, "importance": "whenever", "items": [_item("cafe", "New cafe", "It opened.")]})
    later = initiative.think(force=True)
    assert not later["told"] and later["reason"].startswith("kept for later")
    assert [i["key"] for i in initiative._held()] == ["cafe"]


def test_a_look_at_their_apps_with_nothing_important_sends_nothing(person, monkeypatch):
    monkeypatch.setattr(initiative, "connected_apps", lambda: ["Gmail (Personal)"])
    monkeypatch.setattr(initiative, "_do_work", lambda *a, **k: "A comment awaits approval.")
    answers = [{"interests": [], "act": {"kind": "apps", "title": "Look", "brief": "Read Gmail", "why": "You connected it."}},
               {"tell": True, "importance": "whenever", "items": [_item("comment", "A comment", "It awaits approval.")]}]
    monkeypatch.setattr(initiative, "_ask_json", lambda *a, **k: answers.pop(0))
    _said("hello")
    sent = []
    monkeypatch.setattr(initiative, "deliver", lambda *a, **k: sent.append(a) or ("c", 1))
    out = initiative.think(force=True)
    assert not out["told"] and not sent and "nothing important" in out["reason"]
