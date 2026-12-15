"""What she is doing this moment, in words a person would use.

Made from the same status lines the terminal prints ("→ using tool:
web_search(query=...)"), for the phone's waiting line. Nothing here names a
tool, a model, a path or a command; a line with nothing to say gives "".
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

_TOOL = re.compile(r"using tool:\s*([A-Za-z0-9_.-]+)\s*(?:\((.*)\))?\s*$", re.S)
_NOTE = re.compile(r"(?:^|[→┃\s])note:\s*(.+)$", re.S | re.I)
_URL = re.compile(r"https?://[^\s\"'<>)\\]+")

_EVERYDAY = {"weather": "Checking the weather", "air": "Checking the air quality", "flight_status": "Finding the flight", "flights": "Checking live fares", "rates": "Checking today's rates",
             "stock": "Checking the market", "crypto": "Checking the market", "news": "Going through the news", "scores": "Checking the scores", "currency": "Checking the exchange rate",
             "calculate": "Working out the numbers", "distance": "Measuring the route", "holidays": "Checking the calendar", "about": "Reading up on it", "define": "Looking up the word"}
_SAY = {
    "remember": "Making a note of that", "search_memory": "Going through what I know about you", "read_file": "Reading your file", "view_image": "Looking at the picture",
    "make_file": "Putting your file together", "make_image": "Making the picture", "edit_file": "Making the changes", "send_file": "Getting your file ready", "lookup": "Looking that up",
    "consult": "Getting a second opinion", "cursor_agent": "Building it", "claude_code": "Building it", "git_repo": "Going through your code", "schedule_task": "Setting the reminder",
    "list_schedules": "Checking your reminders", "wait_for": "Waiting for it to finish", "start_task": "Getting started", "list_tasks": "Checking on the work", "task_status": "Checking on the work",
    "workspace_shell": "Working through the details", "run_shell": "Working on your computer", "terminal": "Working on your computer", "desktop_control": "Working on your computer",
    "screen_capture": "Looking at your screen", "composio_search_tools": "Finding the right app", "composio_multi_execute_tool": "Working in your apps", "audio_transcribe": "Listening to the recording",
}
_QUIET = {"get_tool_schema", "task_note", "task_progress", "share_with_user", "update_memory", "notify_user", "site_note", "app_note", "get_ready"}


def _site(url: str) -> str:
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    if not host or host == "localhost" or re.fullmatch(r"[\d.:]+", host):
        return ""
    return host


def _arg(args: str, key: str) -> str:
    m = re.search(rf"(?:^|, ){key}=(.*?)(?=, [a-z_]+=|$)", args or "", re.S)
    return " ".join(m[1].split()) if m else ""


def _short(text: str, n: int = 60) -> str:
    text = text.strip(" \"'")
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "…"


def plain(line: str | None) -> str:
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(line or "")).strip()
    note = _NOTE.search(text)
    if note:
        said = " ".join(note[1].split())
        return "" if re.search(r"web data read by hand|asking for|tool call|\bturns?\b", said) else said
    if "↳" in text and re.search(r"cursor|claude", text, re.I):
        return "Building it"
    m = _TOOL.search(text)
    if not m:
        if re.search(r"\bthinking\b", text):
            return "Thinking it through"
        if re.search(r"\breviewing\b", text):
            return "Double-checking the result"
        return ""
    name, args = m[1], m[2] or ""
    if name in _QUIET:
        return ""
    if name == "everyday":
        return _EVERYDAY.get(_arg(args, "action"), "Looking that up")
    if name == "web_search":
        site = _site(_arg(args, "url"))
        if site:
            return f"Reading {site}"
        q = _short(_arg(args, "query"))
        return f"Searching for “{q}”" if q else "Searching the web"
    if name.startswith("browser_"):
        site = _site(_arg(args, "url"))
        return f"Opening {site}" if site else "Going through the page"
    if name in ("workspace_shell", "run_shell", "terminal", "web_api_call", "remote_shell"):
        found = _URL.search(args)
        site = _site(found[0]) if found else ""
        if site:
            return f"Reading {site}"
    return _SAY.get(name, "Working on it")
