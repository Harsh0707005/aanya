"""Decide whether a tool call runs locally on the server, on the user's
connected Mac (via the device bridge / app link), or is refused outright.

This is the single place that encodes the brain/hands split: when aanya's
brain runs on aanya-server (Linux), the user's own Mac is a SEPARATE machine
reachable only through a connected device (legacy reverse-SSH bridge OR the
app-native outbound WebSocket link — see ``device_link.py``). A Mac-intended
command that silently executes on the server instead is the failure mode
this module exists to prevent — e.g. `rm -rf ~/Downloads` on the aanya-server
box would be both wrong (wiping the server's Downloads, not the user's) and
destructive. Silent server-side execution is therefore never an option for a
tool whose purpose is the user's machine: either route it over the device,
or refuse loudly and tell the caller NOTHING was run on the server.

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

# A coding agent on the Mac runs for minutes — same ceiling as cursor_agent/
# claude_code's _MAX_TOTAL_SECONDS. Used as the device-link call budget when a
# family="coding" tool is routed to the device and no explicit timeout is given.
_CODING_TIMEOUT_S = 3600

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

# Mac-purposed tools NO device carries yet (the Mac side has no handler for
# them), regardless of what it advertises. Surfaced in the prompt block so the
# model says so instead of pretending. Tools the Mac DOES implement
# (screen_capture, desktop_control, view_image, browser_*, …) are not listed
# here — device_prompt_block works out per-turn which of those the connected
# device(s) actually advertise, so an older app that lacks one is still
# reported as unreachable.
_NOT_YET_REACHABLE = (
    "contacts_integration",
    "whatsapp_local",
    "teams_local",
)

# Brain tool name -> the ``device_exec`` function that runs it on the Mac and
# finishes it here. THE mapping table for the brain/hands split: every Mac-
# purposed tool the app link can carry beyond a plain shell command appears
# here, and each entry says (in device_exec) which wire tools it calls and what
# is finished server-side (vision analysis, parsing, classification).
#
#   tool              wire tool(s) it calls on the Mac      finished on the brain
#   ----------------  ------------------------------------  ---------------------------
#   screen_capture    screen_capture                        vision analysis
#   view_image        view_image                            vision analysis
#   image_locate      image_locate | view_image (video)     coarse-to-fine locate + vision
#   desktop_control   local_tool(desktop_control)           — (Mac runs the action)
#   browser_connect   browser_ensure                        —
#   browser_vision    browser_mcp(screenshot) +             vision analysis
#                     browser_read_file + browser_mcp(evaluate)
#   web_api_probe     browser_mcp(network log)              parse / rank / mask
#   web_api_call      browser_cookies + http_request        classify the response
#   <any browser_*>   browser_mcp(name=<tool>)              site memory + truncation
#                     (every remaining family "browser" tool)
#
# Values are attribute names on ``device_exec`` resolved lazily so importing
# this module never imports the (heavier) executors.
DEVICE_EXECUTORS: dict[str, str] = {
    "screen_capture": "execute_screen_capture",
    "view_image": "execute_view_image",
    "image_locate": "execute_image_locate",
    "desktop_control": "execute_desktop_control",
    "browser_connect": "execute_browser_connect",
    "browser_vision": "execute_browser_vision",
    "web_api_probe": "execute_web_api_probe",
    "web_api_call": "execute_web_api_call",
    # file transfer: bytes come up / go down the link, the brain finishes the
    # call in the user's workspace (tools/device_files.py)
    "fetch_from_device": "execute_fetch_from_device",
    "save_to_device": "execute_save_to_device",
}
# Family whose remaining members (the mounted Playwright-MCP tools) all go
# through the one generic executor.
_BROWSER_MCP_FAMILY = "browser"
_BROWSER_MCP_EXECUTOR = "execute_browser_mcp_tool"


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
    # A shared production server is never "the user's own Mac", whatever the
    # host OS is (a Mac mini serving many users is still not theirs). Keyed on
    # the explicit deployment mode so platform sniffing cannot silently turn
    # server-side shell execution on for other users.
    from . import deployment

    if deployment.is_production():
        return True
    return sys.platform != "darwin"


def bridge_auth_token(device: DeviceInfo | object) -> str | None:
    """Bearer token the server should send to the device's local bridge.

    Prefer the per-device secret the client registered (so two users' devices
    never share credentials); fall back to the legacy AANYA_API_TOKEN for
    older clients that never sent a bridge_secret. Shared by device_remote
    and execute_on_device so the two can never drift. Only meaningful for
    ``transport="ssh"`` devices.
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


