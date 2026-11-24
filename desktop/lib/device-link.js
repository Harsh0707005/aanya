'use strict';

/**
 * App-native outbound device link — dials WS /device/ws with the user's
 * session bearer token and executes Mac-local tool calls the server pushes.
 *
 * This is the DEFAULT path for normal users (sign in once → Mac tools work).
 * No SSH, no hand-enrolled key, no Remote Login, no env-var prerequisite.
 *
 * The legacy reverse-SSH tunnel lives in ./device-bridge.js and is opt-in
 * only (AANYA_DESKTOP_BRIDGE_SSH=1). Do not resurrect SSH as a required step.
 *
 * Capabilities deliberately NOT advertised (and therefore refused by the
 * server's capability gate with an honest error — not a regression; the SSH
 * bridge couldn't carry them either):
 *   contacts_integration, whatsapp_local, teams_local. They need capability
 *   this link does not carry yet.
 *
 * Mac-side "eyes and browser" (image payloads / browser bridge) live in
 * ./device-media.js and ./device-browser.js; this file only gates + dispatches.
 *
 * read_file / write_file: orchestrator tools with runs_on=server (default) —
 * not advertised here.
 *
 * Protocol: docs/device_link.md — must match orchestrator/device_link.py.
 */

const os = require('os');
const { spawn: defaultSpawn } = require('child_process');
const WebSocket = require('ws');

const {
  loadOrCreateDeviceId,
  runShellCommand,
} = require('./device-bridge');
const { createMediaTools } = require('./device-media');
const { createBrowserTools } = require('./device-browser');
const { createHttpTools } = require('./device-http');
const { createLocalTools, localToolsAvailable, learnRecorderAvailable } = require('./device-local');
const { createCodingTools, codingToolsAvailable } = require('./device-coding');
const { createFileTools } = require('./device-files');
// Windows "eyes and hands": one persistent PowerShell helper (UI Automation,
// screen capture, input, OCR) behind the same wire tools the Mac implements.
const { createHelperClient, winHelperAvailable } = require('./win/helper-client');
const { createWinMediaTools } = require('./device-win-media');
const { createWinLocalTools } = require('./device-win-desktop');
// Linux: screenshots/images through Electron (or the desktop's own tools) and
// desktop_control through xdotool on X11 — lib/device-linux-*.js.
const { createLinuxMediaTools } = require('./device-linux-media');
const { createLinuxLocalTools, linuxDesktopAvailable } = require('./device-linux-desktop');

const MIN_BACKOFF_MS = 500;
const MAX_BACKOFF_MS = 15000;
const HEARTBEAT_INTERVAL_MS = 20_000;
// The server pings every 20s. One missed ping is latency on a slow link; two
// missed (plus headroom for a late second one) means the socket is half-open
// (sleep, a Wi-Fi change, a NAT that forgot us): drop it and reconnect instead
// of believing a dead link is up.
const SERVER_PING_MS = 20_000;
const SILENCE_TIMEOUT_MS = 2 * SERVER_PING_MS + 15_000;
const SILENCE_CHECK_MS = 5_000;
// A handshake that never completes is abandoned (then retried with backoff).
const HANDSHAKE_TIMEOUT_MS = 15_000;
// Bounded reconnects. After this many CONSECUTIVE failed connects the link
// PARKS: no fast retries, only one slow probe per PARKED_PROBE_MS. Tradeoff
// (deliberate): a long outage costs at most 1 connect / 5 min instead of one
// every <=15s forever, and the device still self-heals without user action
// once the server is back — at the price of up to 5 min extra reconnect
// latency after a very long outage. Any start()/reload() resets the budget;
// a successful hello_ack does too. Auth failures never use this path — they
// latch until the token changes (see isAuthStopStatus).
const MAX_RECONNECT_ATTEMPTS = 30;
const PARKED_PROBE_MS = 300_000;
// HTTP statuses on a rejected WebSocket handshake (a reverse proxy can answer
// these instead of the server's accept-then-close 4401) that mean "this token
// is not getting through": 401/403 rejected session, 429 IP lockout.
const AUTH_STOP_STATUSES = Object.freeze([401, 403, 429]);
const CALL_GRACE_S = 5;
const DEFAULT_CALL_TIMEOUT_S = 60;
const MAC_NOTIFY_TIMEOUT_S = 10;

/**
 * Tools this client actually implements. Advertise EXACTLY these in hello —
 * nothing more. Server capability gating refuses anything else loudly.
 */
const CAPABILITIES = Object.freeze([
  'run_shell',
  'terminal',
  'mac_notification',
  'screen_capture',
  'view_image',
  'image_locate',
  'browser_vision',
  'desktop_control',
  // "This device can carry every tool whose family is 'browser'" — the
  // server's capability gate understands family:<name>.
  'family:browser',
  // The coding agents (cursor_agent/claude_code). Advertised only when a CLI is
  // actually installed here — filtered out in defaultCapabilities otherwise,
  // like desktop_control. (Since the brain moved the agents to the server this
  // is only used by an older brain; a current one never routes them here.)
  'family:coding',
  // File transfer with the person's workspace on the server (device-files.js):
  // the brain's fetch_from_device / save_to_device tools.
  'fetch_file',
  'save_file',
]);

/**
 * Wire tool names this client actually has a handler for. The dispatcher
 * rejects everything else, whatever is advertised — a capability string like
 * 'browser_vision' or 'family:browser' is a claim about the brain's tools, not
 * a wire tool name.
 */
const IMPLEMENTED_TOOLS = Object.freeze([
  'run_shell',
  'terminal',
  'mac_notification',
  'screen_capture',
  'view_image',
  'image_locate',
  'browser_read_file',
  'browser_ensure',
  'browser_mcp',
  'browser_cookies',
  'http_request',
  'local_tool',
  // Coding agents run on this Mac — carried by family:coding (see TOOL_CARRIERS).
  'cursor_agent',
  'claude_code',
  // Learn mode (teach by demonstration). Advertised only when the app passes
  // a learnImpl — see createDeviceLink.
  'learn_mode',
  // Listening to meetings and conversations. Advertised only when the app
  // passes a listenImpl.
  'listen',
  'fetch_file',
  'save_file',
]);

