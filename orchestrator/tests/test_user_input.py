"""Question cards (ask_user / user_input), shares mid-work, and messages added
while a reply is still running."""

import threading
import time

import pytest

from orchestrator import user_input, ws_hub
from orchestrator.memory import scratchpad
from orchestrator.tools import ask_user as ask_tool


def _wipe():
    conn = user_input._connect()
    if conn is not None:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM input_requests")
        conn.commit()
        conn.close()


@pytest.fixture(autouse=True)
def _no_need_check(monkeypatch):
    # The "is this question needed?" model call is tested on its own below.
    monkeypatch.setenv("AANYA_ASK_CHECK", "0")


@pytest.fixture(autouse=True)
def _clean():
    user_input._MEMORY.clear()
    user_input._WAITERS.clear()
    _wipe()
    yield
    _wipe()
    user_input._MEMORY.clear()
    user_input._WAITERS.clear()


def test_normalize_rules():
    p = user_input.normalize("Which one?", ["A", {"label": "B", "description": "the second"}, "a"])
    assert [o["label"] for o in p["options"]] == ["A", "B"]  # duplicate dropped
    a = user_input.normalize("Send it?", kind="approval")
    assert [o["label"] for o in a["options"]] == ["Approve", "Don't do it"]
    t = user_input.normalize("Your date of birth?", ["x"], kind="text")
    assert t["options"] == [] and t["allow_other"]
    with pytest.raises(ValueError):
        user_input.normalize("", ["A", "B"])
    with pytest.raises(ValueError):
        user_input.normalize("q", [str(i) for i in range(7)])
    with pytest.raises(ValueError):
        user_input.normalize("q", ["only"], allow_other=False)


def test_foreground_ask_does_not_wait_and_answer_becomes_next_message():
    scratchpad.set_current("run:abc")
    out = ask_tool._ask_user("Which account?", [{"label": "Work"}, {"label": "Personal"}])
    assert "End your turn" in out
    rows = user_input.pending()
    assert len(rows) == 1 and not rows[0]["waiting"]
    res = user_input.answer(rows[0]["id"], ["Work"], "")
    assert res["mode"] == "message" and res["message"].startswith("Work")
    assert "Which account?" in res["message"]
    assert user_input.pending() == []
    with pytest.raises(ValueError):
        user_input.answer(rows[0]["id"], ["Work"], "")


def test_worker_waits_for_the_answer():
    scratchpad.set_current("task:t9:compare plans")
    box = {}

    def run():
        scratchpad.set_current("task:t9:compare plans")
        box["out"] = ask_tool._ask_user("Which plan?", ["Pro", "Team"], cancel_event=threading.Event())

    th = threading.Thread(target=run, daemon=True)
    th.start()
    for _ in range(50):
        rows = user_input.pending()
        if rows:
            break
        time.sleep(0.05)
    assert rows and rows[0]["waiting"] and rows[0]["task_id"] == "t9"
    res = user_input.answer(rows[0]["id"], ["Team"], "and annual billing")
    th.join(3)
    assert res["mode"] == "resumed"
    assert box["out"] == "The person answered: Team (and annual billing)"


def test_worker_wait_ends_on_cancel():
    scratchpad.set_current("task:t10:x")
    cancel = threading.Event()
    box = {}
    th = threading.Thread(daemon=True, target=lambda: (scratchpad.set_current("task:t10:x"),
                                          box.setdefault("out", ask_tool._ask_user("Go?", kind="approval", cancel_event=cancel))))
    th.start()
    time.sleep(0.3)
    cancel.set()
    th.join(3)
    assert box["out"] == "(cancelled)"
    assert user_input.pending() == []


def test_answer_validation():
    scratchpad.set_current("run:v")
    ask_tool._ask_user("Pick", ["A", "B"], allow_other=False)
    rid = user_input.pending()[0]["id"]
    with pytest.raises(ValueError):
        user_input.answer(rid, ["C"], "")
    with pytest.raises(ValueError):
        user_input.answer(rid, ["A", "B"], "")
    with pytest.raises(ValueError):
        user_input.answer(rid, [], "free text not allowed")
    with pytest.raises(ValueError):
        user_input.answer(rid, [], "")
    assert user_input.answer(rid, ["B"], "")["ok"]


