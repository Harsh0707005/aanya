"""Decide whether a tool call runs locally on the server, on the user's
connected Mac (via the device bridge), or is refused outright.

This is the single place that encodes the brain/hands split: when aanya's
brain runs on aanya-server (Linux), the user's own Mac is a SEPARATE machine
reachable only through the reverse-tunneled device bridge. A Mac-intended
command that silently executes on the server instead is the failure mode
this module exists to prevent — e.g. `rm -rf ~/Downloads` on the aanya-server
box would be both wrong (wiping the server's Downloads, not the user's) and
destructive. Silent server-side execution is therefore never an option for a
tool whose purpose is the user's machine: either route it over the bridge, or
refuse loudly and tell the caller NOTHING was run on the server.

Import direction: server.py may import this module; this module must NEVER
import server.py (would be a cycle). ``brain_is_remote()`` is therefore
defined here and reused by ``server.headless_excluded_tools`` so the two
signals can never drift.
"""

from __future__ import annotations

import os
import shlex
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import requests

from . import user_scope
from .device_registry import DeviceInfo, registry

if TYPE_CHECKING:
    from .tools.base import Tool

SERVER = "server"
DEVICE = "device"
EITHER = "either"

# Refusal when a Mac-only (or explicitly-forced-to-device) tool is called and
# no device is connected for this user. Tests pin this exact wording —
# including the leading "error:" so the agent treats it as a hard failure
# rather than a soft suggestion, matching this codebase's convention.
_NO_DEVICE_REFUSAL = (
    "error: this needs to run on the user's own Mac, and no device is connected "
    "for this user. The aanya desktop app is not running (or not signed in) on "
    "their Mac, so `{tool}` cannot be executed there. Nothing was run on the "
    "server instead. Ask the user to open the aanya desktop app and sign in, "
    "then retry."
)


@dataclass(frozen=True)
class Route:
    mode: str  # "local" | "device" | "refuse"
    device: object | None = None
    message: str = ""  # the refusal text (mode == "refuse")