const MEDIA_TOOLS = new Set([
  'screen_capture', 'view_image', 'image_locate', 'browser_read_file',
]);
const BROWSER_TOOLS = new Set(['browser_ensure', 'browser_mcp', 'browser_cookies']);

// Orchestrator tools the Mac may run locally through local_tool. Each must
// also be an advertised capability (the server's desktop_control call arrives
// as local_tool {name:"desktop_control"}). Deliberately NOT a free-for-all:
// local_tool never runs run_shell & co. — those have their own wire tools.
const LOCAL_TOOLS = Object.freeze(['desktop_control']);

// Capabilities (besides the tool's own name) that carry a given wire tool.
const TOOL_CARRIERS = Object.freeze({
  browser_read_file: ['family:browser', 'browser_vision'],
  browser_ensure: ['family:browser'],
  browser_mcp: ['family:browser'],
  browser_cookies: ['family:browser'],
  // web_api_call (a family:browser brain tool) is built from browser_cookies
  // + http_request, so the browser family carries the request half too.
  http_request: ['family:browser'],
  local_tool: LOCAL_TOOLS,
  // One capability (family:coding) carries both coding agents.
  cursor_agent: ['family:coding'],
  claude_code: ['family:coding'],
});

const USE_SESSION_REFUSAL =
  "run_shell(use_session=true) cannot run over the device link — a link "
  + "call is a fresh one-shot process, so session cwd/env cannot persist.";

const TERMINAL_ACTION_REFUSAL_PREFIX =
  "terminal(action=";

// ── Pure helpers (exported for unit tests) ───────────────────────

/**
 * Derive the device-link WebSocket URL from the app's serverUrl setting.
 * http→ws, https→wss; strips trailing slashes; keeps host/port.
 */
function deviceWsUrl(serverUrl) {
  const base = String(serverUrl || '').replace(/\/+$/, '');
  if (!base) throw new Error('serverUrl is required');
  const u = new URL(base);
  u.protocol = u.protocol === 'https:' ? 'wss:' : 'ws:';
  u.pathname = '/device/ws';
  u.search = '';
  u.hash = '';
  return u.toString();
}

/**
 * Exponential backoff with jitter. attempt is 1-based (first retry = 1).
 * Injectable random for hermetic tests.
 */
function backoffMs(attempt, randomFn) {
  const rnd = typeof randomFn === 'function' ? randomFn : Math.random;
  const n = Math.max(1, Number(attempt) || 1);
  const base = Math.min(MAX_BACKOFF_MS, MIN_BACKOFF_MS * Math.pow(2, n - 1));
  const jitter = Math.floor(rnd() * base * 0.3);
  return base + jitter;
}

/**
 * Auth / lockout close codes from the server (mirrors /ws and wsclient.js).
 * On these we stop reconnecting until the user signs in again / retries.
 */
function isAuthStopCloseCode(code) {
  return code === 4401 || code === 4408;
}

/** True for a handshake-rejection HTTP status that must latch the link. */
function isAuthStopStatus(status) {
  return AUTH_STOP_STATUSES.includes(Number(status));
}

/**
 * What this Mac can actually do. desktop_control runs the repo's own Python
 * (device-local.js): advertise it only when that checkout is here — a
 * downloaded app has none, and advertising it would make the brain route
 * native-app control to a Mac that can only answer with an error.
 */
// Capabilities with NO implementation off macOS (osascript notifications; the
// browser-screenshot reader). Dropped from the advertised set on an unknown
// platform so the brain never routes them to a machine that can only answer
// with an error. Windows (device-win-media) and Linux (device-linux-media)
// both implement browser_read_file, so only the notification is Mac-only
// there — see PLATFORM_DROPS. The browser bridge itself (family:browser) runs
// on all three: aanya's own Chrome/Edge on its own profile.
const MAC_ONLY_CAPABILITIES = Object.freeze([
  'mac_notification',   // osascript
  'browser_vision',     // reads a mac-side screenshot file
]);
const PLATFORM_DROPS = Object.freeze({
  win32: Object.freeze(['mac_notification']),
  linux: Object.freeze(['mac_notification']),
});

// Linux: the screen/image tools work everywhere the app runs (Electron
// captures the screen itself, with the desktop's own tools as a fallback);
// desktop_control needs an X11 session with xdotool.
const LINUX_MEDIA_CAPABILITIES = Object.freeze(['screen_capture', 'view_image', 'image_locate']);

// Capabilities the Windows desktop helper (lib/win) provides: screen capture,
// local image reading, and desktop_control via UI Automation + input + OCR.
// Advertised on Windows only when the helper can run (PowerShell + script).
const WIN_HELPER_CAPABILITIES = Object.freeze([
  'screen_capture', 'view_image', 'image_locate', 'desktop_control',
]);

