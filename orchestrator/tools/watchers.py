"""aanya-facing control tool for the watcher daemon (orchestrator/watchers/).

The daemon is a SEPARATE always-on process bound to 127.0.0.1 — this tool
never runs a watcher itself, it just talks HTTP to that process: start it
if it's not up, create/list/stop/remove watchers, see recent events. When a
watcher fires, the daemon dispatches the event straight to aanya's own
background-task runner (source_kind='watcher') — the exact same worker pool
schedule_task/manage_projects/etc. already use — so aanya handles it
autonomously with the full tool set, no special-casing anywhere else in the
agent loop.

Kept as a separate process (not a thread inside aanya-voice/aanya-chat/
aanya-server) because watchers like Gmail IMAP IDLE and the browser DOM
observer need to keep running even when no interactive aanya session is
open — same reasoning `aanya-scheduler` already exists for as its own
process. This tool module itself stays deliberately light (just `requests`
+ `subprocess`) — it never imports orchestrator.watchers, so the main aanya
process never pays for that package's heavier imports (core/tasks, a live
browser connection, an IMAP connection); only the daemon subprocess does.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import requests

from .base import Tool
from .registry import register

_LOG_PATH = Path.home() / ".aanya" / "watcher_daemon.log"

_VALID_ACTIONS = frozenset(
    {
        "daemon_status",
        "daemon_start",
        "list_types",
        "create",
        "start",
        "stop",
        "remove",
        "list",
        "status",
        "recent_events",
    }
)


def _port() -> int:
    return int(os.environ.get("AANYA_WATCHER_PORT", "8791"))


def _base_url() -> str:
    return f"http://127.0.0.1:{_port()}"


def _daemon_alive(timeout: float = 1.5) -> bool:
    try:
        r = requests.get(f"{_base_url()}/health", timeout=timeout)
        return r.status_code == 200
    except requests.RequestException:
        return False


def _start_daemon() -> "str | None":
    """Spawn the daemon as a fully detached background process — same
    detached-subprocess pattern as memory/consolidate.py's background
    consolidation. Outlives this call; logs to its own file since nothing
    interactive is watching it."""
    if _daemon_alive():
        return None
    _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(_LOG_PATH, "a") as logf:
            subprocess.Popen(
                [sys.executable, "-m", "orchestrator.watchers.daemon"],
                stdout=logf,
                stderr=logf,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
    except Exception as exc:  # noqa: BLE001
        return f"error: could not start the watcher daemon: {exc}"
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if _daemon_alive():
            return None
        time.sleep(0.5)
    return f"error: started the watcher daemon but it did not come up within 15s — check {_LOG_PATH}"


def _request(method: str, path: str, json_body: dict | None = None, params: dict | None = None) -> dict:
    try:
        r = requests.request(method, f"{_base_url()}{path}", json=json_body, params=params, timeout=30)
    except requests.RequestException as exc:
        raise RuntimeError(f"could not reach the watcher daemon: {exc}") from exc
    try:
        data = r.json()
    except ValueError:
        data = {"detail": r.text}
    if r.status_code >= 400:
        detail = data.get("detail") if isinstance(data, dict) else None
        raise RuntimeError(detail or f"HTTP {r.status_code}")
    return data


def call_daemon(method: str, path: str, *, autostart: bool = True) -> dict:
    """Call a watcher-daemon route. Those routes are thin wrappers around
    ``manager().start`` / ``stop`` / ``remove`` / ``create`` — the live
    threads exist only in the daemon process, so this is how anything else
    (the manage_watchers tool, the server) actually controls them.

    Never raises. A daemon HTTP error comes back as ``{"error": ..., "status":
    code}``; a daemon that cannot be started comes back as ``{"error": ...}``
    with no status. Success is the daemon's own JSON body (``manager().start``
    includes ``message: "already running"`` when the watcher is already up).
    """
    if autostart and not _daemon_alive():
        err = _start_daemon()
        if err:
            return {"error": err}
    try:
        r = requests.request(method, f"{_base_url()}{path}", timeout=30)
    except requests.RequestException as exc:
        return {"error": f"could not reach the watcher daemon: {exc}"}
    try:
        data = r.json()
    except ValueError:
        data = {"detail": r.text}
    if not isinstance(data, dict):
        data = {"detail": data}
    if r.status_code >= 400:
        detail = data.get("detail")
        if not isinstance(detail, str):
            detail = f"HTTP {r.status_code}"
        return {"error": detail, "status": r.status_code}
    return data


def _manage_watchers(
    action: str,
    watcher_type: str | None = None,
    name: str | None = None,
    config: dict | None = None,
    instructions: str | None = None,
    watcher_id=None,
    limit: int = 20,
) -> str:
    act = (action or "").strip().lower()
    if act not in _VALID_ACTIONS:
        return f"error: unknown action '{action}'. Valid actions: {', '.join(sorted(_VALID_ACTIONS))}"

    if act == "daemon_status":
        if _daemon_alive():
            data = _request("GET", "/health")
            return f"Watcher daemon is up. {data.get('watchers', 0)} watcher(s) known."
        return "The watcher daemon is not running. Use action='daemon_start' to start it."

    if act == "daemon_start":
        err = _start_daemon()
        return err or "Watcher daemon is up (any watchers previously left 'running' auto-resumed)."

    # Every action below needs the daemon up — start it automatically rather
    # than making the caller do two steps.
    if not _daemon_alive():
        err = _start_daemon()
        if err:
            return err

    try:
        if act == "list_types":
            data = _request("GET", "/types")
            types = data.get("types", [])
            if not types:
                return "No watcher types registered."
            lines = []
            for t in types:
                req = ", ".join(t.get("config_schema", {}).get("required", [])) or "(none)"
                lines.append(f"- {t['name']}: {t.get('description', '')} [required config: {req}]")
            return "Available watcher types:\n" + "\n".join(lines)

        if act == "create":
            if not (watcher_type or "").strip() or not (name or "").strip():
                return "error: watcher_type and name are required for action='create'"
            data = _request(
                "POST",
                "/watchers",
                json_body={
                    "type": watcher_type,
                    "name": name,
                    "config": config or {},
                    "instructions": instructions or "",
                },
            )
            w = data.get("watcher", {})
            return (
                f"Created and started watcher #{w.get('id')} '{w.get('name')}' (type {w.get('type')}). "
                "It runs in the background and I'll act on it automatically whenever it fires."
            )

        if act in ("start", "stop", "remove", "status", "recent_events"):
            if watcher_id is None:
                return f"error: watcher_id is required for action='{act}'"
            try:
                wid = int(watcher_id)
            except (TypeError, ValueError):
                return "error: watcher_id must be a number — see action='list'"
            if act == "start":
                _request("POST", f"/watchers/{wid}/start")
                return f"Started watcher #{wid}."
            if act == "stop":
                _request("POST", f"/watchers/{wid}/stop")
                return f"Stopped watcher #{wid} (its config is kept — start it again any time)."
            if act == "remove":
                _request("DELETE", f"/watchers/{wid}")
                return f"Removed watcher #{wid} permanently."
            if act == "status":
                data = _request("GET", f"/watchers/{wid}")
                return json.dumps(data, default=str)
            if act == "recent_events":
                data = _request("GET", f"/watchers/{wid}/events", params={"limit": limit})
                events = data.get("events", [])
                if not events:
                    return f"No events yet for watcher #{wid}."
                return "\n".join(
                    f"- {e.get('created_at')}: {json.dumps(e.get('payload'), default=str)}" for e in events
                )

        if act == "list":
            data = _request("GET", "/watchers")
            watchers = data.get("watchers", [])
            if not watchers:
                return "No watchers set up yet."
            lines = []
            for w in watchers:
                state = "running" if w.get("alive") else w.get("status", "stopped")
                line = f"#{w['id']} '{w['name']}' (type {w['type']}, {state})"
                if w.get("last_event_at"):
                    line += f" — last event {w['last_event_at']}"
                if w.get("last_error"):
                    line += f" — error: {w['last_error']}"
                lines.append(line)
            return "\n".join(lines)
    except RuntimeError as exc:
        return f"error: {exc}"

    return f"error: action '{act}' not implemented"


register(
    Tool(
        name="manage_watchers",
        description=(
            "Set up and manage EVENT-DRIVEN watchers that run in a separate always-on "
            "background daemon and notify aanya the MOMENT something happens — true push, "
            "not a scheduled poll (never use schedule_task for this). Use it when the user "
            "says things like 'watch this website for me', 'tell me the moment a new email "
            "arrives', 'let me know when I get a DM on X/Twitter', 'tell me when this page "
            "changes/this element appears' — anything phrased as 'watch/monitor X and tell "
            "me when Y happens'. When a watcher fires, aanya handles the event autonomously "
            "in the background (reads/summarizes the mail, reacts to the DM, looks at what "
            "changed) following the 'instructions' given at creation time, or a sensible "
            "default if none were given.\n\n"
            "Actions: 'list_types' (see available watcher types and what config each needs "
            "— call this first if unsure what fields a type takes), 'create' (needs "
            "watcher_type, name, config; optional instructions), 'list' (all watchers + "
            "status), 'status' (one watcher's detail, needs watcher_id), 'stop'/'start' "
            "(pause/resume without losing config, needs watcher_id), 'remove' (delete "
            "permanently, needs watcher_id), 'recent_events' (needs watcher_id), "
            "'daemon_status'/'daemon_start' (the daemon auto-starts itself on any action "
            "that needs it, so these are rarely needed directly).\n\n"
            "Built-in watcher types (call list_types for the live/full list — new types can "
            "be added as plugins without changing this tool): 'gmail_imap' (push "
            "notification the instant new mail arrives — config: account_name, optional "
            "folder; needs IMAP enabled on the Gmail account and a one-time browser sign-in "
            "aanya opens itself), 'browser_dom' (watches a page in aanya's own automation "
            "browser for DOM changes — config: url, container_selector, optional "
            "item_selector; pass config={'preset': 'x_dm'} for a ready-made X/Twitter DM "
            "watcher), 'web_page' (lightweight periodic fetch + text-diff for a URL, no "
            "browser needed — config: url, optional interval_seconds/keyword)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": sorted(_VALID_ACTIONS),
                    "description": "Which operation to perform.",
                },
                "watcher_type": {
                    "type": "string",
                    "description": "For action='create': the watcher type name, e.g. 'gmail_imap', 'browser_dom', 'web_page'. See list_types.",
                },
                "name": {
                    "type": "string",
                    "description": "For action='create': a short human label, e.g. \"boss's emails\" or 'X DMs'.",
                },
                "config": {
                    "type": "object",
                    "description": "For action='create': type-specific config object. See list_types for each type's fields.",
                    "additionalProperties": True,
                },
                "instructions": {
                    "type": "string",
                    "description": "For action='create': what aanya should do when this watcher fires, e.g. \"summarize the email and tell me if it's urgent\" or 'draft a friendly reply for me to approve'. Optional — a sensible default is used if omitted.",
                },
                "watcher_id": {
                    "type": "integer",
                    "description": "The #id of the watcher to act on (start/stop/remove/status/recent_events) — see action='list'.",
                },
                "limit": {
                    "type": "integer",
                    "description": "For action='recent_events': how many recent events to show, default 20.",
                },
            },
            "required": ["action"],
        },
        handler=_manage_watchers,
        # Create/start/stop/remove mutate the daemon's shared watcher set;
        # serializing avoids racing two calls that both decide the daemon
        # needs starting, or that touch the same watcher_id concurrently.
        parallel_safe=False,
    )
)
