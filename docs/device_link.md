# Device link — app-native outbound WebSocket

The **device link** is how a normal user's Mac becomes the hands for aanya's
brain when the brain runs on aanya-server. The desktop app dials **out** to
`WS /device/ws` with the user's session bearer token and keeps the socket
open; the server pushes tool calls down that connection and awaits a result.
No reverse-SSH tunnel, no hand-enrolled key, no Remote Login.

The legacy SSH reverse-tunnel bridge (`device_bridge.py` +
`POST /device/register`) remains as an optional advanced mode. Routing
treats both transports the same at the decision layer and picks the
right call path from `DeviceInfo.transport`.

## Protocol

**Endpoint:** `WS /device/ws`  
**Auth:** same bearer session token as every other endpoint
(`Authorization: Bearer <token>`; `?token=` also accepted, same as `/ws`).

### Client → server

```json
{"type":"hello","device_id":"<stable id>","name":"<hostname>","platform":"darwin","capabilities":["run_shell","terminal","mac_notification"],"version":"1.0.13"}
{"type":"heartbeat"}
{"type":"result","id":"<call-id>","ok":true,"payload":{...}}
{"type":"result","id":"<call-id>","ok":false,"error":"<msg>"}
```

Send `heartbeat` ~every 20s. **Any** inbound frame also refreshes liveness
(`device_registry` `last_seen`).

### Server → client

```json
{"type":"hello_ack","device_id":"<id>"}
{"type":"call","id":"<uuid4>","tool":"run_shell","args":{...},"timeout_s":60}
{"type":"ping"}
{"type":"error","error":"..."}
```

An `error` frame is followed by a close. Missing/empty `hello.device_id`
is rejected that way — the server never registers an unnamed device.

### Result payload shapes

| Tool | `ok: true` payload |
|------|--------------------|
| `run_shell` / `terminal` (action=`run`) | `{"exit_code":int,"stdout":str,"stderr":str,"timed_out":bool}` |
| other advertised tools (e.g. `mac_notification`) | `{"text":"<the tool's normal output string>"}` |

Shell results are formatted on the server with the same
`[ran on <name> (your Mac, <platform>) — not on the server]` header the
legacy bridge uses, so model-facing output stays byte-identical across
transports.

## How routing decides

`device_routing.plan_route` (the single choke point every tool call already
funnels through):

1. Kill switch `AANYA_DEVICE_ROUTING=0` → always local.
2. Pure server tools → local (unless `where=device`).
3. Brain is the Mac (`AANYA_HEADLESS=0` / darwin) → local.
4. Device-bound tool + **no** live device for this user → loud refuse
   (`Nothing was run on the server`). An `runs_on=either` tool with
   `where=auto` falls back to local instead.
5. Device-bound + live device → pick the device, then **capability check**:
   - non-empty `capabilities` → tool is carried iff its name is listed;
   - empty (legacy ssh) → carried iff `tool.bridgeable` is True.
   Otherwise refuse loudly (still `Nothing was run on the server`), naming
   what the connected device *does* advertise.

`execute_on_device` then:

- `transport="ws"` → `device_link.hub.call(...)` (sync, safe from a
  worker thread);
- `transport="ssh"` → HTTP POST to the reverse-tunneled local bridge.

Both transports refuse `run_shell(use_session=true)` and
`terminal(action != 'run')` — neither has a persistent PTY.

## Per-user isolation

Links and registry entries are keyed by `(user_id, device_id)`. A call for
`(user_a, dev)` never reaches `user_b`'s connection even when the
`device_id` strings collide. Public APIs always take `user_id` first.

## Keepalive

The server sends `{"type":"ping"}` every ~20s and drops the connection if
nothing is received for >60s, so a half-open socket cannot leave a phantom
"live" device. Disconnect unregisters both the link and the device
immediately and fails any pending futures with a clear error.

## Code map

| Module | Role |
|--------|------|
| `orchestrator/device_link.py` | `DeviceLink` + `LinkHub` (call / pending futures) |
| `orchestrator/device_registry.py` | live devices (`transport`, `capabilities`) |
| `orchestrator/device_routing.py` | plan / execute / prompt block |
| `orchestrator/server.py` | `WS /device/ws` endpoint |
| `orchestrator/tools/device_remote.py` | explicit one-shot on a named device |
| `desktop/lib/device-link.js` | Electron client: dials `/device/ws`, sends `hello`, handles `call`/`ping`, replies with `result`/`heartbeat` — default path after sign-in; no SSH |

See also `DEVICE_BRIDGE_REPORT.md` (legacy SSH bridge evidence; superseded
for normal users by this link).
