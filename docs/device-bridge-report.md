# Device bridge — literal evidence report (2026-09-24)

> **Superseded for normal users (2026-09-24):** the reverse-SSH device bridge
> described below is now an **optional advanced mode**. Ordinary desktop-app
> users connect via the app-native outbound WebSocket **device link**
> (`WS /device/ws` — see `docs/device_link.md` and `orchestrator/device_link.py`).
> No hand-enrolled SSH key or Remote Login required. The SSH tunnel path
> remains for already-enrolled / advanced setups and still works unchanged.

Commits pushed to `origin/main` (Harsh0707005/aanya):
- `ffa4738` [self-feature] device bridge: the user's Mac becomes the hands for the remote brain
- `7ba6527` [self-fix] device bridge: an orphaned SSH tunnel survived the app being killed

Server now running that code: `GET https://api.doitaanya.com/health` ->
`{"status":"ok","platform":"linux","excluded_tools":["screen_capture"],"database":true,"commit":"ffa4738"}`

Verified against the REAL server (api.doitaanya.com), not a mock, using a real
packaged build (`electron-builder --dir` -> `desktop/dist/mac-arm64/aanya.app`,
v1.0.12) running signed in as `owner@example.com` (session mode; no
legacy master token present — `tokenSet:false`).

## 1. App registers as a LIVE device, and disappears on quit
Client side (CDP, `window.aanya.deviceStatus()`):
`{"enabled":true,"running":true,"phase":"registered","localPort":55812,"remotePort":43210,`
`"deviceId":"Harshs-Macbook-Air-8c3ceda3","lastError":null,"tunnelAttempts":1}`

Server side, through the app's OWN authenticated request (`GET /device/list`):
`{"devices":[{"device_id":"Harshs-Macbook-Air-8c3ceda3","bridge_port":43210,`
`"name":"Harshs-Macbook-Air","user_id":"9f5b6f75-c9dc-408d-931e-d3b6f5d5ff4e",`
`"platform":"darwin"}],"conflicts":[]}`

