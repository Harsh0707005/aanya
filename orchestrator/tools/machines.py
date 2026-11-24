"""machines: the servers and other remote machines aanya works on for a person.

  list          saved machines, whether each is reachable, and what is known
  add           save an SSH server (host, username). The password or key is
                asked for on a secure card, or read from a key file you made
  ask_secret    ask for the password / key again (wrong one saved)
  update        change host, username, port; reset a changed host key
  remove        forget a machine (its saved secret and agent key too)
  note          save something learned on a machine; notes are shown whenever
                it is used. forget_note removes one
  agent_script  for a machine aanya cannot SSH into, or a Windows machine that
                needs its desktop: a one-time join code and the script that
                installs aanya's agent (paste it as cloud "user data" when
                creating the server, or run the one-line command on it)
  test          connect and report

Running commands is `remote_shell`. Stores: orchestrator/machines.py,
device_enroll.py. A secret is never an argument to any of these.
"""

from __future__ import annotations

from .. import device_enroll, machines, remote_exec
from .base import Tool
from .registry import register


def _status(m: dict, live_ids: dict, pending: dict) -> str:
    if m["kind"] == "ssh":
        has = machines.get_secret(m["id"]) is not None
        return "ready" if has else "needs its password or key (machines action='ask_secret')"
    dev = m.get("device_id")
    if dev and dev in live_ids:
        d = live_ids[dev]
        extra = " with desktop" if "desktop_control" in (d.capabilities or ()) else ""
        return f"connected{extra}"
    waiting = pending.get(m["name"])
    if waiting and waiting["waiting"]:
        return "waiting for its agent to join" + ("" if waiting["code_valid"] else " (the join code expired; make a new agent_script)")
    return "not connected (agent offline, or the machine is stopped)"


def _list() -> str:
    from ..device_registry import registry

    owner = machines._owner()
    rows = machines.all_machines()
    live = {d.device_id: d for d in registry.list_live(owner)}
    pending = {e["name"]: e for e in device_enroll.for_owner(owner)}
    if not rows:
        return ("No machines saved yet. Add an SSH server with machines(action='add', name, host, username), "
                "or make a join script for aanya's agent with machines(action='agent_script', name, os).")
    lines = []
    for m in rows:
        line = f"- {machines.describe(m)}: {_status(m, live, pending)}"
        notes = machines.render_notes(m)
        if notes:
            line += "\n  " + notes.replace("\n", "\n  ")
        lines.append(line)
    return "Machines:\n" + "\n".join(lines)


def _ask_secret(m: dict, cancel_event=None) -> str:
    from .ask_user import _ask_user

    is_key = (m.get("auth") or "password") == "key"
    who = f"{m.get('username') or 'the user'}@{m.get('host')}"
    question = (f"Paste the private key for {who}." if is_key else f"What is the password for {who}?")
    got = _ask_user(
        question=question, kind="text", header="Server key" if is_key else "Server password",
        details=f"For the machine '{m['name']}'. It is stored encrypted and used only to connect.",
        secret={"store": f"machine:{m['id']}", "multiline": is_key}, cancel_event=cancel_event,
    )
    if got.startswith("The person entered it"):
        return f"Saved. {m['name']} is ready: use remote_shell(machine='{m['name']}', ...)."
    if got.startswith("Shown to the person"):
        return (f"A secure box for the {'key' if is_key else 'password'} of '{m['name']}' is on their screen. "
                "End your turn now with one short sentence asking them to fill it in. Never ask them to "
                "type it into the chat. Their next message arrives once it is saved; then use remote_shell.")
    return got


