"""The activity log in plain words (orchestrator/plain_log.py) and its
`summary` column in command_log."""

from __future__ import annotations

from orchestrator import command_log
from orchestrator.plain_log import summarize


def test_connected_app_actions_read_as_sentences():
    s = summarize("composio_multi_execute_tool", {"tools": [{"tool_slug": "GMAIL_SEND_EMAIL"}]})
    assert s == "Gmail: sent an email"
    s = summarize("composio_multi_execute_tool", {"tools": [{"tool_slug": "SLACK_LIST_CHANNELS"}]})
    assert s == "Slack: looked up channels"
    s = summarize("composio_multi_execute_tool", {"tools": [
        {"tool_slug": "NOTION_CREATE_PAGE"}, {"tool_slug": "NOTION_DELETE_PAGE"}]})
    assert s == "Notion: created a page; Notion: deleted a page"


def test_everyday_tools():
    assert summarize("web_search", {"query": "weather in Pune"}) == "Searched the web for “weather in Pune”"
    assert summarize("browser_navigate", {"url": "https://mail.google.com/x"}) == "Opened mail.google.com in her browser"
    assert summarize("run_shell", {"command": "ls"}, scope="device", device_name="Harsh's Mac") == "Ran a command on Harsh's Mac"
    assert summarize("run_shell", {"command": "ls"}, scope="server") == "Ran a command on the server"
    assert summarize("read_file", {"path": "/Users/h/notes/todo.md"}) == "Read a file: todo.md"
    assert summarize("cursor_agent", {"workspace": "/Users/h/Projects/agent"}) == "Worked on code in agent"
    assert summarize("web_api_call", {"url": "https://api.x.io/v", "method": "POST"}) == "Made a change on api.x.io directly"
    assert summarize("start_task", {"title": "Check the inbox"}) == "Started a background task: Check the inbox"
    assert summarize("remember", {"content": "x"}) == "Remembered something about you"


def test_unknown_tool_still_gets_a_sentence_and_failures_read_as_failures():
    assert summarize("some_new_tool", {}) == "Used some new tool"
    assert summarize("web_search", {"query": "x"}, status="error") == "Searched the web for “x” — it didn't work"
    assert summarize("run_shell", {}, status="refused").startswith("Stopped before it ran: ran a command")


def test_no_tool_name_or_argument_leaks_into_the_plain_line():
    s = summarize("composio_multi_execute_tool",
                  {"tools": [{"tool_slug": "GMAIL_SEND_EMAIL", "arguments": {"to": "leo@x.com", "body": "secret"}}]})
    assert "GMAIL_SEND_EMAIL" not in s and "secret" not in s and "composio" not in s


def test_command_log_stores_and_returns_the_summary():
    command_log.record(scope=command_log.SCOPE_SERVER, tool="web_search", status="ok",
                       args_preview="query=x", summary="Searched the web for “x”")
    rows = command_log.tail(command_log.SCOPE_SERVER)
    mine = [r for r in rows if r.get("summary") == "Searched the web for “x”"]
    assert mine and mine[-1]["tool"] == "web_search"