function defaultCapabilities({
  env = process.env, localAvailable, codingAvailable, winDesktopAvailable, linuxDesktopAvailable: linuxDesktop, platform = process.platform,
} = {}) {
  const isMac = platform === 'darwin';
  const isWin = platform === 'win32';
  const isLinux = platform === 'linux';
  // macOS: desktop_control needs the repo checkout (device-local). Windows: the
  // built-in helper. Linux: xdotool on an X11 session. Elsewhere: nothing
  // drives the desktop.
  const canLocal = typeof localAvailable === 'function'
    ? !!localAvailable()
    : (isMac ? localToolsAvailable({ env }) : false);
  const canWin = isWin && (typeof winDesktopAvailable === 'function'
    ? !!winDesktopAvailable()
    : winHelperAvailable({ platform }));
  const canLinux = isLinux && (typeof linuxDesktop === 'function'
    ? !!linuxDesktop()
    : linuxDesktopAvailable({ env, platform }));
  const canCode = typeof codingAvailable === 'function'
    ? !!codingAvailable()
    : codingToolsAvailable({ env });
  const drops = PLATFORM_DROPS[platform] || (isMac ? [] : MAC_ONLY_CAPABILITIES);
  return CAPABILITIES.filter((c) => {
    if (drops.includes(c)) return false;
    if (c === 'desktop_control') return isMac ? canLocal : (isWin ? canWin : canLinux);
    if (isLinux && LINUX_MEDIA_CAPABILITIES.includes(c)) return true;
    if (!isMac && WIN_HELPER_CAPABILITIES.includes(c)) return canWin;
    if (c === 'family:coding') return canCode;
    return true;
  });
}

function buildHelloFrame({
  deviceId,
  name,
  platform,
  capabilities,
  version,
} = {}) {
  return {
    type: 'hello',
    device_id: String(deviceId || ''),
    name: String(name || os.hostname() || 'device'),
    platform: String(platform || process.platform || 'darwin'),
    capabilities: Array.isArray(capabilities)
      ? capabilities.slice()
      : CAPABILITIES.slice(),
    version: String(version || '0.0.0'),
    // Shown to admins next to the app version (never used for routing).
    os: osLabel(platform || process.platform),
    arch: String(process.arch || ''),
  };
}

/** "macOS 15.6" / "Windows 10.0.22631" / "Linux 6.8.0" — Electron knows the
 *  marketing version; plain Node falls back to the kernel release. */
function osLabel(platform) {
  let release = '';
  try {
    release = typeof process.getSystemVersion === 'function' ? process.getSystemVersion() : os.release();
  } catch { release = ''; }
  const name = platform === 'darwin' ? 'macOS' : platform === 'win32' ? 'Windows' : platform === 'linux' ? 'Linux' : String(platform || '');
  return [name, release].filter(Boolean).join(' ').trim();
}

/**
 * Escape a string for embedding in an AppleScript double-quoted literal.
 * Uses JSON escaping (same escapes AppleScript accepts for \ and ").
 */
function appleScriptQuoted(value) {
  // JSON.stringify → `"…"` with escapes; strip outer quotes for AppleScript.
  const json = JSON.stringify(String(value == null ? '' : value));
  return json; // already includes surrounding double quotes
}

/**
 * Build the osascript argv that would deliver a macOS notification.
 * Pure — no spawn. Tests assert the escaped title/message and
 * `display notification` without posting a real banner.
 *
 * Params mirror orchestrator/tools/mac_notification.py:
 *   title (required), message (required), subtitle?, sound? (default "default"),
 *   group? (ignored for osascript — terminal-notifier only on the server tool).
 */
function buildMacNotificationArgv({
  title,
  message,
  subtitle,
  sound,
  osascriptPath,
} = {}) {
  const t = String(title || '').trim();
  const m = String(message || '').trim();
  if (!t || !m) {
    return {
      ok: false,
      error: "error: 'title' and 'message' are both required (non-empty).",
    };
  }
  // sound=null/undefined → default "default"; explicit "" → silent.
  let soundName;
  if (sound === undefined || sound === null) {
    soundName = 'default';
  } else {
    soundName = String(sound).trim();
  }
  const sub = String(subtitle || '').trim();

  // Build AppleScript from JSON-escaped strings — never shell-concatenate
  // raw user text into a single -e argument via unescaped interpolation.
  let script = `display notification ${appleScriptQuoted(m)} with title ${appleScriptQuoted(t)}`;
  if (sub) {
    script += ` subtitle ${appleScriptQuoted(sub)}`;
  }
  if (soundName) {
    script += ` sound name ${appleScriptQuoted(soundName)}`;
  }

  const bin = osascriptPath || '/usr/bin/osascript';
  return {
    ok: true,
    argv: [bin, '-e', script],
    script,
  };
}

/**
 * Client-side gate: a call is accepted only if this client implements the
 * tool AND the (advertised) capability list carries it — by its own name or
 * by a family/vision capability that covers it. Unknown names never pass.
 */
function isToolSupported(tool, capabilities) {
  const name = String(tool || '').trim();
  if (!IMPLEMENTED_TOOLS.includes(name)) return false;
  const caps = Array.isArray(capabilities) ? capabilities : CAPABILITIES;
  if (caps.includes(name)) return true;
  return (TOOL_CARRIERS[name] || []).some((c) => caps.includes(c));
}

let sharedBrowserTools = null;
function defaultBrowserTools() {
  if (!sharedBrowserTools) sharedBrowserTools = createBrowserTools();
  return sharedBrowserTools;
}

/** Turn a handler's {ok,payload|error} into a result frame. */
function toResultFrame(id, r) {
  if (r && r.ok) return { type: 'result', id, ok: true, payload: r.payload };
  return {
    type: 'result',
    id,
    ok: false,
    error: String((r && r.error) || 'error: tool failed'),
  };
}

function shellPayload(result) {
  return {
    exit_code: typeof result.exit_code === 'number' ? result.exit_code : -1,
    stdout: String(result.stdout == null ? '' : result.stdout),
    stderr: String(result.stderr == null ? '' : result.stderr),
    timed_out: Boolean(result.timed_out),
  };
}

/**
 * Execute one inbound call frame. Never throws — always returns a result
 * frame dict. cwd for run_shell is NOT applied here: the server already
 * rewrites `cd <cwd> && …` in device_routing.execute_on_device before
 * sending (double-applying would break quoted paths).
 */