def _agent_script(name: str, os_name: str, desktop: bool) -> str:
    from ..device_agent_api import public_base

    base = public_base(None)
    if not base:
        return ("error: this aanya has no public address (AANYA_PUBLIC_URL is not set), so a remote "
                "machine cannot reach it to join. The agent works when aanya runs on a server; here, "
                "use SSH instead (machines action='add').")
    os_name = (os_name or "linux").strip().lower()
    if os_name not in ("linux", "windows", "macos"):
        return "error: os must be linux, windows or macos."
    owner = machines._owner()
    minted = device_enroll.mint(owner, name)
    if minted is None:
        return "error: could not create a join code right now (the store is unavailable)."
    machines.save(name, kind="agent", os=os_name)
    code = minted["code"]
    if os_name == "windows":
        flag = " -Desktop" if desktop else ""
        inner = f"iex \"& {{ $(irm {base}/device/install.ps1) }} -Code {code} -Name {name}{flag}\""
        user_data = f"<powershell>\n[Net.ServicePointManager]::SecurityProtocol='Tls12'\n{inner}\n</powershell>"
        one_line = "(in an Administrator PowerShell window)\n" + inner
        note = ("With -Desktop the machine signs in automatically and restarts once, so the agent runs "
                "inside the desktop: programs it opens are visible and the screen tools work. "
                if desktop else
                "This is commands and files only. For screenshots, clicks or visible programs, make the "
                "script again with desktop=true. ")
    else:
        inner = f"curl -fsSL {base}/device/install.sh | sh -s -- {code} {name}"
        user_data = f"#!/bin/sh\n{inner}\n"
        one_line = inner if os_name == "macos" else f"sudo sh -c '{inner}'"
        note = ""
    return (
        f"Join code for '{name}' made (one use, valid {minted['minutes']} minutes).\n\n"
        "NEW machine: pass this as the cloud provider's startup script (AWS: the `user_data` of "
        f"ec2_create_instance):\n{user_data}\n\n"
        f"EXISTING machine: run this on it once:\n{one_line}\n\n"
        f"{note}The machine appears as '{name}' a minute or two after it boots: check with "
        f"machines(action='list'), or wait with wait_for. Then use remote_shell(machine='{name}', ...), "
        f"or pass device='{name}' to run_shell / fetch_from_device / save_to_device"
        + (" / screen_capture / desktop_control." if os_name == "windows" and desktop else ".")
    )


def _machines(action: str = "list", name: str | None = None, host: str | None = None,
              username: str | None = None, port: int | None = None, auth: str | None = None,
              key_file: str | None = None, os: str | None = None, desktop: bool = False,
              note: str | None = None, note_kind: str | None = None, note_id: int | None = None,
              provider: str | None = None, external_id: str | None = None, region: str | None = None,
              reset_host_key: bool = False, cancel_event=None) -> str:
    action = (action or "list").strip().lower()
    if action == "list":
        return _list()
    clean = machines.clean_name(name or "")
    if not clean:
        return "error: 'name' is required (a short name for the machine, e.g. 'web-1')."

    if action == "add":
        if not (host or "").strip():
            return "error: 'host' is required (the machine's address)."
        refusal = machines.host_refusal(host)
        if refusal:
            return refusal
        auth = (auth or ("key" if key_file else "password")).strip().lower()
        if auth not in ("password", "key"):
            return "error: auth must be 'password' or 'key'."
        m = machines.save(clean, kind="ssh", host=host.strip(), username=(username or "root").strip(),
                          port=int(port or 22), auth=auth, os=os, provider=provider,
                          external_id=external_id, region=region)
        if m is None:
            return "error: the machine could not be saved (the store is unavailable)."
        remote_exec.drop(m["id"])
        if key_file:
            from .. import user_workspace

            path, err = user_workspace.confine(key_file)
            if err:
                return err
            try:
                machines.put_secret(m["id"], path.read_text())
            except Exception as exc:
                return f"error: could not read the key file: {type(exc).__name__}"
            return f"Saved '{m['name']}' with that key. Use remote_shell(machine='{m['name']}', ...)."
        if machines.get_secret(m["id"]):
            return f"Updated '{m['name']}'. Its saved {auth} is kept. Use remote_shell(machine='{m['name']}', ...)."
        return f"Saved '{m['name']}' ({m['username']}@{m['host']}). " + _ask_secret(m, cancel_event)

    if action == "agent_script":
        return _agent_script(clean, os or "linux", bool(desktop))

    m = machines.find(clean)
    if m is None:
        return f"error: no machine called '{name}'. See machines(action='list')."

    if action == "ask_secret":
        if m["kind"] != "ssh":
            return f"error: '{m['name']}' uses aanya's agent and has no password."
        if auth in ("password", "key") and auth != m.get("auth"):
            m = machines.save(m["name"], kind="ssh", auth=auth) or m
        machines.forget_secret(m["id"])
        remote_exec.drop(m["id"])
        return _ask_secret(m, cancel_event)

    if action == "update":
        fields = {k: v for k, v in dict(host=host, username=username, port=port, auth=auth, os=os,
                                        provider=provider, external_id=external_id, region=region).items()
                  if v is not None}
        if host:
            refusal = machines.host_refusal(host)
            if refusal:
                return refusal
        if reset_host_key:
            fields["host_key"] = ""
        if not fields:
            return "error: nothing to change (give host, username, port, auth, os, or reset_host_key=true)."
        machines.save(m["name"], kind=m["kind"], **fields)
        remote_exec.drop(m["id"])
        return f"Updated '{m['name']}'."

    if action == "remove":
        remote_exec.drop(m["id"])
        device_enroll.revoke(machines._owner(), m["name"])
        machines.remove(m["name"])
        return (f"Forgot '{m['name']}': its saved secret, notes and agent key are gone. "
                "(This does not stop or delete the machine itself.)")

    if action == "note":
        return machines.add_note(m["name"], note or "", note_kind or "note")

    if action == "forget_note":
        if note_id is None:
            return "error: note_id is required (the #number shown with the note)."
        return "Note removed." if machines.forget_note(m["name"], int(note_id)) else "error: no such note."

    if action == "test":
        from .remote_shell import _remote_shell

        return _remote_shell(m["name"], "run", "hostname; whoami", 30)

    return ("error: action must be one of list, add, ask_secret, update, remove, note, forget_note, "
            "agent_script, test.")