def test_supersede_only_closes_foreground_questions():
    from orchestrator import conversations

    scratchpad.set_current("run:s")
    tok = conversations.set_current_id("c-supersede")
    try:
        ask_tool._ask_user("Q1?", ["A", "B"])
    finally:
        conversations.reset_current_id(tok)
    assert len(user_input.pending("c-supersede")) == 1
    assert user_input.supersede("c-supersede") == 1
    assert user_input.pending("c-supersede") == []


def test_cards_only_reach_their_owner_on_ws():
    ev = {"type": "input_request", "user_id": "u1", "input": {"id": "x"}}
    mine = ws_hub.WsConnection.__new__(ws_hub.WsConnection)
    mine.user_id, mine.is_admin, mine.task_ids, mine.monitors = "u1", False, None, False
    other = ws_hub.WsConnection.__new__(ws_hub.WsConnection)
    other.user_id, other.is_admin, other.task_ids, other.monitors = "u2", True, None, False
    assert mine.wants(ev) and not other.wants(ev)


def test_share_attaches_files_now_not_again_at_the_end(tmp_path, monkeypatch):
    from orchestrator import activity, outbound_files

    img = tmp_path / "draft.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    monkeypatch.setattr(outbound_files, "outbound_dir", lambda: tmp_path / "out")
    sent = []
    monkeypatch.setattr(activity, "publish", lambda ev, task_id=None: sent.append(ev))
    outbound_files.set_current("run:share")
    scratchpad.set_current("run:share")
    out = ask_tool._share_with_user("First draft of the logo.", [str(img)])
    assert "1 file" in out
    assert sent and sent[0]["text"] == "note: First draft of the logo."
    assert sent[0]["attachments"][0]["filename"] == "draft.png"
    assert outbound_files.pending("run:share") == []


def test_interjections_are_kept_on_the_exchange():
    from orchestrator import server

    result = {}
    import orchestrator.turn_inbox as inbox

    tok = inbox.open("conv-x", None)
    inbox.post("conv-x", "also tell me about stocks", None)
    got = server._take_interjections(tok, result)
    inbox.close(tok)
    assert got == ["also tell me about stocks"]
    assert result["interjections"] == ["also tell me about stocks"]


# ── The shell guard: wiping out a personal folder needs a real approval ──

BAD = [
    "rm -rf ~/Downloads/*", "rm -rf ~/Downloads", 'rm -rf "/Users/someone/Documents"',
    "find ~/Downloads -mindepth 1 -delete",
    "osascript -e 'tell application \"Finder\" to delete every item of (POSIX file \"/Users/x/Downloads\" as alias)'",
    "osascript -e 'tell app \"Finder\" to empty trash'", "trash ~/Downloads/*", "mv ~/Desktop/* ~/.Trash/",
]
FINE = [
    "rm -rf build", "rm ~/Downloads/old.zip", "rm -rf ~/Downloads/tmp-build", 'find ~/Downloads -name "*.dmg"',
    "ls ~/Downloads", "mv ~/Downloads/a.pdf ~/Documents/", "trash ~/Downloads/report.pdf", "du -sh ~/Downloads",
]


@pytest.mark.parametrize("cmd", BAD)
def test_guard_blocks_wholesale_deletes_on_every_shell_tool(cmd):
    from orchestrator.tools.run_shell import guard_tool_call

    for name, args in (("run_shell", {"command": cmd}), ("terminal", {"action": "run", "command": cmd}),
                       ("wait_for", {"check": cmd})):
        assert (guard_tool_call(name, args) or "").startswith("refused"), (name, cmd)


@pytest.mark.parametrize("cmd", FINE)
def test_guard_leaves_ordinary_commands_alone(cmd):
    from orchestrator.tools.run_shell import guard_tool_call

    assert guard_tool_call("run_shell", {"command": cmd}) is None


def test_registry_refuses_before_any_routing(monkeypatch):
    """The guard sits in registry.execute, ahead of routing to this machine or the Mac."""
    from orchestrator.tools import registry

    monkeypatch.setattr(registry, "_execute_routed", lambda *a, **k: pytest.fail("reached execution"))
    out = registry.execute("terminal", {"action": "run", "command": "rm -rf ~/Downloads/*"})
    assert out.startswith("refused")