def _match_device(live: list[DeviceInfo], needle: str) -> DeviceInfo | None:
    """A live device by id or name: exact first, then a unique partial match
    (people say "the windows laptop", not the hostname)."""
    lowered = (needle or "").strip().lower()
    if not lowered:
        return None
    for info in live:
        if info.device_id.lower() == lowered or info.name.lower() == lowered:
            return info
    loose = [
        d for d in live
        if lowered in d.name.lower() or d.name.lower() in lowered
        or lowered in (d.platform or "").lower()
        or (lowered in {"windows", "pc"} and (d.platform or "").lower().startswith("win"))
        or (lowered in {"mac", "macbook"} and (d.platform or "").lower() == "darwin")
    ]
    return loose[0] if len(loose) == 1 else None


def _is_server_kind(device: object) -> bool:
    return (getattr(device, "kind", "") or "").strip().lower() == "server"


def _pick_device(live: list[DeviceInfo], arguments: dict | None) -> DeviceInfo:
    """Which device a call goes to when several are connected.

    A named device (`device` in the arguments) wins. Otherwise: the computer
    the request came from (origin_device), else the person's first computer.
    A machine running aanya's agent (kind "server") is never the default: it
    is used only when named."""
    if not live:
        raise ValueError("no live devices")
    needle = ""
    if arguments:
        needle = str(arguments.get("device") or "").strip()
    if needle:
        named = _match_device(live, needle)
        if named is not None:
            return named
    try:
        from . import origin_device

        origin = (origin_device.current() or "").lower()
    except Exception:
        origin = ""
    if origin:
        for info in live:
            if info.device_id.lower() == origin:
                return info
    personal = [d for d in live if not _is_server_kind(d)]
    return (personal or live)[0]


def _device_names(live: list[DeviceInfo]) -> str:
    return ", ".join(f"'{d.name}'" for d in live) or "(none)"


def device_can_carry(device: DeviceInfo | object, tool: Tool | object) -> bool:
    """Whether ``device`` can execute ``tool`` over its transport.

    - A device with a non-empty advertised ``capabilities`` list can carry
      tool T iff ``T.name`` is in that list (the app-link hello frame) OR T
      belongs to a family F (``Tool.family``) and the list contains
      ``"family:F"`` — one string covers a whole group of tools designed to be
      used together (the ~25 browser_* tools), instead of advertising each.
    - A legacy ssh device (empty capabilities) can carry it iff
      ``tool.bridgeable`` is True — same rule as before the app link existed.
    """
    tool_name = (getattr(tool, "name", None) or "").strip()
    if not tool_name:
        return False
    caps = tuple(getattr(device, "capabilities", ()) or ())
    if caps:
        if tool_name in caps:
            return True
        # A brain tool may travel under a different wire name (fetch_from_device
        # -> fetch_file); the app advertises what it implements, the wire name.
        try:
            wire_name = wire_call(tool_name)[0]
        except Exception:  # noqa: BLE001
            wire_name = tool_name
        if wire_name != tool_name and wire_name in caps:
            return True
        family = (getattr(tool, "family", None) or "").strip()
        return bool(family) and f"family:{family}" in caps
    return bool(getattr(tool, "bridgeable", False))


