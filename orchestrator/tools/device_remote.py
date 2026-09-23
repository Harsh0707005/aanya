"""device_remote — operate the user's local device from aanya-server.

When a thin client / the desktop app is connected (legacy reverse-SSH
bridge OR the app-native outbound WebSocket link — see ``device_link.py``),
this tool talks to that connection to run commands on the USER'S OWN
machine (shell, open apps, read/copy files, etc.).

It is the ONLY way to touch the user's machine when the brain runs on the
server — run_shell/terminal may be auto-routed there too (see
device_routing), but anything that needs an explicit one-shot on a named
device goes through here. Every action is scoped by
``user_scope.effective_user_id()`` so one user can never see or drive
another user's device (the same class of bug that was found for /sync,
/schedules and /conversations).

If no client is connected for this user, returns a clear message so the
agent continues operating on the server instead of inventing a failure
reason.
"""

from __future__ import annotations

import requests

from .. import user_scope
from ..device_registry import registry
from ..device_routing import bridge_auth_token
from .base import Tool
from .registry import register

_NO_DEVICE_MSG = (
    "No device is currently connected — the user is not running a local "
    "aanya client, so I can only operate on the server."
)


def _uid() -> str:
    return str(user_scope.effective_user_id())


def _resolve_device(device: str | None):
    live = registry.list_live(_uid())
    if not live:
        return None, _NO_DEVICE_MSG
    needle = (device or "").strip()
    if not needle:
        return live[0], None
    lowered = needle.lower()
    for info in live:
        if info.device_id.lower() == lowered or info.name.lower() == lowered:
            return info, None
    names = ", ".join(f"{d.name} ({d.device_id})" for d in live)
    return None, f"error: no connected device matching '{needle}'. Live: {names}"


def _format_run_result(data: dict, *, device_name: str, platform: str = "") -> str:
    plat = (platform or "").strip() or "unknown"
    header = (
        f"[ran on {device_name} ({plat}) — the user's own device]"
    )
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


def _run_via_link(info, command: str, timeout_i: int) -> str:
    from .. import device_link

    result = device_link.hub.call(
        info.user_id,
        info.device_id,
        "run_shell",
        {"command": command, "timeout": timeout_i},
        timeout_s=float(timeout_i),
    )
    if not result.get("ok"):
        err = str(result.get("error") or "device link call failed").strip()
        return f"error: {err}"
    payload = result.get("payload")
    if not isinstance(payload, dict):
        return f"error: device returned unexpected payload: {payload!r}"
    return _format_run_result(
        payload, device_name=info.name, platform=info.platform
    )


def _run_via_ssh_bridge(info, command: str, timeout_i: int) -> str:
    token = bridge_auth_token(info)
    if not token:
        return (
            "error: no bridge auth available — the device did not register a "
            "bridge_secret and AANYA_API_TOKEN is not set on the server"
        )
    url = f"http://127.0.0.1:{info.bridge_port}/run"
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
            f"error: device bridge at 127.0.0.1:{info.bridge_port} unreachable "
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
    return _format_run_result(
        data, device_name=info.name, platform=info.platform
    )


def _device_remote(
    action: str = "list",
    device: str = "",
    command: str = "",
    timeout: int = 60,
) -> str:
    action = (action or "list").strip().lower()
    uid = _uid()

    if action == "list":
        live = registry.list_live(uid)
        if not live:
            return "No devices currently connected."
        lines = []
        for d in live:
            plat = f", platform={d.platform}" if d.platform else ""
            transport = getattr(d, "transport", "ssh") or "ssh"
            if transport == "ws":
                caps = ", ".join(d.capabilities) if d.capabilities else "(none)"
                lines.append(
                    f"{d.name} (id={d.device_id}, transport=ws, "
                    f"capabilities=[{caps}]{plat})"
                )
            else:
                lines.append(
                    f"{d.name} (id={d.device_id}, bridge_port={d.bridge_port}{plat})"
                )
        return "Connected devices:\n" + "\n".join(lines)

    if action == "run":
        cmd = (command or "").strip()
        if not cmd:
            return "error: command is required for action=run"
        info, err = _resolve_device(device or None)
        if err:
            # Preserve the exact no-device message the LLM must see.
            return err
        assert info is not None
        try:
            timeout_i = int(timeout) if timeout is not None else 60
        except (TypeError, ValueError):
            timeout_i = 60
        if timeout_i < 1:
            timeout_i = 1
        transport = (getattr(info, "transport", None) or "ssh").strip().lower()
        if transport == "ws":
            return _run_via_link(info, cmd, timeout_i)
        return _run_via_ssh_bridge(info, cmd, timeout_i)

    return (
        f"error: unknown action '{action}'. Use action='list' or action='run'."
    )


register(
    Tool(
        name="device_remote",
        description=(
            "Operate the user's OWN machine (the Mac running their aanya "
            "desktop app / thin client) when one is connected via the device "
            "link or bridge. This is the ONLY way to touch that machine when "
            "the brain is running on the server — the server is a SEPARATE "
            "box, and run_shell/terminal without a connected device would act "
            "there instead. Use this to run shell commands, read/copy files, "
            "open apps/URLs, or otherwise act on the user's device. "
            "action='list' shows currently connected devices for THIS user "
            "only. action='run' executes a shell command on a connected "
            "device (pass `command`; optional `device` name/id and `timeout` "
            "seconds). If no device is connected (user isn't running a local "
            "client, or they're on the web UI only), the tool says so "
            "clearly — then continue operating on the server instead, and "
            "tell the user Mac-only work needs the desktop app."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "run"],
                    "description": "list connected devices, or run a command on one.",
                },
                "device": {
                    "type": "string",
                    "description": (
                        "Optional device name or id. Defaults to the only/first "
                        "live device when omitted."
                    ),
                },
                "command": {
                    "type": "string",
                    "description": "Shell command to run on the device (required for action=run).",
                },
                "timeout": {
                    "type": "integer",
                    "description": "Command timeout in seconds (default 60).",
                },
            },
            "required": ["action"],
        },
        handler=_device_remote,
    )
)