def test_wholesale_delete_runs_only_after_tapping_approve():
    from orchestrator import conversations
    from orchestrator.tools.run_shell import guard_tool_call

    cmd = {"command": "osascript -e 'tell app \"Finder\" to delete every item of f'"}
    tok = conversations.set_current_id("c-approve")
    try:
        assert guard_tool_call("run_shell", cmd).startswith("refused")  # nothing approved
        scratchpad.set_current("run:approve")
        ask_tool._ask_user("Move everything in Downloads to the Trash?", kind="approval")
        rid = user_input.pending("c-approve")[0]["id"]
        assert guard_tool_call("run_shell", cmd).startswith("refused")  # asked, not answered
        user_input.answer(rid, ["Don't do it"], "")
        assert guard_tool_call("run_shell", cmd).startswith("refused")  # declined
        ask_tool._ask_user("Move everything in Downloads to the Trash?", kind="approval")
        rid = user_input.pending("c-approve")[0]["id"]
        user_input.answer(rid, ["Approve"], "")
        assert guard_tool_call("run_shell", cmd) is None  # approved
    finally:
        conversations.reset_current_id(tok)
    tok = conversations.set_current_id("c-other")
    try:
        assert guard_tool_call("run_shell", cmd).startswith("refused")  # another conversation's yes doesn't count
    finally:
        conversations.reset_current_id(tok)


def test_next_reply_is_told_an_approval_was_not_given():
    from orchestrator import conversations

    tok = conversations.set_current_id("c-told")
    try:
        scratchpad.set_current("run:told")
        ask_tool._ask_user("Delete 1,467 items in Downloads?", kind="approval")
    finally:
        conversations.reset_current_id(tok)
    note = user_input.approvals_context("c-told")
    assert "NOT given" in note and "Delete 1,467 items" in note
    assert "Repeating the original request" in note


# ── Asking less ──


def test_only_one_question_waits_at_a_time():
    from orchestrator import conversations

    tok = conversations.set_current_id("c-one")
    try:
        scratchpad.set_current("run:one")
        assert ask_tool._ask_user("Which city?", ["Pune", "Surat"]).startswith("Shown")
        assert ask_tool._ask_user("Which hotel budget?", ["Low", "High"]).startswith("Not asked")
        # An approval can still be asked (it guards an action, not a preference).
        assert ask_tool._ask_user("Book it now?", kind="approval").startswith("Shown")
    finally:
        conversations.reset_current_id(tok)


def _fake_judge(monkeypatch, reply, seen=None):
    monkeypatch.setenv("AANYA_ASK_CHECK", "1")
    from orchestrator import spoken

    class P:
        def complete(self, messages, tools=None, system=None):
            if seen is not None:
                seen.append(messages[0].content)
            if isinstance(reply, Exception):
                raise reply
            return type("R", (), {"content": reply})()

    monkeypatch.setattr(spoken, "_load_provider", lambda: P())


def test_question_settled_by_what_she_knows_is_not_shown(monkeypatch):
    seen = []
    _fake_judge(monkeypatch, '{"ask": false, "go_with": "Italian", "because": "they picked it last time"}', seen)
    scratchpad.set_current("run:judge")
    tok = user_input.set_request("plan dinner for tonight")
    try:
        out = ask_tool._ask_user("Which cuisine?", ["Indian", "Italian"])
    finally:
        user_input._REQUEST.reset(tok)
    assert out.startswith("Not asked") and "Italian (they picked it last time)" in out
    assert user_input.pending() == []
    assert "plan dinner for tonight" in seen[0] and "Which cuisine?" in seen[0]


def test_question_that_needs_them_is_shown(monkeypatch):
    _fake_judge(monkeypatch, '{"ask": true}')
    scratchpad.set_current("run:judge2")
    assert ask_tool._ask_user("Which of your two bank accounts?", ["HDFC", "ICICI"]).startswith("Shown")


def test_check_failure_still_asks(monkeypatch):
    _fake_judge(monkeypatch, RuntimeError("model down"))
    scratchpad.set_current("run:judge3")
    assert ask_tool._ask_user("Which date?", ["Mon", "Tue"]).startswith("Shown")


def test_approvals_skip_the_check(monkeypatch):
    seen = []
    _fake_judge(monkeypatch, '{"ask": false, "go_with": "yes"}', seen)
    scratchpad.set_current("run:judge4")
    assert ask_tool._ask_user("Send it now?", kind="approval").startswith("Shown")
    assert seen == []