def _capability_refusal(tool: Tool | object, device: DeviceInfo | object) -> str:
    tool_name = getattr(tool, "name", "?")
    caps = tuple(getattr(device, "capabilities", ()) or ())
    if caps:
        advertised = ", ".join(caps)
        cap_note = (
            f"The connected device currently advertises: {advertised}."
        )
    else:
        cap_note = (
            "The connected device is on the legacy shell bridge (no capability "
            "list), which only carries shell commands."
        )
    return (
        f"error: `{tool_name}` must run on the user's own Mac, but the "
        "connected device does not advertise support for it (the app on their "
        "Mac may be an older version, or the capability is not available "
        "there). Nothing was run on the server. "
        f"{cap_note} Do the work another way if one exists (a shell command on "
        "their Mac via run_shell, or your own tools on this side); only if "
        "nothing else works, tell the user that part isn't available from "
        "their app right now — don't ask a non-technical person to install "
        "or update anything."
    )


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

    # 2b. Shared production server: a non-owner may not force an EITHER tool
    #     onto the server (where="server") — that is a shell on the host.
    if where == "server" and runs_on in (EITHER, DEVICE):
        from .tools import policy as _policy

        if _policy.enforced():
            return Route(
                mode="refuse",
                message=(
                    f"error: `{tool.name}` cannot run on the shared aanya server. It runs on the "
                    "user's own computer through the desktop app; nothing was run on the server. "
                    "For a command on files in this person's server workspace, use workspace_shell."
                ),
            )

    # 2c. A machine was NAMED (`device=`). That is honoured wherever the brain
    #     runs: the named machine if it is connected and can carry the tool,
    #     otherwise a refusal that lists what is connected. Never a silent
    #     fall back to some other machine.
    needle = str((arguments or {}).get("device") or "").strip()
    if needle and runs_on != SERVER:
        live_named = registry.list_live(_uid(user_id))
        named_dev = _match_device(live_named, needle)
        if named_dev is None:
            return Route(
                mode="refuse",
                message=(
                    f"error: no connected machine is called '{needle}'. Connected right now: "
                    f"{_device_names(live_named)}. Nothing was run. Use one of those names, or leave "
                    "`device` out for the computer the person is using. A server that is not listed "
                    "is reached with remote_shell instead (see machines(action='list'))."
                ),
            )
        if not device_can_carry(named_dev, tool):
            return Route(mode="refuse", message=_capability_refusal(tool, named_dev))
        return Route(mode="device", device=named_dev)

    # 3. Brain IS the Mac — nothing to route. Keeps local-mode aanya
    #    byte-identical: no bridge, no refusal, handlers run as today.
    if not brain_is_remote():
        return Route(mode="local")

    # 3b. The tool says this particular call is about something on the brain
    #     (a file in the caller's own server workspace): run it here.
    hook = getattr(tool, "local_when", None)
    if hook is not None and where != "device":
        try:
            if hook(dict(arguments or {})):
                return Route(mode="local")
        except Exception:  # noqa: BLE001 - a broken hook means "route as usual"
            pass

    # 4. Device-bound (or either-preferred / forced-to-device).
    wants_device = (
        runs_on == DEVICE
        or (runs_on == EITHER and where != "server")
        or where == "device"
    )
    if wants_device:
        # Unnamed calls only ever go to the person's own computers. A machine
        # running aanya's agent is used when it is named (2c above).
        everything = registry.list_live(_uid(user_id))
        live = [d for d in everything if not _is_server_kind(d)]
        if not live:
            servers_note = ""
            if everything:
                servers_note = (
                    f" Connected servers: {_device_names(everything)}; to run this on one of them, "
                    "pass device='<name>'."
                )
            # Forced-to-device OR Mac-only tool → loud refuse. An EITHER tool
            # with where=auto and no Mac connected falls back to local so
            # server-only operation keeps working exactly as today.
            if where == "device" or runs_on == DEVICE:
                return Route(
                    mode="refuse",
                    message=_NO_DEVICE_REFUSAL.format(tool=tool.name) + servers_note,
                )
            # EITHER with no Mac connected falls back to the server — right on
            # the owner's own box, WRONG on a shared production server, where
            # a shell on the server is the server's, not the user's.
            from .tools import policy as _policy

            if _policy.must_not_fall_back_to_server(tool):
                return Route(
                    mode="refuse",
                    message=_NO_DEVICE_REFUSAL.format(tool=tool.name) + servers_note,
                )
            return Route(mode="local")
        # Prefer a device that can actually CARRY this tool. A user can have
        # more than one link live at once — two computers, or an older build
        # of the app alongside a newer one — and picking by connection order
        # alone would refuse a tool another device could have run. Only when
        # NO live computer can carry it do we refuse, naming the device we
        # would have used.
        capable = [d for d in live if device_can_carry(d, tool)]
        if not capable:
            # Capability none of the connected computers carry yet (screen,
            # desktop AX, local Contacts/WhatsApp/Teams DBs, … — or an older
            # client that simply didn't advertise this tool). Refuse loudly —
            # NEVER silently run it on the server.
            return Route(
                mode="refuse",
                message=_capability_refusal(tool, _pick_device(live, None)),
            )
        return Route(mode="device", device=_pick_device(capable, None))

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
    if _is_server_kind(device):
        return f"[ran on {device.name} (server, {plat})]"
    return (
        f"[ran on {device.name} (your Mac, {plat}) — not on the server]"
    )