register(Tool(
    name="machines",
    aliases={"machine": "name", "user": "username", "text": "note", "kind": "note_kind"},
    description=(
        "The servers and other remote machines you work on for this person: save one, see which are "
        "reachable, and keep notes about each. action='add' saves an SSH server (name, host, "
        "username); the password or private key is asked for on a secure card, never in the chat "
        "and never as an argument (for a key you created yourself, e.g. a cloud key pair saved in "
        "your working folder, pass key_file). action='agent_script' is for a machine you cannot SSH "
        "into, or a Windows machine whose desktop you need (opening programs someone can see, "
        "screenshots, clicks): it returns a one-time join code inside a startup script; give it to "
        "the cloud provider when creating the server, or run its one-line command on an existing "
        "machine, and the machine connects on its own. action='note' saves what you learned on a "
        "machine (how it is set up, where things live, what broke and the fix, the script that "
        "rebuilds it); notes are shown every time the machine is used. action='remove' when a "
        "machine is terminated. Run commands with remote_shell."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "add", "ask_secret", "update", "remove", "note",
                                                  "forget_note", "agent_script", "test"]},
            "name": {"type": "string", "description": "Short machine name, e.g. 'web-1', 'game-server'."},
            "host": {"type": "string", "description": "add/update: public address or hostname."},
            "username": {"type": "string", "description": "add/update: SSH user (default root)."},
            "port": {"type": "integer", "description": "add/update: SSH port (default 22)."},
            "auth": {"type": "string", "enum": ["password", "key"], "description": "add/ask_secret: how it signs in (default password; key when key_file is given)."},
            "key_file": {"type": "string", "description": "add: a private key file in your working folder to use (for a key you generated)."},
            "os": {"type": "string", "enum": ["linux", "windows", "macos"], "description": "agent_script (required there) / add: the machine's system."},
            "desktop": {"type": "boolean", "description": "agent_script on Windows: run the agent inside the signed-in desktop so the screen tools and visible programs work."},
            "note": {"type": "string", "description": "note: one fact, written to be reused."},
            "note_kind": {"type": "string", "enum": ["setup", "path", "gotcha", "how_to", "note"]},
            "note_id": {"type": "integer", "description": "forget_note: the #number of the note."},
            "provider": {"type": "string", "description": "add/update: where it runs, e.g. 'aws'."},
            "external_id": {"type": "string", "description": "add/update: the provider's id for it, e.g. the instance id."},
            "region": {"type": "string"},
            "reset_host_key": {"type": "boolean", "description": "update: accept a new host key after the person confirmed the machine was rebuilt."},
        },
        "required": ["action"],
    },
    handler=_machines,
    parallel_safe=False,
))