def routing_enabled() -> bool:
    """Kill switch. Default ON; set AANYA_DEVICE_ROUTING=0/false/no/off to
    disable so every call stays local (useful for debugging a server-only
    environment without a Mac in the picture)."""
    raw = os.environ.get("AANYA_DEVICE_ROUTING", "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def brain_is_remote() -> bool:
    """True when the brain is NOT running on the user's own Mac — i.e. we are
    the aanya-server process (or anything else that has declared itself
    headless). Same signal ``server.headless_excluded_tools`` used to decide
    whether screen_capture is meaningless here: AANYA_HEADLESS override, else
    ``sys.platform != "darwin"``. Defined here (not imported from server) so
    this module stays free of a server.py cycle; server reuses THIS function.
    """
    override = os.environ.get("AANYA_HEADLESS", "").strip().lower()
    if override in {"1", "true", "yes"}:
        return True
    if override in {"0", "false", "no"}:
        return False
    return sys.platform != "darwin"


def bridge_auth_token(device: DeviceInfo | object) -> str | None:
    """Bearer token the server should send to the device's local bridge.

    Prefer the per-device secret the client registered (so two users' devices
    never share credentials); fall back to the legacy AANYA_API_TOKEN for
    older clients that never sent a bridge_secret. Shared by device_remote
    and execute_on_device so the two can never drift.
    """
    secret = (getattr(device, "bridge_secret", None) or "").strip()
    if secret:
        return secret
    legacy = os.environ.get("AANYA_API_TOKEN", "").strip()
    return legacy or None


def _uid(user_id: Any = None) -> str:
    if user_id is not None:
        return str(user_id)
    return str(user_scope.effective_user_id())


def _pick_device(live: list[DeviceInfo], arguments: dict | None) -> DeviceInfo:
    """Default to the first live device; honour an explicit `device` name/id
    in the tool arguments when present."""
    if not live:
        raise ValueError("no live devices")
    needle = ""
    if arguments:
        needle = str(arguments.get("device") or "").strip()
    if not needle:
        return live[0]
    lowered = needle.lower()
    for info in live:
        if info.device_id.lower() == lowered or info.name.lower() == lowered:
            return info
    # Unknown name — still route to the first live device rather than
    # refusing; the bridge call will either work or surface a clear error.
    # (device_remote itself does stricter matching for its own action='run'.)
    return live[0]


def plan_route(
    tool: Tool,
    where: str = "auto",
    user_id=None,
    arguments: dict | None = None,
) -> Route:
    """Decide local / device / refuse for one tool call. First match wins.

    Silent server-side execution of a Mac-intended command is the failure
    mode being prevented — see the module docstring. A refuse Route always
    carries a loud, actionable message and guarantees the handler is NEVER
    invoked. ``arguments`` is optional and only consulted to pick among
    several live devices when a `device` name/id was passed.
    """
    where = (where or "auto").strip().lower() or "auto"
    if where not in {"auto", "server", "device"}:
        where = "auto"

    # 1. Kill switch — everything local.
    if not routing_enabled():
        return Route(mode="local")

    runs_on = (getattr(tool, "runs_on", None) or SERVER).strip().lower() or SERVER

    # 2. Pure server tools stay on the server unless the caller forced device
    #    (which would then fall through to the device rules below).
    if runs_on == SERVER and where != "device":
        return Route(mode="local")

    # 3. Brain IS the Mac — nothing to route. Keeps local-mode aanya
    #    byte-identical: no bridge, no refusal, handlers run as today.
    if not brain_is_remote():
        return Route(mode="local")

    # 4. Device-bound (or either-preferred / forced-to-device).
    wants_device = (
        runs_on == DEVICE
        or (runs_on == EITHER and where != "server")
        or where == "device"
    )
    if wants_device:
        live = registry.list_live(_uid(user_id))
        if not live:
            # Forced-to-device OR Mac-only tool → loud refuse. An EITHER tool
            # with where=auto and no Mac connected falls back to local so
            # server-only operation keeps working exactly as today.
            if where == "device" or runs_on == DEVICE:
                return Route(
                    mode="refuse",
                    message=_NO_DEVICE_REFUSAL.format(tool=tool.name),
                )
            return Route(mode="local")
        if not getattr(tool, "bridgeable", False):
            # Mac capability the shell bridge cannot carry yet (screen,
            # desktop AX, local Contacts/WhatsApp/Teams DBs, …). Refuse
            # loudly — NEVER silently run it on the server.
            return Route(
                mode="refuse",
                message=(
                    f"error: `{tool.name}` must run on the user's own Mac, but it "
                    "cannot yet be reached from the server (the device bridge only "
                    "carries shell commands today). Nothing was run on the server. "
                    "Ask the user to run this from the aanya desktop app on their "
                    "Mac, or use device_remote(action='run', command=...) for a "
                    "shell equivalent if one exists."
                ),
            )
        device = _pick_device(live, arguments)
        return Route(mode="device", device=device)

    # 5. Otherwise local.
    return Route(mode="local")


def _format_bridge_result(data: dict, *, header: str) -> str:
    parts = [
        header,
        f"exit_code={data.get('exit_code')}",
        f"timed_out={bool(data.get('timed_out'))}",
    ]
    stdout = data.get("stdout") or ""
    stderr = data.get("stderr") or ""
    if stdout:
        parts.append(f"stdout:\n{stdout}")
    if stderr:
        parts.append(f"stderr:\n{stderr}")
    if not stdout and not stderr:
        parts.append("(no output)")
    return "\n".join(parts)


def _post_bridge_run(
    device: DeviceInfo,
    command: str,
    timeout: int,
    *,
    header: str,
) -> str:
    token = bridge_auth_token(device)
    if not token:
        return (
            "error: no bridge auth available — the device did not register a "
            "bridge_secret and AANYA_API_TOKEN is not set on the server"
        )
    url = f"http://127.0.0.1:{device.bridge_port}/run"
    try:
        timeout_i = int(timeout) if timeout is not None else 60
    except (TypeError, ValueError):
        timeout_i = 60
    if timeout_i < 1:
        timeout_i = 1
    http_timeout = max(timeout_i + 10, 30)
    try:
        resp = requests.post(
            url,
            json={"command": command, "timeout": timeout_i},
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            timeout=http_timeout,
        )
    except requests.RequestException as exc:
        return (
            f"error: device bridge at 127.0.0.1:{device.bridge_port} unreachable "
            f"({exc}). The client may have disconnected."
        )
    if resp.status_code == 401:
        return (
            "error: device bridge rejected the token "
            "(bridge_secret / AANYA_API_TOKEN mismatch)"
        )
    if not resp.ok:
        return f"error: device bridge returned HTTP {resp.status_code}: {(resp.text or '')[:500]}"
    try:
        data = resp.json()
    except ValueError:
        return f"error: device bridge returned non-JSON: {(resp.text or '')[:500]}"
    if not isinstance(data, dict):
        return f"error: unexpected bridge response: {data!r}"
    return _format_bridge_result(data, header=header)


def _device_header(device: DeviceInfo) -> str:
    plat = (device.platform or "").strip() or "unknown"
    return (
        f"[ran on {device.name} (your Mac, {plat}) — not on the server]"
    )


def execute_on_device(
    tool: Tool,
    arguments: dict,
    device: DeviceInfo | object,
    user_id=None,  # noqa: ARG001 — reserved for future multi-device scoping
) -> str:
    """Run a bridgeable tool on the connected device over the shell bridge.

    Only for tools marked bridgeable. A feature that cannot survive the
    bridge (run_shell with use_session=true; terminal actions other than
    'run') REFUSES loudly rather than silently degrading — the alternative
    would be pretending session cwd/env persisted across a one-shot HTTP
    call, which they cannot.
    """
    if not getattr(tool, "bridgeable", False):
        return (
            f"error: `{tool.name}` is not bridgeable — nothing was run on the "
            "server or the device."
        )
    if not isinstance(device, DeviceInfo):
        # Duck-typed for tests that pass a simple namespace; coerce carefully.
        device = device  # type: ignore[assignment]

    args = dict(arguments or {})
    header = _device_header(device)  # type: ignore[arg-type]

    if tool.name == "run_shell":
        if args.get("use_session") is True:
            return (
                "error: run_shell(use_session=true) cannot run over the device "
                "bridge — a bridge call is a fresh one-shot process, so session "
                "cwd/env cannot persist. Use device_remote(action='run', "
                "command=...) for a one-shot on the Mac, or where='server' to "
                "force the server's own session. Nothing was run."
            )
        command = (args.get("command") or "").strip()
        if not command:
            return "error: command is required"
        cwd = (args.get("cwd") or "").strip()
        if cwd:
            command = f"cd {shlex.quote(cwd)} && {command}"
        return _post_bridge_run(device, command, 60, header=header)  # type: ignore[arg-type]

    if tool.name == "terminal":
        action = (args.get("action") or "").strip().lower()
        if action != "run":
            return (
                f"error: terminal(action='{action or '?'}') cannot run over the "
                "device bridge — only action='run' with a command is executable "
                "remotely (the bridge has no persistent PTY). Use "
                "device_remote(action='run', command=...) for a one-shot on the "
                "Mac, or where='server' for the server's own terminal session. "
                "Nothing was run."
            )
        command = (args.get("command") or "").strip()
        if not command:
            return "error: 'command' is required for action='run'"
        try:
            timeout = int(args.get("timeout_seconds") or 60)
        except (TypeError, ValueError):
            timeout = 60
        return _post_bridge_run(device, command, timeout, header=header)  # type: ignore[arg-type]

    return (
        f"error: don't know how to bridge tool '{tool.name}' — nothing was run."
    )


def device_prompt_block(user_id=None) -> str:
    """Cheap in-memory block injected into the system prompt so the model
    actually USES the connected Mac. Returns "" (byte-identical to today)
    when the brain is local — no DB, no network, just a registry read.
    """
    if not brain_is_remote():
        return ""
    uid = _uid(user_id)
    live = registry.list_live(uid)
    if live:
        lines = []
        for d in live:
            plat = f", {d.platform}" if d.platform else ""
            lines.append(f"- {d.name} (id={d.device_id}{plat})")
        devices = "\n".join(lines)
        return (
            "Connected device(s) — you are running on the SERVER. The user's "
            "own Mac is a SEPARATE machine and is currently CONNECTED:\n"
            f"{devices}\n"
            "run_shell / terminal are automatically routed to that Mac while it "
            "is connected (their result is labelled `[ran on … — not on the "
            "server]`); pass where=\"server\" to force a command onto this "
            "server instead. Anything about the user's own machine — its "
            "terminal, files, apps, screen, clipboard, opening an app or URL "
            "— must go to that Mac (via the routed tools, or "
            "device_remote(action='run', command=...)); never assume it "
            "happened locally on the server. A Mac capability that is not a "
            "shell command (screen_capture, desktop_control, local "
            "WhatsApp/Teams/Contacts, mac_notification) is not reachable "
            "from here yet — say so instead of pretending."
        )
    return (
        "The user's Mac is NOT connected this turn (no aanya desktop app "
        "signed in and heartbeating). Mac-only capabilities — their screen, "
        "apps, clipboard, their local files via desktop tools — are "
        "unavailable. Tell the user that rather than silently doing the work "
        "on this server (which is a different machine and would be both wrong "
        "and, for destructive commands, dangerous)."
    )