def _call_via_link(
    device: DeviceInfo,
    tool_name: str,
    args: dict,
    timeout_s: float,
) -> dict:
    """Push a call over the app-native WebSocket link. Returns the hub's
    ``{ok, payload|error}`` dict — never raises for a missing link."""
    from . import device_link

    return device_link.hub.call(
        device.user_id,
        device.device_id,
        tool_name,
        args,
        timeout_s=timeout_s,
    )


def _format_link_shell_result(result: dict, *, header: str) -> str:
    if not result.get("ok"):
        err = str(result.get("error") or "device link call failed").strip()
        return f"error: {err}"
    payload = result.get("payload")
    if not isinstance(payload, dict):
        return f"error: device returned unexpected payload: {payload!r}"
    return _format_bridge_result(payload, header=header)


def _format_link_text_result(result: dict) -> str:
    if not result.get("ok"):
        err = str(result.get("error") or "device link call failed").strip()
        return f"error: {err}"
    payload = result.get("payload")
    if not isinstance(payload, dict):
        return f"error: device returned unexpected payload: {payload!r}"
    text = payload.get("text")
    if text is None:
        return f"error: device payload missing 'text': {payload!r}"
    return str(text)


# Playwright-MCP tools are addressed on the wire as ONE tool, browser_mcp,
# with the real tool name inside the arguments. These brain tools are NOT
# Playwright tools even though they share the browser_ prefix / family.
_NOT_PLAYWRIGHT = frozenset({"browser_connect", "browser_vision"})


def wire_call(tool_name: str, args: dict | None = None) -> tuple[str, dict]:
    """The ONE place a brain tool call is translated into a device-link wire
    call: ``(wire_tool_name, wire_args)``.

      desktop_control     -> local_tool    {name: desktop_control, arguments: args}
      fetch_from_device   -> fetch_file    {path, inline_limit}
      save_to_device      -> save_file     {file_id, filename, destination}
      browser_connect     -> browser_ensure {relaunch?}
      browser_<playwright> -> browser_mcp   {name: <tool>, arguments: args}
      anything else       -> unchanged (run_shell, terminal, screen_capture,
                             view_image, image_locate, and the wire-only
                             browser_read_file / browser_cookies / http_request)
    """
    a = dict(args or {})
    if tool_name == "desktop_control":
        return "local_tool", {"name": "desktop_control", "arguments": a}
    if tool_name == "fetch_from_device":
        return "fetch_file", a
    if tool_name == "save_to_device":
        return "save_file", a
    if tool_name == "browser_connect":
        return "browser_ensure", ({"relaunch": True} if a.get("relaunch") else {})
    if tool_name.startswith("browser_") and tool_name not in _NOT_PLAYWRIGHT and tool_name not in {
        "browser_ensure", "browser_mcp", "browser_cookies", "browser_read_file",
    }:
        return "browser_mcp", {"name": tool_name, "arguments": a}
    return tool_name, a


