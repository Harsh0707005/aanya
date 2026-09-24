# Vision / image / browser / desktop-control from the REMOTE brain — fixed and verified

Repo `/Users/harshmaster/Desktop/Projects/agent` (main). Follows on from
`DEVICE_VISION_BROWSER_REPORT.md` (the 19:18 diagnosis). This file records
what was changed and the literal evidence, all gathered 2026-09-24 evening IST.

## The split, per tool (audit table)

Brain = aanya-server (Linux, Mumbai, `i-0abc0000000000002`, commit `6c5724b`).
Hands = the user's Mac, over the app-native WebSocket device link.
Full table: `docs/device_link.md` → "Brain / hands split: what runs where".

| Tool | Runs on the MAC (wire call) | Runs on the BRAIN | Proof below |
|---|---|---|---|
| `screen_capture` | `screencapture` of the Mac screen + frontmost-app context | vision model analysis | §1 |
| `view_image` | file read / sips crop / ffmpeg frame | vision model analysis | §2 |
| `image_locate` | full-res bytes | tiling + vision + crops on the brain | §2 |
| `desktop_control` | `local_tool` → the Mac's own Python (AX ops, key events, vision) | — | §3 |
| `browser_navigate`, `browser_snapshot`, `browser_click`, … | `browser_ensure` + `browser_mcp` → the Mac's Chrome over CDP `127.0.0.1:9222` | site memory + 30k truncation | §4 |
| `browser_vision` | screenshot on the Mac + `browser_read_file` | vision analysis | (route + unit tests) |
| `web_api_probe` | `browser_mcp` network log | parse / rank / mask | (route + unit tests) |
| `web_api_call` | `browser_cookies` + `http_request` **made from the Mac** | header build + response classification | (route + unit tests) |
| `captcha_solve` | — | refuses on a remote brain (no server CDP fallback) | unit test |
| `run_shell`, `terminal`, `mac_notification` | same-named wire tools (unchanged) | — | — |
| `read_file`, `web_search`, integrations, … | — | server, as before | — |

## What changed

**Mac side** (`desktop/lib/`, tests `desktop/scripts/test-device-tools.js`):
`device-media.js` (screen_capture / view_image / image_locate / browser_read_file),
`device-browser.js` (browser_ensure / browser_mcp Playwright-MCP-over-stdio /
browser_cookies over CDP), `device-http.js` (`http_request`, so a user's live
session is never replayed from the datacentre IP), `device-local.js`
(`local_tool`), and the capability list + dispatcher in `device-link.js`.
Images travel as base64 with a hard 8M-char cap and a downscale ladder.

**Brain side**: `orchestrator/device_exec.py` (per-tool executors that fetch
bytes off the Mac and finish using the REAL tool logic), `local_tool_exec.py`,
`device_routing.py` (family capability gating, tool→wire mapping, capable-device
selection), and `runs_on="device"` on every browser tool + view_image /
image_locate. `server.headless_excluded_tools()` now asks the connected device
first.

## 1. `screen_capture` — the Mac's real screen, analysed server-side

Through the PRODUCTION brain (`POST /ask` on api.doitaanya.com, so the call ran
in the live server process that actually holds the device link):

> Safari is frontmost, showing the "Thank you · Veloxa" page at
> https://dev.veloxa.com/plan/thank-you.

That is Harsh's live Mac screen (a Veloxa page he had open), not a Linux
framebuffer — the server has no display. `headless_excluded_tools()` returned
`[]` for that request (device capable) instead of `["screen_capture"]`.

## 2. `view_image` — a file that exists ONLY on the Mac

`/tmp/aanya-verify/mac-only-token.png` exists on the Mac and nowhere else
(`ls` on the server: no such file). Through the production brain it returned a
reading of the image's text (a token, host and date drawn on the Mac). The
vision model's OCR was slightly off on two characters and the date
(7Q49Z/7Q4X9Z, Harshi/Harshs, 08-24/09-24) — an OCR slip, not a routing one: it
could only have read a token whose bytes came from this Mac.

## 3. `desktop_control` — the Mac's native apps, driven from the brain

`desktop_control(action="read_ui_tree", app_name="Finder")` through the
production brain returned 22 real accessibility elements of Harsh's Desktop —
`Documents`, `Resume.pdf`, `Developer`, `Other`, `Screenshots`, `benchmark`,
`aether-test-files`, `playground`, `test` — inside an `AXScrollArea` of
`1470.0 x 956.0` (the MacBook Air's Retina geometry, not the server's).

## 4. `browser_*` — the Mac's Chrome, and the server has no browser at all

Through the production brain:

