# Device link — app-native outbound WebSocket

The **device link** is how a normal user's Mac becomes the hands for aanya's
brain when the brain runs on aanya-server. The desktop app dials **out** to
`WS /device/ws` with the user's session bearer token and keeps the socket
open; the server pushes tool calls down that connection and awaits a result.
No reverse-SSH tunnel, no hand-enrolled key, no Remote Login.

The legacy SSH reverse-tunnel bridge (the desktop app's
`desktop/lib/device-bridge.js` + `POST /device/register`, opt-in with
`AANYA_DESKTOP_BRIDGE_SSH=1`) remains as an optional advanced mode. Routing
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

### Capabilities

The `hello` frame's `capabilities` list is what the server's capability gate
reads (`device_routing.device_can_carry`). An entry is either a **tool name**
or a **family** entry `family:<name>` that covers every brain tool declaring
that `Tool.family` (one string instead of ~25 browser tool names). A device
advertises today:

`run_shell`, `terminal`, `mac_notification`, `screen_capture`, `view_image`,
`image_locate`, `browser_vision`, `desktop_control`, `family:browser`

Capabilities are claims about **brain tools**. What actually goes over the
socket are **wire tools** (next section); the executor for each brain tool
decides which wire tools it calls.

### Wire tools (what the Mac implements)