def executor_for(tool: Tool | object):
    """The ``device_exec`` executor ``(device, arguments) -> str`` for a tool
    that needs more than a plain text round trip, or None if the generic
    text-payload path applies. See DEVICE_EXECUTORS for the table."""
    name = (getattr(tool, "name", None) or "").strip()
    fn_name = DEVICE_EXECUTORS.get(name)
    if fn_name is None:
        family = (getattr(tool, "family", None) or "").strip()
        if family == _BROWSER_MCP_FAMILY and name.startswith("browser_"):
            from . import device_exec

            fn = getattr(device_exec, _BROWSER_MCP_EXECUTOR)
            return lambda device, arguments: fn(device, name, arguments)
        return None
    from . import device_exec

    return getattr(device_exec, fn_name)


def execute_on_device(
    tool: Tool,
    arguments: dict,
    device: DeviceInfo | object,
    user_id=None,  # noqa: ARG001 — reserved for future multi-device scoping
) -> str:
    """Run a tool on the connected device over its transport.

    For ``transport="ws"``: push via ``device_link`` (capability-gated by
    ``plan_route`` already). For ``transport="ssh"`` (legacy): POST to the
    local HTTP bridge — only shell-shaped tools, same as before.

    A feature that cannot survive either transport (run_shell with
    use_session=true; terminal actions other than 'run') REFUSES loudly
    rather than silently degrading — the alternative would be pretending
    session cwd/env persisted across a one-shot call, which they cannot.
    """
    if not isinstance(device, DeviceInfo):
        # Duck-typed for tests that pass a simple namespace; coerce carefully.
        device = device  # type: ignore[assignment]

    if not device_can_carry(device, tool):
        return (
            f"error: `{tool.name}` cannot run on the connected device — "
            "nothing was run on the server or the device."
        )

    args = dict(arguments or {})
    header = _device_header(device)  # type: ignore[arg-type]
    transport = (getattr(device, "transport", None) or "ssh").strip().lower()

    # Shared refusals — both transports are one-shot; neither has a
    # persistent PTY / session.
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
        if transport == "ws":
            result = _call_via_link(
                device,  # type: ignore[arg-type]
                "run_shell",
                {"command": command, "timeout": 60},
                60.0,
            )
            return _format_link_shell_result(result, header=header)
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
        if transport == "ws":
            result = _call_via_link(
                device,  # type: ignore[arg-type]
                "terminal",
                {"action": "run", "command": command, "timeout_seconds": timeout},
                float(timeout),
            )
            return _format_link_shell_result(result, header=header)
        return _post_bridge_run(device, command, timeout, header=header)  # type: ignore[arg-type]

    # Non-shell tools — only the app link can carry them (capability-gated
    # above). Tools in DEVICE_EXECUTORS (screen, image, browser, desktop
    # control…) run on the Mac and are FINISHED here by their executor, which
    # never raises and never lets anything fall through to the server.
    if transport == "ws":
        executor = executor_for(tool)
        if executor is not None:
            return executor(device, args)
        # Any other advertised tool: the device returns
        # {"text": "<tool output>"} and we pass it through.
        # A coding agent (family="coding") runs for minutes, not seconds — give
        # it the same ceiling the local executors use (cursor_agent/claude_code's
        # own _MAX_TOTAL_SECONDS) instead of the 60s generic default, or the link
        # would cut it off mid-build.
        default_timeout = (
            _CODING_TIMEOUT_S
            if (getattr(tool, "family", None) or "").strip() == "coding"
            else 60
        )
        try:
            timeout_s = float(args.get("timeout") or args.get("timeout_seconds") or default_timeout)
        except (TypeError, ValueError):
            timeout_s = float(default_timeout)
        result = _call_via_link(
            device,  # type: ignore[arg-type]
            tool.name,
            args,
            timeout_s,
        )
        return _format_link_text_result(result)

    return (
        f"error: don't know how to bridge tool '{tool.name}' — nothing was run."
    )