Tunnel is loopback-only on the server (never a public port):
`LISTEN 0 128 127.0.0.1:43210 0.0.0.0:* users:(("sshd",pid=29567))` — sshd binds
`127.0.0.1`/`[::1]` only (`gatewayports no` in the server's sshd).

Expiry measured on the production registry: a device registered then silent
turned up as `device expired from the live registry after 60s of silence`.

## 2. Real shell round trip, server -> Mac
Asked the deployed aanya (through the app's own `/ask`) to run
`hostname; sw_vers -productVersion; uname -m; cat ~/.aanya/device_id` on the Mac.
Literal reply:
```
[ran on Harshs-Macbook-Air (darwin) — the user's own device]
exit_code=0
timed_out=False
stdout:
Harshs-Macbook-Air
26.5.2
arm64
Harshs-Macbook-Air-8c3ceda3
```
`~/.aanya/device_id` on this Mac is indeed `Harshs-Macbook-Air-8c3ceda3`.

## 3. A genuinely Mac-only capability through the bridge
Clipboard, driven from the server, Mac command executed on the Mac:
```
[ran on Harshs-Macbook-Air (darwin) — the user's own device]
exit_code=0
stdout:
aanya-bridge-clipboard-check
```
Independently confirmed on this Mac: local `pbpaste` -> `aanya-bridge-clipboard-check`.
(Side effect: this overwrote the Mac's clipboard contents.)

`screencapture` was attempted too and FAILED — `could not create image from
display`, exit_code=1, no file created (confirmed: no `/tmp/aanya_bridge_shot*.png`
on this Mac). Cause is a macOS TCC Screen Recording grant missing for the newly
built bundle (`app.aanya.desktop`), not the bridge; the clipboard case above is
the Mac-only capability that was proven end-to-end.

## 4. Device ownership — the security fix
Live, on production, two real accounts: user B (`owner+bridgetest@
gmail.com`, signed up + admin-approved, real session token) while A's Mac was
registered:
- B `GET /device/list` -> `{"devices":[],"conflicts":[]}`
- B `device_remote(action=run, command="whoami")` -> verbatim
  `No device is currently connected — the user is not running a local aanya client, so I can only operate on the server.`
  and aanya added: "it refused rather than falling back to the server. Nothing
  was run on your Mac."
- the legacy master token (owner identity) also sees `{"devices":[]}` — A's
  device is not in the global pool.
Throwaway user B and its 2 sessions were deleted afterwards (verified count 0).

## 5. Routing — she takes the device path, and the boundary holds
The Mac request above went through `device_remote` and came back labelled
`[ran on Harshs-Macbook-Air (darwin) — the user's own device]`, with aanya
saying "Bridge is up — Harshs-Macbook-Air is connected". The same run's
separate server question was answered from the server, not the Mac.
Routing rules are declared per tool (`runs_on` = server | device | either) and
enforced in `tools/registry.execute`, the one choke point every call passes
through: `run_shell`/`terminal` are "either" (device when connected, `where="server"`
forces the server); `desktop_control`, `screen_capture`, `mac_notification`,
`whatsapp_local`, `teams_local`, `contacts_integration` are "device".
No device connected => device-intent calls REFUSE LOUDLY and state nothing was
run on the server (pinned by a test), and a device-routed tool that is not
bridgeable refuses rather than silently executing on the server.

## 6. No regressions
Full suite on the change (`23 failed, 2385 passed`) vs the same suite on an
untouched `HEAD` worktree (`24 failed, 2358 passed`): the set of tests failing
on the change is a strict SUBSET of the pre-existing failures — verified with
`comm -13`, which returned nothing. Nothing new fails; the clean tree has one
extra flaky failure. Device suite on the final tree: `102 passed, 1 failed`,
that one failure being the pre-existing `test_server.py::test_ask_with_valid_token`.
`npm test` in desktop/: profile 5, updater 8, updater-swap 7, device-bridge 10
= all passed.

## The SSH host-key blocker
Root cause confirmed: aanya-server runs on a SPOT instance, so AWS's replacement
of it (last launch 2026-09-23T08:43Z, m6a.xlarge) changed the host key while the
Elastic IP stayed. `ssh-keygen -lf` of a fresh `ssh-keyscan` gives
`SHA256:Go/m9A7/X3WNOqXOh8QK4FcZA1acOwS4hOGDfZCSjag 203.0.113.10 (ED25519)` —
exactly the key the host offered, i.e. a real replacement, not a MITM.
Fix: both bridges use a DEDICATED `~/.aanya/bridge_known_hosts` (never the
user's `~/.ssh/known_hosts`, and never `StrictHostKeyChecking=no`), rotate ONLY
that host's entry on a changed key with a loud audit line, refuse on a
pinned-fingerprint mismatch or with `AANYA_BRIDGE_SSH_STRICT=1`, and honour
`AANYA_BRIDGE_SSH_HOST_FINGERPRINT` as an expected pin. Verified working:
`ssh ... -o UserKnownHostsFile=~/.aanya/bridge_known_hosts -o StrictHostKeyChecking=accept-new ubuntu@203.0.113.10 'hostname'`
-> `SSH_OK / ip-172-31-47-126`. The stale entry was also removed from the user's
real `~/.ssh/known_hosts` (only that host's lines; 53 other hosts untouched;
backup at `~/.ssh/known_hosts.bak-20260924-035430`).

## Collisions, and what is NOT done
- Two devices on the same fixed remote port: the client tries 43210..43219 and
  registers the port that actually succeeded; the server reports
  `conflicts` on `/device/list` and a `warning` on register for a duplicate port.
- Incomplete / honest gaps:
  1. `screencapture` through the bridge needs a macOS Screen Recording grant for
     the bundle; not granted here, so only the clipboard was proven.
  2. `desktop_control` (AX/Quartz UI automation), `screen_capture`, local-DB
     readers and the automation browser are declared device-side and REFUSE when
     run from the server, but they are not yet executable over the shell-only
     bridge — that is the deliberate follow-on, as scoped.
  3. No DMG was published; the installed `/Applications/aanya.app` (1.0.12) has
     no bridge code yet, so the bridge only exists in the repo build until the
     next release is cut.
  4. The SIGTERM orphan fix (`7ba6527`) is unit-tested; the live SIGTERM path
     was not re-run after the fix, since the orphan it fixes was found only at
     the very end.