| Wire tool | args | payload |
|-----------|------|---------|
| `run_shell` | `{command, timeout}` | SHELL |
| `terminal` | `{action:"run", command, timeout_seconds}` | SHELL |
| `mac_notification` | tool args | TEXT |
| `screen_capture` | `{question?, region?}` | IMAGE (the Mac's real screen) |
| `view_image` | `{path, question?, at_seconds?, region?}` | IMAGE (1..8 images) |
| `image_locate` | `{path}` | IMAGE (1 image, full resolution) |
| `browser_read_file` | `{filename}` (a file under `~/.aanya/browser/`) | IMAGE |
| `browser_mcp` | `{name, arguments}` — one Playwright-MCP tool run against the Mac's Chrome | TEXT |
| `browser_ensure` | `{relaunch?}` — make the automation Chrome + MCP bridge reachable | TEXT |
| `browser_cookies` | `{host}` | COOKIES |
| `http_request` | `{method, url, headers, body, timeout}` — the request is **made from the Mac** | HTTP |
| `learn_mode` | `{action: start\|stop\|status, topic?}` — learn mode recording on the Mac (only advertised when the app has the learn controller; see docs/learn_mode.md) | TEXT |
| `local_tool` | `{name, arguments}` — runs a `runs_on="device"` orchestrator tool's handler with the Mac's own Python (`python -m orchestrator.local_tool_exec`) | TEXT |

### Result payload shapes

| Kind | `ok: true` payload |
|------|--------------------|
| SHELL — `run_shell` / `terminal` (action=`run`) | `{"exit_code":int,"stdout":str,"stderr":str,"timed_out":bool}` |
| TEXT — other advertised tools, `browser_mcp`, `browser_ensure`, `local_tool` | `{"text":"<the tool's normal output string>","is_error":bool?}` |
| IMAGE | `{"images":[{"mime","data"(base64),"label","width","height","path"?}],"text"?,"meta":{"host","platform","captured_at","downscaled","context"?}}` |
| COOKIES — `browser_cookies` | `{"cookies":{"name":"value",…}}` (values are secrets: used to build a request, never returned to the model) |
| HTTP — `http_request` | `{"status":int,"headers":{…},"body":"<text>"}` |

A failed call is `{"type":"result","id":…,"ok":false,"error":"…"}`; the
server turns it into an `error: …` tool result.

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

- `transport="ws"` → for tools in `device_routing.DEVICE_EXECUTORS` (and the
  rest of the `browser` family) the matching `device_exec` executor, which
  makes one or more wire calls and **finishes the job on the brain**; any
  other advertised tool → a plain `device_link.hub.call(...)` text round trip
  (sync, safe from a worker thread);
- `transport="ssh"` → HTTP POST to the reverse-tunneled local bridge.

Both transports refuse `run_shell(use_session=true)` and
`terminal(action != 'run')` — neither has a persistent PTY.

## Brain / hands split: what runs where

The rule: **the Mac does the Mac-only part; only bytes/data travel up; the
LLM/vision/parsing happens on the brain.** Nothing Mac-purposed ever runs on
the server — a tool declared `runs_on="device"` is either routed to a capable
device or refused with `Nothing was run on the server`.

| Brain tool | Wire call(s) on the Mac | Finished on the brain (server) |
|------------|-------------------------|-------------------------------|
| `run_shell`, `terminal` (run) | `run_shell` / `terminal` | — |
| `mac_notification` | `mac_notification` | — |
| `screen_capture` | `screen_capture` | vision analysis (`vision.analyze`); region safety net (`screen_capture.effective_region`) |
| `view_image` | `view_image` | vision analysis; question default / context strings / frame prefixes / join (`view_image` helpers) |
| `image_locate` | `image_locate` (or `view_image` for a video frame) | coarse-to-fine locate on a temp copy (`image_locate.locate_file`; crops saved under the server's `~/.aanya/locate`); a `pano_id` needs no Mac and runs entirely on the server |
| `desktop_control` | `local_tool {name:"desktop_control"}` | — (the Mac runs the action) |
| `browser_connect` | `browser_ensure` | — |
| every other `browser_*` (Playwright) | `browser_ensure` (cached ~45 s) + `browser_mcp {name}` | site memory + 30k truncation (`browser_mcp.decorate_result`) |
| `browser_vision` | `browser_mcp` (screenshot, `.aanya/browser/…`) + `browser_read_file` + `browser_mcp` (`browser_evaluate` for URL/title) | vision analysis (`browser_vision.vision_answer`) |
| `web_api_probe` | `browser_mcp` (`browser_network_requests` / `browser_network_request`) | parse / rank / secret-mask (`web_api_probe.probe`) |
| `web_api_call` | `browser_cookies` + `http_request` (request made **from the Mac**) | header building + response classification (`web_api_call.classify_response`) |
| `captcha_solve` | — (no device path yet) | refuses on a remote brain; never probes the server's CDP port |
| `contacts_integration`, `whatsapp_local`, `teams_local` | — (not implemented on the Mac) | refused; listed as "still NOT reachable" in the prompt |
| everything else (`runs_on="server"`) | — | runs on the server as always |

A Mac brain (`brain_is_remote()` false: darwin, or `AANYA_HEADLESS=0`) plans
every tool `local` and runs the original handlers unchanged.

### No browser on the server

`browser_mcp.launch_instance()` refuses (raises) and
`browser_mcp.ensure_browser_reachable()` returns a loud `error: …` whenever
the brain is remote — they never spawn `open`/`npx` or adopt a server-side CDP
endpoint. `AANYA_ALLOW_SERVER_BROWSER=1` is the one explicit opt-out (a
developer deliberately running a browser on the server box; it also re-enables
attaching to `AANYA_BROWSER_CDP`). The browser tools themselves are mounted on
a Linux server only when `AANYA_BROWSER=1` (schemas come from a checked-in
cache; nothing is spawned at startup).

### `screen_capture` visibility

`server.headless_excluded_tools()` strips `screen_capture` from the model's
tool list only when the brain is remote **and** no live device for the current
user can carry it. `/health` has no user context and always reports the
no-device answer.

### `local_tool` entry point

`python -m orchestrator.local_tool_exec` reads one `{"name","arguments"}` JSON
object on stdin and writes one `{"text":…}` / `{"error":…}` object on stdout
(exit code 0 either way). It imports only the named tool's module (not the
whole registry) and refuses any tool whose `runs_on` is not `"device"`, so it
can never be used to run an arbitrary server tool on the Mac.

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
| `orchestrator/device_routing.py` | plan / execute / prompt block; `DEVICE_EXECUTORS` table, `wire_call` mapping |
| `orchestrator/device_exec.py` | per-tool "run on the Mac, finish on the brain" executors |
| `orchestrator/local_tool_exec.py` | Mac-side entry point for the `local_tool` wire tool |
| `orchestrator/server.py` | `WS /device/ws` endpoint |
| `orchestrator/tools/device_remote.py` | explicit one-shot on a named device |
| `desktop/lib/device-link.js` (+ `device-media.js`, `device-browser.js`) | Electron client: dials `/device/ws`, sends `hello`, handles `call`/`ping`, replies with `result`/`heartbeat` — default path after sign-in; no SSH |

See also `docs/device-bridge-report.md` (legacy SSH bridge evidence; superseded
for normal users by this link).

## Machines running aanya's agent

A server joins with a device key instead of a session token (`adev_…`, see
`docs/machines.md`). On this link the server assigns `device_id` and `name`,
and the device is registered with `kind: "server"`. Extra hello fields from the
agent: `kind`, `host_id`, `interactive`. Extra wire tools: `shell_session`,
`read_chunk`, `save_begin`, `write_chunk`, `save_end`.

