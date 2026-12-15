"""One plain-words line per tool call for the person's activity log:
what aanya did, in which app, on which machine — never a tool name or a
parameter dump. Those stay in the technical columns for Developer mode.

Best-effort and total: every tool gets SOME sentence (a generic one for a
tool this file doesn't know), so the log is never blank for a user.
"""

from __future__ import annotations

import os
from urllib.parse import urlparse

_PAST = {
    "send": "sent", "create": "created", "delete": "deleted", "update": "updated",
    "reply": "replied to", "post": "posted", "add": "added", "remove": "removed",
    "move": "moved", "archive": "archived", "star": "starred", "forward": "forwarded",
    "invite": "invited", "schedule": "scheduled", "cancel": "cancelled", "upload": "uploaded",
    "download": "downloaded", "share": "shared", "publish": "published", "pay": "paid",
    "transfer": "transferred", "place": "placed", "mark": "marked", "set": "set",
}
_READS = {"get", "list", "fetch", "search", "find", "read", "retrieve", "lookup", "check", "count"}


def _host(url) -> str:
    try:
        return urlparse(str(url or "")).netloc or ""
    except Exception:
        return ""


def _base(path) -> str:
    p = str(path or "").rstrip("/")
    return os.path.basename(p) or p or "a file"


def _app_action(slug: str) -> str:
    """GMAIL_SEND_EMAIL -> 'Gmail: sent an email'."""
    parts = [p for p in str(slug or "").upper().split("_") if p]
    if not parts:
        return "Used an app"
    app = parts[0].title()
    rest = [p.lower() for p in parts[1:]]
    if not rest:
        return f"Used {app}"
    verb = rest[0]
    obj = " ".join(rest[1:]).replace("_", " ")
    if verb in _READS:
        return f"{app}: looked up {obj or 'something'}"
    verb = _PAST.get(verb, verb + "ed" if not verb.endswith("e") else verb + "d")
    article = "an" if obj[:1] in "aeiou" else "a"
    return f"{app}: {verb} {article} {obj}" if obj else f"{app}: {verb} something"


def _composio(args: dict) -> str:
    items = [i for i in (args.get("tools") or []) if isinstance(i, dict) and i.get("tool_slug")]
    if not items:
        return "Used a connected app"
    lines = [_app_action(str(i["tool_slug"])) for i in items[:3]]
    text = "; ".join(lines)
    if len(items) > 3:
        text += f" (+{len(items) - 3} more)"
    return text


def summarize(tool: str, args: dict | None, status: str = "ok", scope: str = "server",
              device_name: str | None = None) -> str:
    """Plain-words summary of one call. ``status`` 'error'/'refused' changes
    the wording so a failed attempt never reads like a success."""
    a = args or {}
    where = device_name or ("your Mac" if scope == "device" else "the server")
    t = tool or ""
    q = str(a.get("query") or a.get("q") or "").strip()

    if t == "composio_multi_execute_tool":
        s = _composio(a)
    elif t.startswith("composio_"):
        s = {"composio_search_tools": "Looked up which app actions exist",
             "composio_get_tool_schemas": "Checked how an app action works",
             "composio_manage_connections": "Checked or set up an app connection"}.get(t, "Used a connected app")
    elif t == "web_search":
        s = f"Searched the web for “{q[:80]}”" if q else "Searched the web"
    elif t == "browser_navigate":
        s = f"Opened {_host(a.get('url')) or 'a page'} in her browser"
    elif t.startswith("browser_"):
        s = "Used a page in her browser"
    elif t in {"run_shell", "terminal"}:
        s = f"Ran a command on {where}"
    elif t == "device_remote":
        s = f"Did something on {device_name or 'your Mac'}"
    elif t == "desktop_control":
        app = a.get("app") or a.get("app_name")
        s = f"Controlled {app} on {device_name or 'your Mac'}" if app else f"Controlled an app on {device_name or 'your Mac'}"
    elif t == "read_file":
        s = f"Read a file: {_base(a.get('path'))}"
    elif t == "edit_file":
        fs = a.get("files")
        s = f"Edited a file: {_base(fs[0] if isinstance(fs, list) and fs else fs)}"
    elif t == "make_image":
        s = "Changed a picture" if a.get("images") else "Made a picture"
    elif t == "make_file":
        s = f"Made a file: {_base(a.get('path') or a.get('filename'))}"
    elif t in {"send_file", "share_with_user"}:
        s = "Sent you a file"
    elif t in {"cursor_agent", "claude_code"}:
        ws = a.get("workspace")
        s = f"Worked on code in {_base(ws)}" if ws else "Worked on code"
    elif t == "web_api_call":
        m = str(a.get("method") or "GET").upper()
        h = _host(a.get("url")) or "a site"
        s = f"Read from {h} directly" if m in {"GET", "HEAD", "OPTIONS"} else f"Made a change on {h} directly"
    elif t == "web_api_probe":
        s = "Looked at how a page talks to its server"
    elif t == "start_task":
        s = f"Started a background task: {str(a.get('title') or '')[:80]}".rstrip(": ")
    elif t == "schedule_task":
        s = f"Set up a scheduled task: {str(a.get('title') or '')[:80]}".rstrip(": ")
    elif t == "manage_watchers":
        s = "Set up or changed a monitor"
    elif t == "remember":
        s = "Remembered something about you"
    elif t == "update_memory":
        s = "Corrected a memory"
    elif t == "forget":
        s = "Forgot a memory"
    elif t in {"search_memory", "search_knowledge"}:
        s = "Looked through what she remembers"
    elif t == "save_knowledge":
        s = f"Learned a document: {str(a.get('title') or '')[:60]}".rstrip(": ")
    elif t == "zerodha_integration":
        s = f"Zerodha: {str(a.get('action') or 'checked your account').replace('_', ' ')}"
    elif t == "aws_integration":
        s = f"AWS: {str(a.get('action') or 'checked something').replace('_', ' ')}"
    elif t == "learn_mode":
        s = "Teach-mode: " + str(a.get("action") or "checked status")
    elif t == "view_image":
        s = "Looked at an image"
    elif t == "screen_capture":
        s = "Looked at your screen"
    elif t == "mac_notification":
        s = "Showed you a notification"
    elif t in {"ask_user", "send_thought", "task_note", "task_progress", "task_status", "list_tasks"}:
        s = "Checked in on its own work"
    else:
        s = "Used " + t.replace("_", " ")

    if status == "error":
        return f"{s} — it didn't work"
    if status == "refused":
        return f"Stopped before it ran: {s[0].lower() + s[1:]}"
    return s