async function executeCall(frame, {
  runShellImpl,
  spawnImpl,
  capabilities,
  mediaImpl,
  browserImpl,
  httpImpl,
  localImpl,
  codingImpl,
  learnImpl,
  listenImpl,
  filesImpl,
} = {}) {
  const id = String((frame && frame.id) || '');
  const tool = String((frame && frame.tool) || '').trim();
  const args = (frame && frame.args && typeof frame.args === 'object')
    ? frame.args
    : {};
  let timeoutS;
  try {
    timeoutS = Number(frame && frame.timeout_s);
  } catch {
    timeoutS = DEFAULT_CALL_TIMEOUT_S;
  }
  if (!Number.isFinite(timeoutS) || timeoutS < 1) {
    timeoutS = DEFAULT_CALL_TIMEOUT_S;
  }

  const caps = Array.isArray(capabilities) ? capabilities : CAPABILITIES;
  if (!isToolSupported(tool, caps)) {
    return {
      type: 'result',
      id,
      ok: false,
      error: `tool '${tool || '?'}' is not supported by this device`,
    };
  }

  const runShell = runShellImpl || runShellCommand;

  try {
    if (tool === 'run_shell') {
      if (args.use_session === true) {
        return { type: 'result', id, ok: false, error: USE_SESSION_REFUSAL };
      }
      const command = String(args.command || '').trim();
      if (!command) {
        return { type: 'result', id, ok: false, error: 'command is required' };
      }
      // Prefer explicit timeout from args if present (server sends "timeout").
      let shellTimeout = timeoutS;
      if (args.timeout != null) {
        const t = Number(args.timeout);
        if (Number.isFinite(t) && t >= 1) shellTimeout = t;
      }
      const result = await runShell(command, shellTimeout, spawnImpl);
      return { type: 'result', id, ok: true, payload: shellPayload(result) };
    }

    if (tool === 'terminal') {
      const action = String(args.action || '').trim().toLowerCase();
      if (action !== 'run') {
        return {
          type: 'result',
          id,
          ok: false,
          error: (
            `${TERMINAL_ACTION_REFUSAL_PREFIX}'${action || '?'}') cannot run `
            + "over the device link — only action='run' with a command is "
            + 'executable remotely (the link has no persistent PTY).'
          ),
        };
      }
      const command = String(args.command || '').trim();
      if (!command) {
        return {
          type: 'result',
          id,
          ok: false,
          error: "'command' is required for action='run'",
        };
      }
      let shellTimeout = timeoutS;
      if (args.timeout_seconds != null) {
        const t = Number(args.timeout_seconds);
        if (Number.isFinite(t) && t >= 1) shellTimeout = t;
      }
      const result = await runShell(command, shellTimeout, spawnImpl);
      return { type: 'result', id, ok: true, payload: shellPayload(result) };
    }

    if (tool === 'mac_notification') {
      const built = buildMacNotificationArgv({
        title: args.title,
        message: args.message,
        subtitle: args.subtitle,
        sound: args.sound,
      });
      if (!built.ok) {
        return { type: 'result', id, ok: false, error: built.error };
      }
      const text = await runOsascriptNotification(built.argv, spawnImpl);
      return { type: 'result', id, ok: true, payload: { text } };
    }

    if (MEDIA_TOOLS.has(tool)) {
      const media = mediaImpl || createMediaTools({ spawn: spawnImpl });
      if (typeof media[tool] !== 'function') {
        // e.g. browser_read_file on a platform whose media impl lacks it.
        return { type: 'result', id, ok: false, error: `tool '${tool}' is not supported by this device` };
      }
      return toResultFrame(id, await media[tool](args, { timeoutS }));
    }

    if (BROWSER_TOOLS.has(tool)) {
      const browser = browserImpl
        || (spawnImpl ? createBrowserTools({ spawn: spawnImpl }) : defaultBrowserTools());
      return toResultFrame(id, await browser[tool](args, { timeoutS }));
    }

    if (tool === 'http_request') {
      const http = httpImpl || createHttpTools();
      return toResultFrame(id, await http.http_request(args, { timeoutS }));
    }

    if (tool === 'cursor_agent' || tool === 'claude_code') {
      const coding = codingImpl || createCodingTools({ spawn: spawnImpl });
      return toResultFrame(id, await coding[tool](args, { timeoutS }));
    }

    if (tool === 'fetch_file' || tool === 'save_file') {
      if (!filesImpl) {
        return { type: 'result', id, ok: false, error: 'file transfer is not available in this app' };
      }
      return toResultFrame(id, await filesImpl[tool](args));
    }

    if (tool === 'learn_mode') {
      if (!learnImpl || typeof learnImpl.handleWireCall !== 'function') {
        return { type: 'result', id, ok: false, error: 'learn mode is not available in this app' };
      }
      return toResultFrame(id, await learnImpl.handleWireCall(args));
    }

    if (tool === 'listen') {
      if (!listenImpl || typeof listenImpl.handleWireCall !== 'function') {
        return { type: 'result', id, ok: false, error: 'listening is not available in this app' };
      }
      return toResultFrame(id, await listenImpl.handleWireCall(args));
    }

    if (tool === 'local_tool') {
      const localName = String(args.name || '').trim();
      if (!LOCAL_TOOLS.includes(localName) || !caps.includes(localName)) {
        return {
          type: 'result',
          id,
          ok: false,
          error: `local tool '${localName || '?'}' is not supported by this device`,
        };
      }
      const local = localImpl || createLocalTools({ spawn: spawnImpl });
      return toResultFrame(id, await local.local_tool(args, { timeoutS }));
    }

    return {
      type: 'result',
      id,
      ok: false,
      error: `tool '${tool}' is not supported by this device`,
    };
  } catch (err) {
    return {
      type: 'result',
      id,
      ok: false,
      error: (err && err.message) || String(err),
    };
  }
}