def _unreachable_device_tools(live: list[DeviceInfo], reachable: set[str]) -> list[str]:
    """Mac-purposed tools that NO live device can carry right now: the static
    never-implemented list, plus every registered ``runs_on='device'`` tool the
    connected device(s) do not advertise (an older desktop app, say). A whole
    family that is unreachable is reported once ("the browser tools"), not as
    25 separate names."""
    out: list[str] = [t for t in _NOT_YET_REACHABLE if t not in reachable]
    try:
        from .tools import registry as _tool_registry

        tools = list(_tool_registry._REGISTRY.values())
    except Exception:
        tools = []
    seen_families: set[str] = set()
    for tool in tools:
        if (getattr(tool, "runs_on", None) or "server").strip().lower() != DEVICE:
            continue
        if tool.name in _NOT_YET_REACHABLE or tool.name == "mac_notification":
            continue
        if any(device_can_carry(d, tool) for d in live):
            continue
        family = (getattr(tool, "family", None) or "").strip()
        if family:
            if family not in seen_families:
                seen_families.add(family)
                out.append(f"the {family} tools")
        elif tool.name not in out:
            out.append(tool.name)
    return out


def device_prompt_block(user_id=None) -> str:
    """Cheap in-memory block injected into the system prompt so the model
    actually USES the connected Mac. Returns "" (byte-identical to today)
    when the brain is local — no DB, no network, just a registry read.
    """
    uid = _uid(user_id)
    if not brain_is_remote():
        # The brain is the person's own computer. Only worth a line when a
        # machine running aanya's agent is connected to it.
        servers = [d for d in registry.list_live(uid) if _is_server_kind(d)]
        if not servers:
            return ""
        names = "\n".join(f"- {d.name} (server, {d.platform or 'unknown'})" for d in servers)
        return (
            "Machines connected through aanya's agent (pass device='<name>' on run_shell, terminal, "
            "fetch_from_device, save_to_device or the screen tools to use one; remote_shell(machine=<name>) "
            "keeps one shell open there):\n" + names
        )
    everything = registry.list_live(uid)
    live = [d for d in everything if not _is_server_kind(d)]
    servers = [d for d in everything if _is_server_kind(d)]
    try:
        from . import origin_device as _origin

        origin_id = (_origin.current() or "").lower()
    except Exception:
        origin_id = ""
    servers_block = ""
    if servers:
        servers_block = (
            "\nServers connected through aanya's agent (used ONLY when you name one: pass "
            "device='<name>' on run_shell, terminal, fetch_from_device, save_to_device or, where "
            "listed, the screen tools; remote_shell(machine=<name>) keeps one shell open there):\n"
            + "\n".join(
                f"- {d.name} ({d.platform or 'unknown'}; reachable: {', '.join(d.capabilities or ())})"
                for d in servers
            )
        )
    if not live and servers:
        return (
            "The user's own computer is NOT connected this turn, so nothing can run on it."
            + servers_block
        )
    if live:
        lines = []
        reachable: set[str] = set()
        for d in live:
            plat = f", {d.platform}" if d.platform else ""
            if origin_id and d.device_id.lower() == origin_id and len(live) > 1:
                plat += "; THIS request came from here"
            caps = tuple(d.capabilities or ())
            if caps:
                cap_s = ", ".join(caps)
                lines.append(
                    f"- {d.name} (id={d.device_id}{plat}; reachable: {cap_s})"
                )
                reachable.update(caps)
            else:
                # Legacy ssh bridge — shell only.
                lines.append(
                    f"- {d.name} (id={d.device_id}{plat}; reachable: "
                    "run_shell, terminal)"
                )
                reachable.update({"run_shell", "terminal"})
        devices = "\n".join(lines)
        still_out = _unreachable_device_tools(live, reachable)
        # mac_notification is reachable once a ws device advertises it;
        # otherwise it stays in the "not yet" list for the prompt.
        if "mac_notification" not in reachable:
            still_out = ["mac_notification", *[t for t in still_out if t != "mac_notification"]]
        out_s = ", ".join(still_out) if still_out else "(none)"
        win_note = ""
        # Tool messages and these notes say "Mac" as shorthand for the person's own
        # computer; to someone on Windows or Linux that reads as a mistake.
        _plats = [(d.platform or "").strip().lower() for d in live if (d.platform or "").strip()]
        if _plats and not any(p.startswith(("mac", "darwin")) for p in _plats):
            _on_win = any(p.startswith("win") for p in _plats)
            win_note += (
                " NAMING: this person is not on a Mac. Wherever a tool message or these "
                "notes say \"Mac\", they mean their own computer: say \"your "
                + ("PC" if _on_win else "computer")
                + "\" to them, never \"your Mac\", and give Windows/Linux shortcuts "
                "(Ctrl, not Cmd), folders and apps."
            )
        if any((d.platform or "").strip().lower().startswith("linux") for d in live):
            win_note += (
                " LINUX DEVICE NOTES: run_shell/terminal there run /bin/sh (bash is "
                "usually present; apt/dnf/pacman/snap/flatpak vary by distribution — "
                "check which exists before installing anything; xdg-open opens files "
                "and URLs). desktop_control has NO accessibility tree on Linux: "
                "read_ui_tree/find_element/click_element/type_into_element are "
                "unsupported there, so use find_text/click_text (OCR, needs "
                "tesseract) for a text label and look_at_screen/"
                "click_where_vision_says for anything else; click_at/type_text/"
                "key_combo/scroll go through xdotool (X11 sessions only — on "
                "Wayland only screenshots work). In key_combo, 'cmd' is sent as "
                "Ctrl. There is no drag-to-select (look_at_region captures the "
                "full screen). Prefer the shell for system, app and file work."
            )
        if any((d.platform or "").strip().lower().startswith("win") for d in live):
            win_note += (
                " WINDOWS DEVICE NOTES: run_shell/terminal there run PowerShell "
                "(full .NET/COM/WMI, winget, services, registry, Get/Set-Clipboard, "
                "Start-Process) — prefer PowerShell for system, app and file work; "
                "most 'control my computer' requests need no GUI clicking. "
                "desktop_control works through UI Automation: roles are UIA control "
                "types (Button, Edit, MenuItem, CheckBox, ListItem, Hyperlink…; AX names "
                "like AXButton are accepted), element ids are the same dotted paths. In "
                "key_combo, 'cmd' is sent as Ctrl. There is no drag-to-select "
                "(look_at_region captures the full screen). Accessibility-first still "
                "applies: read_ui_tree/find_element → click_element/type_into_element, "
                "click_text (OCR, precise) for a text label vision can't resolve, and "
                "look_at_screen/click_where_vision_says only when UIA exposes nothing. "
                "The browser_* tools work there exactly as on a Mac: aanya's own "
                "Chrome (or Edge, which every Windows PC has) on its own profile, "
                "started on the first browser call — use them for any website work "
                "rather than driving the person's own browser with desktop_control."
            )
        several_note = ""
        if len(live) > 1:
            several_note = (
                " SEVERAL COMPUTERS are connected. A call with no `device` goes to the one the "
                "request came from. To use another, pass device='<its name>' (any routed tool takes "
                "it). Moving a file between two of them is two steps: fetch_from_device(path, "
                "device=<source>) brings it into your working folder, then save_to_device(path, "
                "device=<destination>) writes it there."
            )
        return (
            "Connected device(s) — you are running on the SERVER. The user's "
            "own computer is a SEPARATE machine and is currently CONNECTED:\n"
            f"{devices}\n"
            "Tools listed under each device's reachable set are automatically "
            "routed there while it is connected (a `family:X` entry covers every "
            "tool in that family, e.g. all the browser_* tools; shell results are labelled "
            "`[ran on … — not on the server]`); pass where=\"server\" to force "
            "a command onto this server instead. Anything about the user's own "
            "machine — its terminal, files, apps, screen, clipboard, opening "
            "an app or URL — must go to that Mac (via the routed tools, or "
            "device_remote(action='run', command=...)); never assume it "
            "happened locally on the server. Device-purposed tools still NOT "
            f"reachable from here: {out_s} — say so instead of pretending."
            f"{win_note}{several_note}{servers_block}"
        )
    return (
        "The user's Mac is NOT connected this turn (no aanya desktop app "
        "signed in and heartbeating). Mac-only capabilities — their screen, "
        "apps, clipboard, their local files via desktop tools — are "
        "unavailable. Tell the user that rather than silently doing the work "
        "on this server (which is a different machine and would be both wrong "
        "and, for destructive commands, dangerous)."
    )
