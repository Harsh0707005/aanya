"""The automatic cleanup pass on replies and on prose that leaves through a tool."""

import pytest

from orchestrator.humanise import auto
from orchestrator.tools import registry
from orchestrator.tools.base import Tool

EM, EN, RQ = "—", "–", "’"


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.delenv("AANYA_HUMANISE_OUTPUT", raising=False)


def test_reply_loses_dashes_curly_quotes_and_stock_phrases():
    src = (f"Here{RQ}s the plan {EM} we delve into the data, and it is a testament to the team. "
           f"The cost {EM} as agreed {EM} is $1,200.50.")
    out = auto.polish_reply(src)
    assert EM not in out and RQ not in out
    assert "delve" not in out and "testament" not in out
    assert "$1,200.50" in out
    assert auto.polish_reply(out) == out          # a second pass changes nothing


def test_code_links_tables_and_numbers_come_back_untouched():
    src = (f"Run this; it works.\n\n```\na {EM} b\n```\n`x {EM} y` and https://e.test/a{EM}b\n"
           f"| 1 {EM} 2 | x |\n\nPages 10{EN}20 apply.")
    out = auto.polish(src)
    assert f"a {EM} b" in out and f"`x {EM} y`" in out
    assert f"https://e.test/a{EM}b" in out and f"| 1 {EM} 2 | x |" in out
    assert "Pages 10-20 apply." in out


def test_technical_terms_are_not_swapped():
    src = "We used robust standard errors in the pivotal trial, and the result was crucial for the seamless pipe design."
    assert auto.polish(src) == src


def test_have_as_a_main_verb_is_left_alone():
    src = "Can we have a call on Thursday? I will send the notes and we do not need the full team there."
    assert auto.polish(src) == src


def test_short_labels_get_a_colon_and_line_ends_a_comma():
    assert auto.polish(f"- Step two {EM} restart the server") == "- Step two: restart the server"
    assert auto.polish(f"Thanks {EM}\nSam") == "Thanks,\nSam"


def test_bold_labels_that_open_a_paragraph_lose_the_bold_only():
    src = "**Done:** the client is live and the test user is added.\n\n- **Your part**: press Connect.\n\nThis is **important** to keep, and so is `**x:**` in code."
    out = auto.polish(src)
    assert out.startswith("Done: the client is live")
    assert "- Your part: press Connect." in out
    assert "**important**" in out and "`**x:**`" in out


def test_off_switch_and_replies_only(monkeypatch):
    src = f"One thing {EM} and it is a testament to the work of the whole team this year."
    monkeypatch.setenv("AANYA_HUMANISE_OUTPUT", "off")
    assert auto.polish_reply(src) == src
    assert auto.polish_outgoing({"body": src})["body"] == src
    monkeypatch.setenv("AANYA_HUMANISE_OUTPUT", "replies")
    assert auto.polish_reply(src) != src
    assert auto.polish_outgoing({"body": src})["body"] == src


def test_outgoing_cleans_prose_fields_only_and_keeps_the_persons_own_words():
    body = f"Hi Maya, I wanted to delve into the proposal {EM} we do not have concerns and can start on Monday."
    args = {"tools": [{"tool_slug": "GMAIL_SEND_EMAIL", "arguments": {
        "recipient_email": "maya@example.test", "subject": f"Proposal {EM} next steps", "body": body}}]}
    out = auto.polish_outgoing(args, request="send maya a note about the proposal")
    a = out["tools"][0]["arguments"]
    assert a["recipient_email"] == "maya@example.test"
    assert EM not in a["body"] and "delve" not in a["body"]
    assert a["subject"] == "Proposal: next steps"
    kept = auto.polish_outgoing({"body": body}, request="send exactly this: " + body)
    assert kept["body"] == body