function runOsascriptNotification(argv, spawnImpl) {
  const spawn = spawnImpl || defaultSpawn;
  return new Promise((resolve) => {
    let stderr = '';
    let stdout = '';
    let settled = false;
    let child;
    try {
      child = spawn(argv[0], argv.slice(1), {
        stdio: ['ignore', 'pipe', 'pipe'],
        env: process.env,
      });
    } catch (err) {
      resolve(`error: osascript failed: ${(err && err.message) || err}`);
      return;
    }
    const finish = (ok, detail) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (ok) {
        resolve('Notification delivered.');
      } else {
        resolve(detail || 'error: osascript failed');
      }
    };
    const timer = setTimeout(() => {
      try { child.kill('SIGKILL'); } catch { /* ignore */ }
      finish(false, `error: osascript timed out after ${MAC_NOTIFY_TIMEOUT_S}s.`);
    }, MAC_NOTIFY_TIMEOUT_S * 1000);
    if (child.stdout) {
      child.stdout.on('data', (c) => { stdout += String(c); });
    }
    if (child.stderr) {
      child.stderr.on('data', (c) => { stderr += String(c); });
    }
    child.on('error', (err) => {
      finish(false, `error: osascript failed: ${(err && err.message) || err}`);
    });
    child.on('close', (code) => {
      if (code === 0) {
        finish(true);
      } else {
        const detail = (stderr || stdout || `exit code ${code}`).trim();
        finish(false, `error: osascript failed — ${detail}`);
      }
    });
  });
}

/**
 * Race a call against timeout_s + grace. Always replies (shell runner has
 * its own timeout; this is a local watchdog so a hung handler cannot leave
 * the server waiting forever without a result frame).
 */
async function executeCallWithWatchdog(frame, deps) {
  let timeoutS;
  try {
    timeoutS = Number(frame && frame.timeout_s);
  } catch {
    timeoutS = DEFAULT_CALL_TIMEOUT_S;
  }
  if (!Number.isFinite(timeoutS) || timeoutS < 1) {
    timeoutS = DEFAULT_CALL_TIMEOUT_S;
  }
  const budgetMs = (timeoutS + CALL_GRACE_S) * 1000;
  const id = String((frame && frame.id) || '');

  let timer;
  const timed = new Promise((resolve) => {
    timer = setTimeout(() => {
      resolve({
        type: 'result',
        id,
        ok: false,
        error: `local watchdog: call exceeded ${timeoutS + CALL_GRACE_S}s`,
      });
    }, budgetMs);
  });

  try {
    const result = await Promise.race([executeCall(frame, deps), timed]);
    return result;
  } finally {
    if (timer) clearTimeout(timer);
  }
}

// ── Connection controller ────────────────────────────────────────

/**
 * @param {{
 *   getServerUrl: () => string,
 *   getToken: () => string,
 *   isSignedIn: () => boolean,
 *   userDataDir: string,
 *   appVersion?: string,
 *   log?: (msg: string) => void,
 *   logError?: (msg: string) => void,
 *   wsFactory?: typeof WebSocket,
 *   spawnImpl?: typeof defaultSpawn,
 *   runShellImpl?: typeof runShellCommand,
 *   timers?: { setTimeout, clearTimeout, setInterval, clearInterval },
 *   randomFn?: () => number,
 *   hostname?: string,
 *   platform?: string,
 *   capabilities?: string[],
 *   env?: NodeJS.ProcessEnv,
 * }} opts
 */
