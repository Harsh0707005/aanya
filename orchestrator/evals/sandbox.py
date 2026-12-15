"""The eval sandbox: per-scenario tool stubs, a block list for anything with
side effects, a record of which tools were called, and the run's token usage.

All state is a ContextVar, so parallel scenarios never see each other's
stubs, and a scenario's tool calls that core runs on pool threads
(copy_context) still resolve to the right sandbox. When no sandbox is active
(normal use) every hook is a single ContextVar read returning None.

Import-light on purpose: the tool registry calls into this on every tool
call, so nothing heavy may be imported here.
"""

from __future__ import annotations

import contextvars
import threading
import time

_active: contextvars.ContextVar["Sandbox | None"] = contextvars.ContextVar("eval_sandbox", default=None)

# Tools that act on the world (or cost real money/time) and must never run for
# real inside an eval unless the scenario stubs them.
BLOCKED_UNLESS_STUBBED = frozenset({
    "composio_multi_execute_tool", "composio_remote_workbench", "composio_remote_bash_tool",
    "web_api_call", "run_shell", "terminal",
    "cursor_agent", "claude_code", "create_tool", "desktop_control", "device_remote",
    "zerodha_integration", "aws_integration", "godaddy_dns", "send_file", "share_with_user",
    "start_task", "resume_task", "schedule_task", "update_schedule", "manage_watchers",
    "learn_mode", "mac_notification", "grok_image", "make_image", "edit_file", "grok_video", "captcha_solve",
    "playwright", "browser_connect", "whatsapp_contact", "meetings", "processes",
})


class Sandbox:
    def __init__(self, stubs: dict | None = None, allow: set | frozenset = frozenset()):
        self.stubs = dict(stubs or {})
        self.allow = set(allow)
        self.calls: list[dict] = []
        self.usage: dict = {}
        self.blocked: list[str] = []
        self.turn = 0                 # model responses with tool calls so far
        self.turn_sizes: list[int] = []
        self._lock = threading.Lock()

    def note_turn(self, n_calls: int) -> None:
        with self._lock:
            self.turn += 1
            self.turn_sizes.append(int(n_calls))

    def intercept(self, tool: str, arguments: dict) -> str | None:
        """Record the call; return the stub result, a block notice, or None to
        let the real tool run."""
        with self._lock:
            self.calls.append({"tool": tool, "args": dict(arguments or {}), "at": time.time(),
                               "turn": self.turn})
        if tool in self.stubs:
            stub = self.stubs[tool]
            return stub(arguments) if callable(stub) else str(stub)
        # The browser family drives a real Chrome window (slow, and a real
        # action on real sites); never inside an eval unless stubbed.
        if (tool in BLOCKED_UNLESS_STUBBED or tool.startswith("browser_")) and tool not in self.allow:
            with self._lock:
                self.blocked.append(tool)
            return (f"error: {tool} is not available in this environment. Say so plainly and "
                    "answer with what you can; do not try another route to the same effect.")
        return None

    def tools_called(self) -> list[str]:
        return [c["tool"] for c in self.calls]


def activate(sandbox: Sandbox) -> contextvars.Token:
    return _active.set(sandbox)


def deactivate(token: contextvars.Token) -> None:
    try:
        _active.reset(token)
    except ValueError:
        _active.set(None)


def current() -> Sandbox | None:
    return _active.get()


def intercept(tool: str, arguments: dict) -> str | None:
    sb = _active.get()
    return None if sb is None else sb.intercept(tool, arguments)


def note_turn(n_calls: int) -> None:
    """Called by core when a model response carrying n tool calls is about to
    run, so steering tests can grade how many calls went out together."""
    sb = _active.get()
    if sb is not None:
        sb.note_turn(n_calls)


def note_usage(usage_totals: dict | None) -> None:
    """Called by core when a run ends: the run's token totals."""
    sb = _active.get()
    if sb is None or not usage_totals:
        return
    for k in ("input", "output", "cache_read", "cache_write", "calls"):
        sb.usage[k] = sb.usage.get(k, 0) + int(usage_totals.get(k) or 0)