def test_source_code_sent_to_a_code_host_is_never_touched():
    code = f"x = 1  # do not change this {EM} it is source code that lives in a repository file"
    args = {"tools": [{"tool_slug": "GITHUB_CREATE_OR_UPDATE_FILE_CONTENTS", "arguments": {"content": code}}]}
    assert auto.polish_outgoing(args)["tools"][0]["arguments"]["content"] == code


def test_registry_cleans_a_document_but_not_a_data_file(monkeypatch):
    seen = {}

    def fake(filename, content, path=None):
        seen[filename] = content
        return "ok"

    monkeypatch.setitem(registry._REGISTRY, "make_file", Tool(
        name="make_file", description="x",
        parameters={"type": "object", "properties": {"filename": {"type": "string"}, "content": {"type": "string"},
                                                      "path": {"type": "string"}}, "required": ["filename", "content"]},
        handler=fake))
    text = f"The launch went well {EM} it is a testament to the team and we do not expect any delays this month."
    registry.execute("make_file", {"filename": "note.md", "content": text})
    registry.execute("make_file", {"filename": "data.csv", "content": text})
    assert EM not in seen["note.md"] and "testament" not in seen["note.md"]
    assert seen["data.csv"] == text


def test_writing_rules_are_in_the_prompt_and_can_be_turned_off(monkeypatch):
    from orchestrator.system_prompt import load_stable_system_prompt

    assert "How you write." in load_stable_system_prompt()
    assert load_stable_system_prompt() == load_stable_system_prompt()      # stable: cache-safe
    monkeypatch.setenv("AANYA_WRITING_STYLE", "0")
    assert "How you write." not in load_stable_system_prompt()


def test_short_visible_text_gets_the_same_cleanup():
    from orchestrator.humanise import auto

    assert auto.polish_short("On it — checking the logs now; back in a minute…") == \
        "On it: checking the logs now. Back in a minute..."
    assert auto.polish_short("Which “models” did you mean?") == 'Which "models" did you mean?'
    kept = auto.polish_short("Run `a; b` then open https://x.y/a;b")
    assert "`a; b`" in kept and "https://x.y/a;b" in kept       # code and links untouched
    assert auto.polish_short("") == "" and auto.polish_short(None) is None
    assert auto.polish_short("Reading the file you sent.") == "Reading the file you sent."


def test_question_cards_notes_and_titles_are_cleaned(monkeypatch):
    from orchestrator.tools import ask_user

    q, h, d, opts = ask_user._polished("Send it — or wait?", "", "It’s ready; say when",
                                       [{"label": "Send — now", "description": "Goes out…"}, "Wait"])
    assert q == "Send it: or wait?" or "—" not in q
    assert "’" not in d and ";" not in d
    assert "—" not in opts[0]["label"] and "…" not in opts[0]["description"] and opts[1] == "Wait"


def test_ranges_of_numbers_amounts_and_times_stay_ranges():
    from orchestrator.humanise import auto

    out = auto.polish_reply("The month lands near **$270–280**. Nov 22–23 dipped to $5.45–6.60.")
    assert "$270-280" in out and "Nov 22-23" in out and "$5.45-6.60" in out and ". 280" not in out
    out = auto.polish_reply("Open 9am – 5pm, costs ₹500–₹700 or 10%–15%.")
    assert "9am-5pm" in out and "₹500-₹700" in out and "10%-15%" in out


def test_spans_of_days_months_and_times_stay_spans():
    from orchestrator.humanise import auto

    assert auto.polish_reply("Open Mon \u2013 Fri, 9am \u2013 5pm") == "Open Mon-Fri, 9am-5pm"
    assert "Jan-Dec 2026" in auto.polish_reply("Table for Jan \u2013 Dec 2026")


def test_a_bold_mark_with_no_partner_is_dropped():
    from orchestrator.humanise import auto

    assert auto.polish_reply("Best time: September.** Both are fine.\n\n**Yes**, go.") == "Best time: September. Both are fine.\n\n**Yes**, go."
