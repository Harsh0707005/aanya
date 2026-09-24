# Does VISION / BROWSER / desktop-control run on the USER'S MAC when the brain is remote?

Verification run: 2026-09-24, ~19:10–19:20 IST. Repo `/Users/harshmaster/Desktop/Projects/agent` (main, HEAD `adefe54`).
Production brain: **aanya-server `i-0abc0000000000002`** (203.0.113.10, Ubuntu 24.04, Caddy→FastAPI `aanya-server.service`).
Verdict up front: **NO — none of vision, image analysis, browser or desktop control execute on the Mac from the remote brain.**
Two failure classes: (a) *refused loudly* (safe, but the capability is not delivered), (b) *routed to the SERVER and wrong*
(the browser tools). Nothing silently "worked"; nothing silently ran on the server for a device-declared tool.

---

## 0. Topology — which brain I was in, and how I proved it

My shell's process ancestry (run_shell on the Mac):
```
MYPID=25138
96743 96742 /Library/Frameworks/Python.framework/.../Python  /Users/harshmaster/Desktop/Projects/agent/.venv/bin/aanya-server
96742 42456 /Library/Frameworks/Python.framework/.../Python  /Users/harshmaster/.local/bin/aanya-desktop
42456 42455 -zsh     42455 15584 login -pfl harshmaster ...      15584 1 Terminal.app
```
→ **This orchestrator's brain is the LOCAL one, running on the Mac**, not on the server. Consequences:
- Every tool call I make natively runs on the Mac, so a local call proves nothing about remote routing.
- `run_shell(where='server')` also stayed on the Mac, which is *correct* for a darwin brain
  (`device_routing.py` step 3: `if not brain_is_remote(): return Route(mode="local")`).
- Cross-check on the Mac: `desktop_control(action=permission_status)` →
  `{"ax_trusted":true,"screen_recording":true,"frontmost_app":{"name":"Terminal","pid":15584,"bundle_id":"com.apple.Terminal"}}`
  — the same Terminal that is my ancestor.

So the **remote** path was verified on the production box (SSM), with the live service env replicated
(`AANYA_BROWSER=1`, `AANYA_BROWSER_CDP=http://127.0.0.1:9222`, `HOME=/home/aanya`, service user `aanya`).

Live device link on the production brain (SSM, `ss -tnp | grep :443`):
```
ESTAB [::ffff:10.0.0.22]:443  [::ffff:198.51.100.7]:52607  users:(("caddy",pid=692,fd=8))
ESTAB [::ffff:10.0.0.22]:443  [::ffff:198.51.100.7]:52608  users:(("caddy",pid=692,fd=10))
```
plus `journalctl -u aanya-server | grep device` → `WebSocket /device/ws [accepted]` (13:32:05Z and 13:36:55Z),
and on the Mac `lsof` shows the packaged app (pid 23685) with ESTAB TLS to 203.0.113.10:443.

The client's own contract (`desktop/lib/device-link.js:41-49`):
```js
/** Tools this client actually implements. Advertise EXACTLY these in hello —
 *  nothing more. Server capability gating refuses anything else loudly. */
const CAPABILITIES = Object.freeze(['run_shell', 'terminal', 'mac_notification']);
```
The dispatcher (same file, ~lines 196-291) implements exactly those three and returns
`tool '<x>' is not supported by this device` for anything else.

---

## 1. VISION — `screen_capture` (capture the MAC's screen, not the server's)

**Verdict: does NOT work from the remote brain. It is refused twice over; it never returns a server framebuffer.**

(a) On the server it is not even offered to the model — `orchestrator/server.py:330-343`:
```python
def headless_excluded_tools() -> set[str]:
    from .device_routing import brain_is_remote
    return {"screen_capture"} if brain_is_remote() else set()
```
Live on the box: `brain_is_remote(): True` → screen_capture is stripped from the tool list.