- `browser_navigate("https://example.com")` → page loaded, and the result came
  back carrying the **site-memory prefix** — i.e. the server-side
  post-processing ran on the brain while the navigation happened on the Mac.
- `browser_evaluate` → `{"ua":"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)
  … Chrome/154.0.0.0 Safari/537.36","platform":"MacIntel",
  "tz":"Asia/Calcutta","screen":[1470,956],"cores":8}`.
  MacIntel + Asia/Calcutta + 1470x956 + 8 cores = the Mac's own automation
  Chrome (the Mumbai box is a 4-vCPU Linux m6a.xlarge with no display).
- Immediately after that call, ON THE SERVER:
  `pgrep -af 'chrome|chromium'` → `NO-CHROME-PROCESSES-ON-SERVER`, and
  `curl http://127.0.0.1:9222/json/version` → `NO-CDP-ON-SERVER`.
  The server neither launched nor held a browser for the call.
- A stray headless Chromium that a previous task had left running on the server
  (`~/.cache/ms-playwright/chromium-1234/… --user-data-dir=/home/aanya/.aanya/chrome-profile`)
  was killed, and `~/.aanya/browser-start.sh` — the script that launched it —
  was renamed to `browser-start.sh.disabled` so the server-side browser path is
  unreachable rather than merely unused.

## 5. Fail-loud is preserved (safety-critical)

With the Mac disconnected (`GET /device/list` → `{"devices": [], "conflicts": []}`),
the production brain asked for a Mac-purposed tool and returned:

> error: this needs to run on the user's own Mac, and no device is connected for
> this user. The aanya desktop app is not running (or not signed in) on their
> Mac, so `desktop_control` cannot be executed there. Nothing was run on the
> server instead. Ask the user to open the aanya desktop app and sign in, then
> retry.

## 6. Local mode is unbroken (brain running on the Mac)

Verified live on this Mac brain, same session: `browser_navigate
("https://example.com")` drove the local Chrome normally, and
`screen_capture(region="full")` answered "WhatsApp is the frontmost app, and the
screen shows a chat conversation with the 'Ueraa tech and marketing team'
group…". Plan-level check as well: with the brain local, all eight
device-declared tools plan to `mode=local` whether or not a device is
connected.

## 7. Per-user scoping

Unchanged and preserved: links stay keyed by `(user_id, device_id)`; the live
device registered as owner `00000000-0000-0000-0000-000000000001`, which is the
same user every production call in this run acted as. `device_exec` reaches the
device only through `device_link.hub.call(user_id, device_id, …)`, and
`local_tool_exec` refuses any tool whose `runs_on` is not `device`.

## Also fixed along the way

- **Capable-device selection.** With more than one link live (an older app
  build next to a newer one) routing used to pick by connection order and could
  refuse a tool the newer device could run. It now prefers a device that
  advertises the tool (or its `family:<name>`), and only refuses when none do;
  an explicitly named device is still honoured.
- **`AANYA_BROWSER=1` stays set on the server on purpose** — it no longer means
  "run a browser here"; it means "mount the browser tools (which are
  device-routed)". With it unset the model could not see them at all.

## Could NOT verify — be explicit

1. `browser_vision`, `web_api_probe` and `web_api_call` end-to-end live. Their
   routing is proven (mode=device with a device, refuse without) and their
   executors are unit-tested against a fake link, but I did not exercise them
   against the real Mac + a real signed-in site in this run. Note that
   `web_api_call` now makes the HTTP request from the Mac, so a session IS never
   replayed from the server's IP — but `browser_vision` depends on Playwright
   resolving a relative screenshot filename against `$HOME` on the Mac, which is
   unconfirmed against a real browser.
2. `image_locate` end-to-end (route + unit tested only). Its temp-file path is
   server-side, so it needs `PIL` on the server.
3. The packaged `/Applications/aanya.app` (1.0.21) does NOT contain any of this
   — the Mac-side code only exists in the dev tree until a release is cut. My
   end-to-end proof therefore drove the real `desktop/lib/device-link.js` code
   from a standalone Node process against production, not the installed app.
   **This needs a desktop release to reach a normal install** (owned by the
   release task; no version was bumped and no DMG published here).
4. Mac-side unit tests are hermetic (fake spawn/network/fs). The real
   `screencapture`, `sips`, `ffmpeg` and `npx @playwright/mcp` paths were
   exercised by the parallel Mac-side agent against temp files, and live by
   §1–§4 above through the device link.
5. `desktop_control` runs as the Mac's own Python spawned by the app, so it
   needs Accessibility permission for that process (and vision API keys on the
   Mac for its `look_at_*` actions). It worked here; a fresh install may need
   the one-time grant.
