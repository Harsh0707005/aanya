# Remote machines: servers, aanya's agent, several computers

How aanya works on machines that are not the computer the person is typing on.

## Two ways onto a machine

| | SSH | aanya's agent |
|---|---|---|
| Who connects | aanya's server dials the machine | the machine dials aanya's server |
| Needs | an address, a user, a password or key | a one-time join code |
| Good for | Linux servers, anything command-only | Windows desktops, machines with no inbound access |
| Gives | one kept-open shell, file copy | the same, plus one-off commands by `device=`, and on a Windows desktop: screenshots and clicks |

Both are saved per person in the `machines` table (`orchestrator/machines.py`).
Nothing is shared between users.

## Tools

- `machines` (`tools/machines.py`): list, add, ask_secret, update, remove, note,
  forget_note, agent_script, test.
- `remote_shell` (`tools/remote_shell.py`): run, read, interrupt, put, get, close
  on a saved machine. One shell stays open per (user, machine): the working
  directory, environment and running programs persist between calls.

A command that outlives its timeout keeps running. `read` collects the rest and
`interrupt` reopens the shell.

## SSH (`orchestrator/remote_exec.py`)

- paramiko, from aanya's server. Sessions close after 30 idle minutes, at most
  8 per user.
- The command is sent base64-encoded and `eval`'d, with a marker line carrying
  the exit code, so quoting or a syntax error cannot break the shell. Linux and
  macOS use bash (or sh); Windows over OpenSSH uses PowerShell.
- Host key: remembered on first use. A different key later is refused until
  `machines(action='update', reset_host_key=true)`.
- On the shared server a non-owner may not target loopback, private, link-local
  or metadata addresses (`machines.host_refusal`).

## Passwords and keys

- Asked for on a question card with a hidden field (`user_input` payload
  `secret`, `desktop/renderer/ask-cards.js`). The answer goes straight to
  `machines.put_secret`; the card row stores "(saved securely)".
- Stored in the person's vault slot in production, or a 0600 file under
  `~/.aanya/machine_secrets/` in dev.
- Never a tool argument, never in a tool result. For a key aanya made herself
  (a cloud key pair), `machines(action='add', key_file=...)` reads the file.
- The card needs the desktop app. There is no secure entry over WhatsApp.

## aanya's agent

`orchestrator/agent/aanya_agent.py`: one file, Python 3.8+, standard library
only, with its own small WebSocket client.

1. `machines(action='agent_script', name, os, desktop?)` mints a join code
   (`device_enroll.mint`: one use, 60 minutes) and returns a startup script.
2. The script runs `/device/install.sh` or `/device/install.ps1`, which fetch
   the agent and run `join`: `POST /device/enroll` swaps the code for a device
   key (`adev_…`, stored hashed).
3. The agent connects to `/device/ws` with that key. The key opens the device
   link only. The server sets the device id (`agent-<n>`) and name; the hello
   frame cannot claim another device.
4. The machine is registered as a device of kind `server`.

Details:

- **Linux:** a systemd service when installed as root, otherwise a background
  process plus an `@reboot` cron line.
- **Windows without `-Desktop`:** a startup task as SYSTEM. Commands and files only.
- **Windows with `-Desktop`:** sets automatic sign-in for Administrator with a
  generated password, runs the agent at logon inside the desktop, restarts once.
  Programs it starts are visible, and `screen_capture` / `desktop_control` work
  through the same helper script the Windows desktop app uses.
- **Snapshot copies:** the agent reports a host id (cloud instance id, else the
  OS machine id). The same key from a different host connects as
  `<name>-restored` with its own device id.
- **Clean-up:** `machines(action='remove')` revokes the key. Keys silent for 30
  days are revoked at server start (`device_enroll.purge_stale`).
- **Files:** the agent has no HTTP upload route, so files move over the link in
  3 MB pieces (`read_chunk`, `save_begin` / `write_chunk` / `save_end`).

## Several machines at once

- Every tool that can run on a device takes `device` (added to the schema in
  `Tool.schema`, removed by the registry before the handler runs).
- No `device`: the computer the request came from (`X-Aanya-Device` header,
  `origin_device.py`), else the person's first computer. A `server` device is
  never the default.
- A named device is used wherever the brain runs. An unknown name is refused
  with the list of connected machines.
- Moving a file between two computers: `fetch_from_device(path, device=A)` then
  `save_to_device(path, device=B)`.

## Notes per machine

`machines(action='note')` saves a fact about a machine. Notes are in the system
prompt's machine list and are shown again whenever a new shell opens. Live
values (passwords, tokens, current state) are refused.

## Not checked

- Windows: the PowerShell shell protocol, `install.ps1`, automatic sign-in and
  the desktop tools have not been run on a Windows machine.
- The password card inside the running desktop app.
- An agent joining the hosted server (tested against a local server only).