(b) If it is called anyway, `runs_on="device"` (screen_capture.py:68) but the device does not advertise it, so the
capability gate refuses. Live probe on the production box (production code, recorded device hello):
```
screen_capture   mounted=True  runs_on=device
=== plan_route() : WITH the live production device hello (recorded) ===
screen_capture   mode=refuse  dev=None
 msg=error: `screen_capture` must run on the user's own Mac, but it cannot yet be reached from the server
     (the device bridge only carries shell commands today). Nothing was run on the server.
     The connected device currently advertises: run_shell, terminal, mac_notification.
```

**The Mac-side capability itself is real** (proven with the brain local to the Mac): `screen_capture(region="full")`
returned a description of *this* Mac's live screen — frontmost Electron window, conversation titled
"aanya multi-user architecture", Live/Tasks panel — i.e. a real macOS desktop with the aanya app on it, not a
Linux framebuffer (the server has no display at all). Mac display geometry matches the browser/AX readings
(1470x956 @ dpr 2 = `navigator.screen` and Finder's desktop `[1470.0, 956.0]`).

## 2. IMAGE ANALYSIS — `view_image` / `image_locate`

**Verdict: does NOT work from the remote brain — the tools are not deployed there at all, and no Mac path can
resolve on the server.**

- On disk: `orchestrator/tools/view_image.py` and `image_locate.py` are **untracked in git** locally
  (`git status` → `?? orchestrator/tools/view_image.py`, `?? orchestrator/tools/image_locate.py`) and **absent on
  the server**: `ls /opt/aanya/orchestrator/tools/view_image.py` → `No such file or directory` (same for image_locate).
- In the production registry (live probe): `view_image  mounted=False`, `image_locate  mounted=False`.
- Mac-only path resolution on the server, live:
  `read_file("/Users/harshmaster/Desktop/Projects/agent/CLAUDE.md")`
  → `error: no such file: /Users/harshmaster/Desktop/Projects/agent/CLAUDE.md`
  (`read_file` is `runs_on=server`, so it looks on the Linux box — proof no Mac path is resolved there).
- Content-reaches-the-brain test, with a file that exists **only on the Mac**:
  `/tmp/aanya-verify/mac-only-token.png` (sha256 `4e86218f83b920e683c82758f92e6bfd3f25c66e2858e9e571bfbf61bfaf90da`, drawn on the Mac) →
  `view_image(path=...)` read back verbatim: `AANYA-MAC-ONLY-7Q4X9Z` / `host=Harshs-Macbook-Air` / `date=2026-09-24`.
  The same path on the server: `ls -la /tmp/aanya-verify/mac-only-token.png` → **No such file or directory**.
  So when the brain IS the Mac the loop works end to end; from the remote brain there is no loop at all.

## 3. BROWSER — `browser_*` / `web_api_call`

**Verdict: does NOT drive the Mac's Chrome. Worse than "refused" — it routes to the SERVER and tries to run a
macOS browser in Mumbai.**

Live production registry + routing (env replicated, `AANYA_BROWSER=1 AANYA_BROWSER_CDP=http://127.0.0.1:9222`):
```
browser_mcp.enabled(): True | profile_dir: /home/aanya/.aanya/chrome-profile
browser_navigate  mounted=True runs_on=server      browser_snapshot mounted=True runs_on=server
browser_click     mounted=True runs_on=server      browser_evaluate mounted=True runs_on=server
browser_take_screenshot mounted=True runs_on=server browser_vision mounted=True runs_on=server
browser_connect   mounted=True runs_on=server      web_api_call mounted=True runs_on=server
plan_route(...) WITH the live device attached: browser_* -> mode=local   (dev=None)
LIVE execute(): browser_navigate -> error: tool 'browser_navigate' failed:
                 [Errno 2] No such file or directory: 'open'
```
`open -na "Google Chrome" ...` is the macOS launch path (`browser_mcp.launch_instance()`); on the Linux box
`open` does not exist (`command -v open` → MISSING), there is no Chrome binary
(`ls /opt/google/chrome/chrome` → No such file), nothing listens on `127.0.0.1:9222`, and `profile_dir()` resolves
to the *server's* `/home/aanya/.aanya/chrome-profile`. So the remote brain's browser tools are server-side and dead —
they never touch the Mac's automation Chrome.

Proof of which machine the *working* browser is (brain local to the Mac):
- `browser_navigate("https://example.com")` → snapshot OK; it launched
  `26439 1 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --remote-debugging-port=9222
         --user-data-dir=/Users/harshmaster/.aanya/chrome-profile --no-first-run ... about:blank`
  (a macOS .app bundle path, on `Harshs-Macbook-Air`), and `http://127.0.0.1:9222/json/version` then answered
  `Chrome/154.0.8037.57` with a `webSocketDebuggerUrl`.
- `browser_evaluate` → `{platform: "MacIntel", userAgent: "... Macintosh; Intel Mac OS X 10_15_7 ... Chrome/154 ...",
  tz: "Asia/Calcutta", hardware: 8, screen: [1470,956], dpr: 2, url: "https://example.com/"}`.
  (8 cores / 1470x956 @2x / Asia/Kolkata = this MacBook Air; the Mumbai box is a 4-vCPU Linux m6a.xlarge with no display.)

## 4. DESKTOP CONTROL — `desktop_control`

**Verdict: declaration is correct (`runs_on="device"`, desktop_control.py:2212) but the capability is refused from
the remote brain, because the app never advertises it.**

Live production routing with the recorded device hello:
```
desktop_control  mounted=True  runs_on=device
desktop_control  mode=refuse   dev=None
 msg=error: `desktop_control` must run on the user's own Mac, but it cannot yet be reached from the server
     (the device bridge only carries shell commands today). Nothing was run on the server. ...
```
Mac-native control itself works (brain local to the Mac): `desktop_control(permission_status)` returned
`ax_trusted=true, screen_recording=true, frontmost_app=Terminal` (com.apple.Terminal, pid 15584), and
`desktop_control(read_ui_tree, app='Finder')` returned 22 real AX elements of this Mac's Desktop
(`Documents`, `Resume.pdf`, `Work`, `Projects`, `IIT Madras Assignments`, `aanya 1.0.12`, …).

## 5. ROUTING CONTRACT + LOUD REFUSAL

Declaration audit (production registry on the Linux brain, live):
```
device : screen_capture, desktop_control, mac_notification, contacts_integration, whatsapp_local, teams_local
either : run_shell, terminal
server : browser_navigate, browser_snapshot, browser_click, browser_evaluate, browser_take_screenshot,
         browser_vision, browser_connect, web_api_call, web_api_probe, read_file, web_search
absent : view_image, image_locate      (not deployed on the server at all)
```
→ Correct for the shell/notification tools. **Wrong (or missing) for every Mac-purpose capability**: browser_*,
web_api_call, web_api_probe and read_file declare nothing (default `server`), and view_image/image_locate declare
nothing AND are not shipped.

**Loud refusal works and never falls through** — live through the ONE choke point (`registry.execute` → `plan_route`),
on the production box, device tools with no device connected:
```
screen_capture  -> error: this needs to run on the user's own Mac, and no device is connected for this user.
                   The aanya desktop app is not running (or not signed in) on their Mac, so `screen_capture`
                   cannot be executed there. Nothing was run on the server instead. Ask the user to open the
                   aanya desktop app and sign in, then retry.
desktop_control -> (same refusal)      mac_notification -> (same refusal)
```
`orchestrator/tests/test_device_routing.py` on the production box: **20 passed in 4.33s** (includes
"runs_on=device, no device → refusal, handler NEVER invoked" and "AANYA_HEADLESS=0 → brain IS the Mac").

Caveat worth stating: an `either` tool with no device falls back to running **on the server** by design
(`run_shell`, `terminal`) — correct for shell, dangerous if it is ever used for Mac-purposed work
(`run_shell` on a Mac path would act on the server's filesystem). The browser tools are exactly that bug already.

---

## What this means / what needs a RELEASE (do not ship here — t3 owns the release pipeline)

To make vision/browser/desktop actually work from the remote brain, **the desktop app must implement and advertise
the capabilities** and the server must declare them device-bound:
1. `desktop/lib/device-link.js:45` — `CAPABILITIES` (+ the dispatcher at ~196-291) must gain
   `screen_capture` (real `screencapture` + the vision call up to the brain), `desktop_control` (AX ops),
   `browser_*` and `view_image` (local file read → bytes up to the brain). Today the app refuses all of them with
   `tool '<x>' is not supported by this device`.
2. `orchestrator/tools/browser_mcp.py` — the Playwright/`browser_*` mounts (and `browser_connect`) need
   `runs_on="device"` (they currently take the `Tool` default `"server"`), otherwise they keep executing on the
   Linux brain. Same for `orchestrator/tools/web_api_call.py` (`register(...)` at line ~170) and
   `web_api_probe`.
3. `orchestrator/server.py:343 headless_excluded_tools()` and
   `orchestrator/device_routing.py:42-48 _NOT_YET_REACHABLE` both hard-code `screen_capture` / `desktop_control`
   as "not reachable" — they must be updated in the same release, or screen_capture stays invisible even after the
   client can carry it.
4. `orchestrator/tools/view_image.py` + `image_locate.py` are **untracked** (never committed, so never deployed) —
   they need to be committed (and, for Mac files, routed to the device) before any image analysis is possible
   from the server brain.

## Hygiene
- No test user was created; no DB rows, memories or conversations were touched (the production probe ran in a
  throwaway process and its simulated device registration was in-memory only — nothing left behind).
- Server scratch files `/tmp/probe.py`, `/tmp/aanya_probe.py`, `/tmp/probe_out.txt`, `/tmp/probe_prod.txt`
  (deleted at the end of the run).
- Nothing was published, no version bumped, `/Applications/aanya.app` untouched, `desktop/renderer/*` untouched.
- Mac-side artifact kept as evidence: `/tmp/aanya-verify/mac-only-token.png`.

---

## Addendum (browser, live detail — the server also owns a headless Chromium)

- `/home/aanya/.aanya/browser-start.sh` on the Mumbai box exists to launch a **server-side** headless browser:
  `CHROME=$HOME/.cache/ms-playwright/chromium-1234/chrome-linux64/chrome` (present: 290,614,600 bytes, dated Sep 13)
  with `--headless=new --no-sandbox --remote-debugging-port=9222 --user-data-dir=/home/aanya/.aanya/chrome-profile`
  ("Linux server sibling of the Mac's ~/.aanya/chrome-profile setup").
- It is **not running now**: `curl http://127.0.0.1:9222/json/version` → empty (`cdp_alive(): False` in the probe),
  no chrome process, and nothing starts it automatically (no systemd unit or deploy script references
  `browser-start.sh`). `chrome.log` shows it last ran 09:08 today and aborted on a profile lock left by the
  **previous** aanya-server box (`ip-172-31-47-126`).
- So a remote browser call has two distinct wrong outcomes, and neither is the user's Mac:
  (i) **today** → `error: tool 'browser_navigate' failed: [Errno 2] No such file or directory: 'open'`
      (the tool's launch path is macOS-only); and
  (ii) **if `browser-start.sh` is ever run** → the brain drives a *server-side* headless Chromium with the
      **server's** profile and logins (no `li_at`/user cookies) in Mumbai — never the Mac's automation Chrome.
  Either way, `AANYA_BROWSER=1` + `AANYA_BROWSER_CDP=http://127.0.0.1:9222` on the server makes the browser family
  server-bound, which is why `plan_route` returns `mode=local` for it even with the Mac attached.