function createDeviceLink(opts = {}) {
  const log = typeof opts.log === 'function' ? opts.log : () => {};
  const logError = typeof opts.logError === 'function'
    ? opts.logError
    : (msg) => { try { console.error(msg); } catch { /* ignore */ } };
  const WsCtor = opts.wsFactory || WebSocket;
  const timers = opts.timers || {
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
  };
  const randomFn = opts.randomFn || Math.random;
  const env = opts.env || process.env;
  const now = typeof opts.now === 'function' ? opts.now : () => Date.now();
  const platform = opts.platform || process.platform;
  // Windows: one lazily-started, long-lived PowerShell helper shared by the
  // media and desktop tools (see lib/win). Created only on Windows.
  const winHelper = platform === 'win32'
    ? (opts.winHelper || createHelperClient({ spawn: opts.spawnImpl, env, log: (m) => { try { console.error(m); } catch { /* ignore */ } } }))
    : null;
  const caps = Array.isArray(opts.capabilities)
    ? opts.capabilities.slice()
    : defaultCapabilities({
      env, localAvailable: opts.localAvailable, codingAvailable: opts.codingAvailable,
      winDesktopAvailable: opts.winDesktopAvailable, linuxDesktopAvailable: opts.linuxDesktopAvailable, platform,
    });
  // Learn mode lives in the app (it owns the recorder and the on-screen
  // indicator); only advertise it when the app actually wired a controller
  // AND this machine can record (the Mac recorder is installed or buildable
  // here; Linux records through Electron itself).
  const learnAvailable = typeof opts.learnAvailable === 'function'
    ? opts.learnAvailable
    : () => learnRecorderAvailable({ env, platform });
  const learnImpl = opts.learnImpl && learnAvailable() ? opts.learnImpl : null;
  if (learnImpl && !caps.includes('learn_mode')) caps.push('learn_mode');
  const listenImpl = opts.listenImpl || null;
  if (listenImpl && !caps.includes('listen')) caps.push('listen');
  const spawnImpl = opts.spawnImpl || defaultSpawn;
  const runShellImpl = opts.runShellImpl || runShellCommand;
  // Windows routes the media wire tools and local_tool(desktop_control) to the
  // helper; Linux to the Electron/CLI media tools and xdotool; macOS keeps its
  // screencapture/sips + repo-Python implementations.
  const linuxMedia = platform === 'linux' && !opts.mediaImpl
    ? createLinuxMediaTools({ spawn: spawnImpl, env, capture: opts.linuxCapture, imageOps: opts.imageOps })
    : null;
  const mediaImpl = opts.mediaImpl
    || linuxMedia
    || (winHelper ? createWinMediaTools({ helper: winHelper, env }) : createMediaTools({ spawn: spawnImpl, env }));
  // Lazy: no browser / node process exists until the first browser call.
  const browserImpl = opts.browserImpl || createBrowserTools({ spawn: spawnImpl, env, platform });
  const httpImpl = opts.httpImpl || createHttpTools();
  const localImpl = opts.localImpl
    || (winHelper ? createWinLocalTools({ helper: winHelper })
      : (linuxMedia ? createLinuxLocalTools({ media: linuxMedia, spawn: spawnImpl, env }) : createLocalTools({ spawn: spawnImpl, env })));
  const codingImpl = opts.codingImpl || createCodingTools({ spawn: spawnImpl, env });
  // File transfer uses the same server address and session token this link
  // signs in with, so an upload/download is the person's own.
  const filesImpl = opts.filesImpl || createFileTools({
    getServerUrl: () => (typeof opts.getServerUrl === 'function' ? opts.getServerUrl() : ''),
    getToken: () => (typeof opts.getToken === 'function' ? opts.getToken() : ''),
  });

  function shutdownBrowser() {
    try { browserImpl.shutdown(); } catch { /* ignore */ }
  }

  let socket = null;
  let intentionalClose = false;
  let attempt = 0;
  let retryTimer = null;
  let heartbeatTimer = null;
  let silenceTimer = null;
  let lastFrameAt = 0;
  let phase = 'idle'; // idle | connecting | connected | auth-failed | locked | disabled | closed
  let lastError = null;
  let connectedAt = null;
  let deviceId = null;
  let authStop = null; // 'auth-failed' | 'locked' | null
  // The token string the server rejected. While the current token still
  // equals this, the link makes zero further attempts; a different token
  // (fresh sign-in) re-arms — and if that one fails too it re-latches on its
  // first rejection, so a bad token costs exactly one attempt.
  let authToken = null;
  let lastConnectToken = null; // token used by the most recent connect()
  let parked = false; // gave up fast retries; only slow probes remain
  let enabled = true;
  let started = false;

  function resolveDeviceId() {
    if (deviceId) return deviceId;
    const userData = String(opts.userDataDir || '').trim();
    // Pass userData as the "home" root so loadOrCreateDeviceId writes under
    // the app profile ({userData}/.aanya/device_id), not a shared ~/.aanya
    // that would collide across packaged + dev profiles on one machine.
    deviceId = loadOrCreateDeviceId(
      userData || undefined,
      opts.hostname || os.hostname(),
    );
    return deviceId;
  }

  function status() {
    return {
      transport: 'ws',
      enabled,
      running: Boolean(socket) || phase === 'connecting' || phase === 'connected',
      phase,
      deviceId,
      lastError,
      connectedAt,
      attempt,
      authStopped: isAuthLatched(),
      parked,
    };
  }

  function currentToken() {
    return String(
      (typeof opts.getToken === 'function' ? opts.getToken() : '') || '',
    ).trim();
  }

  /** True while the CURRENT token is the one the server rejected. */
  function isAuthLatched() {
    return Boolean(authStop) && currentToken() === authToken;
  }

  /**
   * Clear a latch only if the token actually changed. Same token => the latch
   * stays and no request may follow.
   */
  function rearmIfTokenChanged() {
    if (authStop && currentToken() !== authToken) {
      authStop = null;
      authToken = null;
    }
  }

  /** Latch an auth-class rejection for the token the socket was opened with. */
  function latchAuth(kind, message) {
    authStop = kind;
    authToken = lastConnectToken != null ? lastConnectToken : currentToken();
    phase = kind;
    parked = false;
    clearRetry();
    if (message) lastError = message;
  }

  function clearRetry() {
    if (retryTimer) {
      timers.clearTimeout(retryTimer);
      retryTimer = null;
    }
  }

  function clearHeartbeat() {
    if (heartbeatTimer) {
      timers.clearInterval(heartbeatTimer);
      heartbeatTimer = null;
    }
    if (silenceTimer) {
      timers.clearInterval(silenceTimer);
      silenceTimer = null;
    }
  }

  /** Drop the current socket as dead; its close handler reconnects. */
  function dropDeadSocket(reason) {
    const s = socket;
    if (!s) return;
    lastError = reason;
    log(`[device-link] ${reason} — reconnecting`);
    try {
      if (typeof s.terminate === 'function') s.terminate();
      else s.close();
    } catch { /* ignore */ }
  }

  function checkSilence() {
    if (!socket || intentionalClose) return;
    if (!lastFrameAt) return;
    if (now() - lastFrameAt > SILENCE_TIMEOUT_MS) {
      lastFrameAt = 0;
      dropDeadSocket(`no word from the server for ${Math.round(SILENCE_TIMEOUT_MS / 1000)}s`);
    }
  }

  function clearTimers() {
    clearRetry();
    clearHeartbeat();
  }

  function send(frame) {
    if (!socket || socket.readyState !== 1 /* OPEN */) return false;
    try {
      socket.send(JSON.stringify(frame));
      return true;
    } catch (err) {
      logError(`[device-link] send failed: ${(err && err.message) || err}`);
      return false;
    }
  }

  function hardOff() {
    return String(env.AANYA_DESKTOP_BRIDGE || '').trim() === '0';
  }

  function scheduleParkedProbe() {
    clearRetry();
    phase = 'error';
    lastError = `gave up after ${MAX_RECONNECT_ATTEMPTS} attempts — `
      + 'will retry on next sign-in or app restart';
    log(`[device-link] parked; next probe in ${PARKED_PROBE_MS}ms`);
    retryTimer = timers.setTimeout(() => {
      retryTimer = null;
      connect();
    }, PARKED_PROBE_MS);
  }

  function scheduleReconnect() {
    if (!enabled || intentionalClose || !started) return;
    if (authStop === 'auth-failed' || authStop === 'locked') {
      phase = authStop;
      return;
    }
    if (typeof opts.isSignedIn === 'function' && !opts.isSignedIn()) {
      phase = 'idle';
      return;
    }
    if (parked) {
      scheduleParkedProbe();
      return;
    }
    // `attempt` counts retries already scheduled, so this failure is connect
    // number attempt+1. At the cap: park instead of another fast retry.
    if (attempt + 1 >= MAX_RECONNECT_ATTEMPTS) {
      parked = true;
      logError(
        `[device-link] gave up after ${MAX_RECONNECT_ATTEMPTS} consecutive failed `
        + `connects; parked (one probe every ${Math.round(PARKED_PROBE_MS / 1000)}s)`,
      );
      scheduleParkedProbe();
      return;
    }
    attempt += 1;
    const retryInMs = backoffMs(attempt, randomFn);
    phase = 'closed';
    log(`[device-link] reconnect in ${retryInMs}ms (attempt ${attempt})`);
    retryTimer = timers.setTimeout(() => {
      retryTimer = null;
      connect();
    }, retryInMs);
  }

  function startHeartbeat() {
    clearHeartbeat();
    heartbeatTimer = timers.setInterval(() => {
      send({ type: 'heartbeat' });
    }, HEARTBEAT_INTERVAL_MS);
    silenceTimer = timers.setInterval(checkSilence, SILENCE_CHECK_MS);
  }

  async function onCall(frame) {
    const result = await executeCallWithWatchdog(frame, {
      runShellImpl,
      spawnImpl,
      capabilities: caps,
      mediaImpl,
      browserImpl,
      httpImpl,
      localImpl,
      codingImpl,
      learnImpl,
      listenImpl,
      filesImpl,
    });
    send(result);
  }

  function onMessage(data) {
    lastFrameAt = now();
    let frame;
    try {
      frame = JSON.parse(String(data));
    } catch {
      return;
    }
    if (!frame || typeof frame !== 'object') return;
    const kind = String(frame.type || '').trim();

    if (kind === 'hello_ack') {
      phase = 'connected';
      connectedAt = Date.now();
      attempt = 0;
      parked = false;
      lastError = null;
      authStop = null;
      authToken = null;
      startHeartbeat();
      log(`[device-link] connected as ${deviceId}`);
      return;
    }

    if (kind === 'ping') {
      send({ type: 'heartbeat' });
      return;
    }

    if (kind === 'error') {
      const err = String(frame.error || 'device link error').trim();
      lastError = err;
      logError(`[device-link] server error: ${err}`);
      // Auth-ish wording → stop reconnecting (server also closes with 4401).
      const lower = err.toLowerCase();
      if (
        lower.includes('unauthorized')
        || lower.includes('invalid token')
        || lower.includes('authentication')
        || lower.includes('not authenticated')
        || lower.includes('locked')
      ) {
        latchAuth(lower.includes('locked') ? 'locked' : 'auth-failed');
      }
      // Do not reconnect here — wait for the close event; authStop gates it.
      return;
    }

    if (kind === 'call') {
      // Fire-and-forget; never throw out of the frame handler.
      Promise.resolve(onCall(frame)).catch((err) => {
        try {
          send({
            type: 'result',
            id: String(frame.id || ''),
            ok: false,
            error: (err && err.message) || String(err),
          });
        } catch { /* ignore */ }
      });
      return;
    }
    // Unknown types: ignore (forward-compatible).
  }

  function connect() {
    clearRetry();
    if (!enabled || !started) {
      phase = 'disabled';
      return;
    }
    if (hardOff()) {
      enabled = false;
      phase = 'disabled';
      lastError = 'AANYA_DESKTOP_BRIDGE=0';
      return;
    }
    // A different token than the one that was rejected clears the latch and
    // gets exactly one attempt; the same token makes no attempt at all.
    rearmIfTokenChanged();
    if (authStop === 'auth-failed') {
      phase = 'auth-failed';
      return;
    }
    if (authStop === 'locked') {
      phase = 'locked';
      return;
    }
    if (typeof opts.isSignedIn === 'function' && !opts.isSignedIn()) {
      phase = 'idle';
      return;
    }

    const token = currentToken();
    const serverUrl = String(
      (typeof opts.getServerUrl === 'function' ? opts.getServerUrl() : '') || '',
    ).replace(/\/+$/, '');
    if (!token || !serverUrl) {
      phase = 'idle';
      lastError = token ? 'no serverUrl' : 'no session token';
      return;
    }

    let wsUrl;
    try {
      wsUrl = deviceWsUrl(serverUrl);
    } catch (err) {
      phase = 'error';
      lastError = (err && err.message) || 'bad serverUrl';
      scheduleReconnect();
      return;
    }

    intentionalClose = false;
    phase = 'connecting';
    lastConnectToken = token;
    resolveDeviceId();

    try {
      socket = new WsCtor(wsUrl, {
        headers: { Authorization: `Bearer ${token}` },
        handshakeTimeout: HANDSHAKE_TIMEOUT_MS,
      });
    } catch (err) {
      lastError = (err && err.message) || String(err);
      scheduleReconnect();
      return;
    }

    socket.on('open', () => {
      lastFrameAt = now();
      const hello = buildHelloFrame({
        deviceId: resolveDeviceId(),
        name: opts.hostname || os.hostname() || 'device',
        platform: opts.platform || process.platform || 'darwin',
        capabilities: caps,
        version: opts.appVersion || '0.0.0',
      });
      send(hello);
    });

    socket.on('message', (data) => {
      try {
        onMessage(data);
      } catch (err) {
        logError(`[device-link] message handler: ${(err && err.message) || err}`);
      }
    });

    // The HTTP upgrade itself was refused (a reverse proxy can answer
    // 401/403/429 instead of the server's accept-then-close 4401). ws then
    // reports close code 1006, which is indistinguishable from a network drop
    // — so read the status here. With a listener attached ws does NOT abort
    // the handshake itself, so we must destroy the request for every status.
    socket.on('unexpected-response', (...args) => {
      const res = args.find((a) => a && typeof a.statusCode === 'number');
      const status = res ? res.statusCode : 0;
      for (const a of args) {
        try { if (a && typeof a.destroy === 'function') a.destroy(); } catch { /* ignore */ }
        try { if (a && typeof a.abort === 'function') a.abort(); } catch { /* ignore */ }
      }
      if (isAuthStopStatus(status)) {
        latchAuth(
          status === 429 ? 'locked' : 'auth-failed',
          status === 429
            ? 'server is rate-limiting this device (handshake HTTP 429) — '
              + 'stopped retrying; sign in again to retry'
            : `authentication failed (handshake HTTP ${status}) — sign in again`,
        );
        logError(`[device-link] handshake rejected: ${lastError}`);
      } else {
        lastError = `handshake rejected: HTTP ${status || '?'}`;
      }
    });

    socket.on('close', (code) => {
      socket = null;
      clearHeartbeat();
      connectedAt = null;
      if (intentionalClose) {
        phase = 'closed';
        return;
      }
      if (isAuthStopCloseCode(code) || authStop) {
        const kind = code === 4408
          ? 'locked'
          : (code === 4401 || !authStop) ? 'auth-failed' : authStop;
        latchAuth(kind);
        lastError = lastError || (
          authStop === 'locked'
            ? 'account locked'
            : 'authentication failed'
        );
        return;
      }
      if (code === 4503) {
        lastError = 'server unavailable';
      }
      phase = 'closed';
      scheduleReconnect();
    });

    socket.on('error', (err) => {
      lastError = (err && err.message) || String(err);
      // close handler will fire and schedule reconnect (unless auth-stop).
    });
  }

  function stop() {
    intentionalClose = true;
    started = false;
    clearTimers();
    if (socket) {
      try {
        socket.close();
      } catch { /* ignore */ }
      try {
        if (typeof socket.terminate === 'function') socket.terminate();
      } catch { /* ignore */ }
      socket = null;
    }
    shutdownBrowser();
    phase = 'closed';
    connectedAt = null;
  }

  /**
   * Sync-ish teardown for quit / SIGTERM — no await, no orphan socket.
   * Same standard as the SSH tunnel kill path.
   */
  function stopNow() {
    intentionalClose = true;
    started = false;
    clearTimers();
    if (socket) {
      try {
        if (typeof socket.terminate === 'function') socket.terminate();
        else socket.close();
      } catch { /* ignore */ }
      socket = null;
    }
    shutdownBrowser();
    phase = 'closed';
    connectedAt = null;
  }

  function start() {
    if (hardOff()) {
      enabled = false;
      phase = 'disabled';
      lastError = 'AANYA_DESKTOP_BRIDGE=0';
      return status();
    }
    enabled = true;
    if (typeof opts.isSignedIn === 'function' && !opts.isSignedIn()) {
      phase = 'idle';
      lastError = 'not signed in';
      return status();
    }
    // A fresh start clears a prior auth-stop ONLY if the token changed (a new
    // sign-in). The same rejected token stays latched: connect() then makes no
    // request and just reports the honest phase.
    rearmIfTokenChanged();
    intentionalClose = false;
    started = true;
    attempt = 0;
    parked = false;
    clearRetry();
    if (socket) {
      // Already connecting/connected — leave it.
      return status();
    }
    connect();
    return status();
  }

  /** Drop the socket and reconnect with the current token (token refresh). */
  function reload() {
    if (!started) return status();
    intentionalClose = true;
    clearTimers();
    if (socket) {
      try { socket.close(); } catch { /* ignore */ }
      socket = null;
    }
    intentionalClose = false;
    rearmIfTokenChanged();
    attempt = 0;
    parked = false;
    connect();
    return status();
  }

  /**
   * The Mac just woke from sleep. The socket may be half-open and a retry may
   * be parked for minutes: drop it and connect again now. Auth latches stay.
   */
  function nudge(reason) {
    if (!started || !enabled || hardOff()) return status();
    if (isAuthLatched()) return status();
    attempt = 0;
    parked = false;
    if (socket) {
      dropDeadSocket(reason || 'woke from sleep');
      return status();
    }
    clearRetry();
    connect();
    return status();
  }

  return {
    start,
    stop,
    stopNow,
    reload,
    nudge,
    status,
    // Test seams
    _internals: {
      connect,
      send,
      onMessage,
      executeCall: (frame) => executeCall(frame, {
        runShellImpl,
        spawnImpl,
        capabilities: caps,
        mediaImpl,
        browserImpl,
        httpImpl,
        localImpl,
        codingImpl,
        learnImpl,
        listenImpl,
        filesImpl,
      }),
      getSocket: () => socket,
      getPhase: () => phase,
      checkSilence,
      setAuthStop: (v) => {
        authStop = v;
        authToken = v ? currentToken() : null;
      },
      CAPABILITIES: caps,
    },
  };
}

module.exports = {
  createDeviceLink,
  deviceWsUrl,
  backoffMs,
  buildHelloFrame,
  buildMacNotificationArgv,
  appleScriptQuoted,
  executeCall,
  executeCallWithWatchdog,
  isAuthStopCloseCode,
  isAuthStopStatus,
  isToolSupported,
  CAPABILITIES,
  MAC_ONLY_CAPABILITIES,
  WIN_HELPER_CAPABILITIES,
  LINUX_MEDIA_CAPABILITIES,
  PLATFORM_DROPS,
  defaultCapabilities,
  IMPLEMENTED_TOOLS,
  MIN_BACKOFF_MS,
  MAX_BACKOFF_MS,
  HEARTBEAT_INTERVAL_MS,
  SILENCE_TIMEOUT_MS,
  MAX_RECONNECT_ATTEMPTS,
  PARKED_PROBE_MS,
  AUTH_STOP_STATUSES,
  USE_SESSION_REFUSAL,
};
