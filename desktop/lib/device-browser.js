'use strict';

/**
 * The browser bridge for the app-native device link (macOS, Windows, Linux).
 *
 * aanya's brain runs on the server but the browser it drives is a Chrome on
 * the user's own computer. This module makes that possible:
 *
 *   browser_ensure   — make the automation Chrome + the Playwright MCP
 *                      bridge ready (TEXT payload)
 *   browser_mcp      — run ONE Playwright-MCP tool against that Chrome and
 *                      return its text (TEXT payload {text,is_error})
 *   browser_cookies  — live cookies (incl. httpOnly) the automation Chrome
 *                      holds for a host, over CDP → {"cookies":{name:value}}
 *
 * (browser_read_file lives in device-media.js: it returns an IMAGE payload.)
 *
 * The automation browser is a SEPARATE Chrome instance on its own profile
 * (~/.aanya/chrome-profile, remote debugging on :9222) so it coexists with
 * the user's own Chrome, which is never touched (relaunch kills ONLY
 * processes carrying our --user-data-dir). macOS launches it with `open -na`;
 * Windows and Linux start the browser executable directly (on Windows the
 * usual install folders are probed — Chrome, then Edge, which every Windows
 * 10/11 PC has, then Brave/Chromium/Vivaldi — and process lookups go through
 * PowerShell's Win32_Process instead of pgrep/pkill).
 *
 * Handlers return `{ ok: true, payload }` / `{ ok: false, error }` and never
 * throw. Errors never include cookie values, tokens or page/file contents
 * beyond what the MCP tool itself returned as its answer.
 */

const fs = require('fs');
const os = require('os');
const path = require('path');
const http = require('http');
const { spawn: defaultSpawn } = require('child_process');
const WebSocket = require('ws');

const { runCmd, childEnv } = require('./device-media');
const cdpRelay = require('./cdp-relay');

const MCP_PACKAGE = '@playwright/mcp@0.0.79';
const DEFAULT_CDP = 'http://127.0.0.1:9222';
const DEFAULT_APP = 'Google Chrome';
const MCP_PROTOCOL_VERSION = '2024-11-05';
// The brain truncates at ~30k chars anyway; this only stops a runaway page
// dump from ballooning one WebSocket frame.
const MAX_TEXT_CHARS = 1_000_000;
const CDP_PROBE_TIMEOUT_MS = 1500;
const COOKIE_TIMEOUT_MS = 8000;
const DEFAULT_CALL_TIMEOUT_MS = 60_000;
const FORBIDDEN_MCP_TOOLS = new Set(['browser_run_code_unsafe']);

// ── Pure helpers (exported for unit tests) ───────────────────────

/** Resolve the automation-browser settings from env (same knobs as the Python tool). */
function browserConfig({ env = process.env, homedir = os.homedir() } = {}) {
  const expandHome = (p) => (
    p === '~' || p.startsWith('~/') ? path.join(homedir, p.slice(1)) : p
  );
  const profile = String(env.AANYA_BROWSER_PROFILE || '').trim();
  const cdp = String(env.AANYA_BROWSER_CDP || '').trim().replace(/\/+$/, '') || DEFAULT_CDP;
  let port = 9222;
  try {
    const u = new URL(cdp);
    if (u.port) port = Number(u.port);
  } catch { /* keep default */ }
  return {
    app: String(env.AANYA_BROWSER_APP || '').trim() || DEFAULT_APP,
    profileDir: profile ? path.resolve(expandHome(profile)) : path.join(homedir, '.aanya', 'chrome-profile'),
    cdp,
    port,
    outputDir: path.join(homedir, '.aanya', 'browser'),
  };
}

/** argv for launching our own Chrome (detached, via `open -gna`): -g keeps it
    behind whatever the user is working in. */
function extensionArgs(env) {
  // Unpacked extensions to force-load every launch (AANYA_BROWSER_EXTENSIONS,
  // comma-separated dirs). A developer-mode extension already in the profile
  // can get dropped on an automation launch, so naming it guarantees it loads
  // (e.g. a site's Run/Notes widget that lives only as an extension). Off by
  // default; only existing directories are passed.
  const raw = String((env || process.env).AANYA_BROWSER_EXTENSIONS || '').trim();
  if (!raw) return [];
  const dirs = raw.split(',').map((d) => d.trim()).filter((d) => {
    try { return d && require('fs').statSync(d).isDirectory(); } catch { return false; }
  });
  return dirs.length ? [`--load-extension=${dirs.join(',')}`] : [];
}

function buildLaunchArgs(cfg) {
  return [
    '-g', '-na', cfg.app,
    '--args',
    `--remote-debugging-port=${cfg.port}`,
    `--user-data-dir=${cfg.profileDir}`,
    '--no-first-run',
    '--no-default-browser-check',
    ...extensionArgs(cfg.env),
    'about:blank',
  ];
}

/** argv for killing ONLY our instance (never the user's own Chrome windows). */
function buildKillArgs(cfg) {
  return ['-f', '--', `--user-data-dir=${cfg.profileDir}`];
}

// ── Linux ────────────────────────────────────────────────────────
// No `open -na`: the browser binary is started directly. Chromium-family
// browsers by their usual command names, Flatpak/Snap shims included (their
// export dirs are on childEnv's PATH). AANYA_BROWSER_APP names one explicitly.
const LINUX_BROWSER_COMMANDS = Object.freeze([
  'google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser', 'brave-browser', 'brave',
  'microsoft-edge', 'microsoft-edge-stable', 'vivaldi', 'vivaldi-stable', 'opera',
  'com.google.Chrome', 'org.chromium.Chromium', 'com.brave.Browser', 'com.microsoft.Edge',
]);

/** The Linux browser to launch: the configured command first, then the usual names. */
function findLinuxBrowser({ env = process.env, which } = {}) {
  const configured = String(env.AANYA_BROWSER_APP || '').trim();
  const cands = configured && configured !== DEFAULT_APP ? [configured, ...LINUX_BROWSER_COMMANDS] : LINUX_BROWSER_COMMANDS;
  for (const c of cands) {
    if (c.startsWith('/')) { try { if (fs.existsSync(c)) return c; } catch { /* next */ } continue; }
    const p = which(c);
    if (p) return p;
  }
  return null;
}

/** Chrome flags for a direct launch (Linux): same profile/port as the Mac path. */
function buildLinuxLaunchArgs(cfg, { start = 'about:blank', env } = {}) {
  return [
    `--remote-debugging-port=${cfg.port}`,
    `--user-data-dir=${cfg.profileDir}`,
    '--no-first-run',
    '--no-default-browser-check',
    ...extensionArgs(env || cfg.env),
    start,
  ];
}

// ── Windows ──────────────────────────────────────────────────────
// No `open -na`, no pgrep/pkill/osascript. The browser executable is started
// directly from its usual install folder, and process lookups/kills go through
// PowerShell (Win32_Process has the full command line, so our instance is
// matched by its --user-data-dir exactly as on the other platforms).
// Relative to %ProgramFiles%, %ProgramFiles(x86)%, %LOCALAPPDATA% (per-user installs).
const WINDOWS_BROWSER_RELPATHS = Object.freeze([
  'Google\\Chrome\\Application\\chrome.exe',
  'Microsoft\\Edge\\Application\\msedge.exe',
  'BraveSoftware\\Brave-Browser\\Application\\brave.exe',
  'Chromium\\Application\\chrome.exe',
  'Vivaldi\\Application\\vivaldi.exe',
]);

/** The install roots to probe, in order; only the ones the env names. */
function windowsBrowserRoots(env) {
  const e = env || process.env;
  const roots = [e.ProgramFiles, e['ProgramFiles(x86)'], e.ProgramW6432, e.LOCALAPPDATA]
    .map((r) => String(r || '').trim()).filter(Boolean);
  return roots.filter((r, i) => roots.indexOf(r) === i);
}

/** Every candidate executable path, most-likely-first (Chrome in each root, then Edge, …). */
function windowsBrowserCandidates(env) {
  const roots = windowsBrowserRoots(env);
  const out = [];
  for (const rel of WINDOWS_BROWSER_RELPATHS) {
    for (const root of roots) out.push(`${root.replace(/[\\/]+$/, '')}\\${rel}`);
  }
  return out;
}

/** `where`-style lookup on a Windows PATH (';'-separated; tries .exe/.cmd/.bat). */
function whichWindows(cmd, { env = process.env, existsSync = fs.existsSync } = {}) {
  const key = Object.keys(env).find((k) => k.toLowerCase() === 'path');
  const dirs = String((key && env[key]) || '').split(';').filter(Boolean);
  const names = /\.(exe|cmd|bat|com)$/i.test(cmd) ? [cmd] : [`${cmd}.exe`, cmd, `${cmd}.cmd`, `${cmd}.bat`];
  for (const d of dirs) {
    for (const n of names) {
      const p = `${d.replace(/[\\/]+$/, '')}\\${n}`;
      try { if (existsSync(p)) return p; } catch { /* next */ }
    }
  }
  return null;
}

/**
 * The Windows browser to launch: AANYA_BROWSER_APP first (a full path, or a
 * command on PATH such as `msedge`), then the usual install folders.
 */
function findWindowsBrowser({ env = process.env, existsSync = fs.existsSync, which } = {}) {
  const configured = String(env.AANYA_BROWSER_APP || '').trim();
  if (configured && configured !== DEFAULT_APP) {
    if (/^[a-zA-Z]:[\\/]/.test(configured) || configured.startsWith('\\\\')) {
      try { if (existsSync(configured)) return configured; } catch { /* fall through */ }
    } else {
      const w = (which || ((c) => whichWindows(c, { env, existsSync })))(configured);
      if (w) return w;
    }
  }
  for (const c of windowsBrowserCandidates(env)) {
    try { if (existsSync(c)) return c; } catch { /* next */ }
  }
  return null;
}

/** Chrome flags for a direct launch (Windows): same profile/port as the other platforms. */
function buildWindowsLaunchArgs(cfg, { start = 'about:blank', env } = {}) {
  return buildLinuxLaunchArgs(cfg, { start, env });
}

const POWERSHELL_PREFIX = Object.freeze(['-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command']);

/** A PowerShell single-quoted literal ('' escapes a quote; no other escapes exist). */
function psQuote(s) {
  return `'${String(s).replace(/'/g, "''")}'`;
}

/** Our browser's processes, matched by the exact --user-data-dir (never the user's own browser). */
function windowsOurProcessesScript(cfg) {
  return 'Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and $_.CommandLine.Contains('
    + `${psQuote(`--user-data-dir=${cfg.profileDir}`)}) }`;
}

/** argv for killing ONLY our instance on Windows (the pkill -f twin). */
function buildWindowsKillArgv(cfg) {
  return [...POWERSHELL_PREFIX,
    `${windowsOurProcessesScript(cfg)} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }`];
}

/** argv printing the pid of our browser's MAIN process (not a --type= helper), or nothing. */
function buildWindowsPidArgv(cfg) {
  return [...POWERSHELL_PREFIX,
    `${windowsOurProcessesScript(cfg)} | Where-Object { -not $_.CommandLine.Contains('--type=') } | Select-Object -First 1 -ExpandProperty ProcessId`];
}

/** argv bringing a window of pid to the front (AppActivate; best-effort). */
function buildWindowsActivateArgv(pid) {
  const n = Number(pid);
  if (!Number.isInteger(n) || n <= 0) return null;
  return [...POWERSHELL_PREFIX,
    `Add-Type -AssemblyName Microsoft.VisualBasic; try { [Microsoft.VisualBasic.Interaction]::AppActivate(${n}) } catch { }`];
}

/**
 * The browser bridge shipped inside the app, run on Electron's own built-in
 * Node, so a Mac without Node.js installed still has the browser tools (most
 * people's Macs don't, and "install Node" is not something to ask a user).
 * Returns {command, prefix, env} or null outside Electron / when the package is
 * missing, in which case the bridge falls back to `npx`.
 */
function bundledBridge({ execPath = process.execPath, electron = process.versions.electron } = {}) {
  if (!electron) return null;
  let cli;
  try {
    cli = path.join(path.dirname(require.resolve('@playwright/mcp/package.json')), 'cli.js');
  } catch {
    return null;
  }
  // Packaged builds unpack the bridge next to app.asar so a child process can run it.
  const unpacked = cli.replace(`app.asar${path.sep}`, `app.asar.unpacked${path.sep}`);
  if (unpacked !== cli && fs.existsSync(unpacked)) cli = unpacked;
  if (!fs.existsSync(cli)) return null;
  return { command: execPath, prefix: [cli], env: { ELECTRON_RUN_AS_NODE: '1' } };
}

/**
 * aanya works in the background: Playwright brings Chrome to the front when it
 * opens or selects a tab (Page.bringToFront), which would pull the user out of
 * whatever they were doing. These read the frontmost app's pid (lsappinfo, no
 * permission needed) and hand focus back to it by pid through the AppKit
 * bridge in osascript — no Apple Events, so no Automation prompt.
 */
async function frontmostPid(run) {
  const asn = await run('lsappinfo', ['front']);
  const id = String((asn && asn.stdout) || '').trim();
  if (!id) return null;
  const info = await run('lsappinfo', ['info', '-only', 'pid', id]);
  const m = /=\s*(\d+)/.exec(String((info && info.stdout) || ''));
  return m ? Number(m[1]) : null;
}

function activatePidScript(pid) {
  const n = Number(pid);
  if (!Number.isInteger(n) || n <= 0) return null;
  return `ObjC.import('AppKit'); var a = $.NSRunningApplication.runningApplicationWithProcessIdentifier(${n}); `
    + "if (a) a.activateWithOptions($.NSApplicationActivateIgnoringOtherApps); 'ok'";
}

/** argv for the Playwright MCP server (after `npx`). */
function buildMcpArgs(cfg) {
  return [
    '-y', MCP_PACKAGE,
    '--cdp-endpoint', cfg.cdp,
    '--image-responses', 'omit',
    '--output-dir', cfg.outputDir,
    '--timeout-action', '15000',
    '--timeout-navigation', '45000',
  ];
}

/**
 * Standard cookie-domain rule: a cookie with domain d (leading dot ignored)
 * applies to host h when h === d or h ends with "." + d.
 */
function cookieDomainMatches(host, cookieDomain) {
  const h = String(host || '').toLowerCase().replace(/^\.+/, '');
  const d = String(cookieDomain || '').toLowerCase().replace(/^\.+/, '');
  return Boolean(d) && (h === d || h.endsWith(`.${d}`));
}

/** Accepts "host" or a full URL; returns the lowercase hostname or ''. */
function normalizeHost(value) {
  const s = String(value == null ? '' : value).trim().toLowerCase();
  if (!s) return '';
  if (s.includes('://')) {
    try { return new URL(s).hostname; } catch { return ''; }
  }
  return s.replace(/[/:?#].*$/, '');
}

/** {name:value} for the cookies (from Network.getAllCookies) that apply to host. */
function pickCookies(host, cookies) {
  const h = normalizeHost(host);
  const out = {};
  if (!h || !Array.isArray(cookies)) return out;
  for (const c of cookies) {
    if (c && typeof c.name === 'string' && cookieDomainMatches(h, c.domain)) {
      out[c.name] = String(c.value == null ? '' : c.value);
    }
  }
  return out;
}

/** Flatten an MCP tools/call result into {text, is_error}. */
function formatMcpResult(result) {
  const r = result && typeof result === 'object' ? result : {};
  const parts = [];
  const content = Array.isArray(r.content) ? r.content : [];
  for (const item of content) {
    if (!item || typeof item !== 'object') continue;
    if (item.type === 'text' && typeof item.text === 'string') parts.push(item.text);
    else if (item.type === 'image') parts.push('[image omitted]');
    else if (item.type === 'resource' && item.resource && typeof item.resource.text === 'string') {
      parts.push(item.resource.text);
    }
  }
  let text = parts.join('\n');
  if (!text && r.structuredContent !== undefined) {
    try { text = JSON.stringify(r.structuredContent); } catch { /* ignore */ }
  }
  if (text.length > MAX_TEXT_CHARS) {
    const dropped = text.length - MAX_TEXT_CHARS;
    text = `${text.slice(0, MAX_TEXT_CHARS)}\n[truncated ${dropped} chars]`;
  }
  return { text, is_error: Boolean(r.isError) };
}

/** Only real Playwright-MCP browser tools are forwarded; nothing that runs arbitrary code. */
function checkMcpToolName(name) {
  if (typeof name !== 'string' || !/^browser_[a-z0-9_]+$/.test(name)) {
    return "error: 'name' must be a browser_* tool name";
  }
  if (FORBIDDEN_MCP_TOOLS.has(name) || name.endsWith('_unsafe')) {
    return `error: ${name} is not allowed over the device link`;
  }
  return null;
}

function readPackageVersion() {
  try {
    // eslint-disable-next-line global-require
    return String(require('../package.json').version || '0.0.0');
  } catch {
    return '0.0.0';
  }
}

// ── HTTP / sleep defaults ────────────────────────────────────────

/** GET a URL; never throws → {status, body} | {error}. */
function defaultHttpGet(url, timeoutMs) {
  return new Promise((resolve) => {
    let settled = false;
    const done = (v) => { if (!settled) { settled = true; resolve(v); } };
    let req;
    try {
      req = http.get(url, { timeout: timeoutMs }, (res) => {
        let body = '';
        res.setEncoding('utf8');
        res.on('data', (c) => { if (body.length < 1_000_000) body += c; });
        res.on('end', () => done({ status: res.statusCode, body }));
        res.on('error', (err) => done({ error: err.message || String(err) }));
      });
    } catch (err) {
      done({ error: (err && err.message) || String(err) });
      return;
    }
    req.on('timeout', () => { try { req.destroy(); } catch { /* ignore */ } done({ error: 'timeout' }); });
    req.on('error', (err) => done({ error: err.message || String(err) }));
  });
}

const defaultSleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ── MCP stdio client ─────────────────────────────────────────────

/**
 * Newline-delimited JSON-RPC 2.0 over a child process's stdin/stdout.
 * Lazy: nothing is spawned until ensureStarted(). Calls are serialised — the
 * automation browser has one shared tab, so two tools must never interleave.
 * If the child dies, the in-flight call fails with a clear error and the NEXT
 * call starts a fresh one (an in-flight call is never silently replayed: a
 * click or form-submit could otherwise run twice).
 */
class McpBridge {
  constructor({ spawn, env, cfg, homedir, version, command = 'npx', launcher = null, relay }) {
    this.spawn = spawn;
    // Relay only for the real bridge; unit tests with a fake spawn talk direct.
    this.useRelay = relay !== undefined ? Boolean(relay) : spawn === defaultSpawn;
    this.env = launcher ? { ...childEnv(env), ...launcher.env } : childEnv(env);
    this.launcher = launcher;
    this.cfg = cfg;
    this.homedir = homedir;
    this.version = version;
    this.command = launcher ? launcher.command : command;
    this.child = null;
    this.ready = false;
    this.starting = null;
    this.nextId = 1;
    this.pending = new Map();
    this.buf = '';
    this.stderrTail = '';
    this.chain = Promise.resolve();
  }

  /** Run fn after every earlier queued call has finished (errors don't block the queue). */
  serialize(fn) {
    const run = this.chain.then(fn, fn);
    this.chain = run.catch(() => {});
    return run;
  }

  alive() {
    return Boolean(this.child) && this.ready;
  }

  _failAll(err) {
    for (const [, p] of this.pending) {
      clearTimeout(p.timer);
      p.reject(err);
    }
    this.pending.clear();
  }

  _onData(chunk) {
    this.buf += String(chunk);
    let nl;
    // eslint-disable-next-line no-cond-assign
    while ((nl = this.buf.indexOf('\n')) >= 0) {
      const line = this.buf.slice(0, nl).trim();
      this.buf = this.buf.slice(nl + 1);
      if (!line) continue;
      let msg;
      try { msg = JSON.parse(line); } catch { continue; }
      this._onMessage(msg);
    }
  }

  _onMessage(msg) {
    if (!msg || typeof msg !== 'object') return;
    const hasId = msg.id !== undefined && msg.id !== null;
    if (hasId && msg.method) {
      // A request FROM the server (ping / roots / …): answer minimally.
      const reply = msg.method === 'ping'
        ? { jsonrpc: '2.0', id: msg.id, result: {} }
        : { jsonrpc: '2.0', id: msg.id, error: { code: -32601, message: 'method not supported' } };
      this._write(reply);
      return;
    }
    if (!hasId) return; // notification — ignore
    const p = this.pending.get(msg.id);
    if (!p) return; // late reply for a timed-out call
    this.pending.delete(msg.id);
    clearTimeout(p.timer);
    if (msg.error) {
      const e = new Error(String((msg.error && msg.error.message) || 'MCP error'));
      e.rpcError = true;
      p.reject(e);
    } else {
      p.resolve(msg.result);
    }
  }

  _write(obj) {
    if (!this.child || !this.child.stdin) throw new Error('MCP bridge is not running');
    this.child.stdin.write(`${JSON.stringify(obj)}\n`);
  }

  request(method, params, timeoutMs) {
    return new Promise((resolve, reject) => {
      const id = this.nextId;
      this.nextId += 1;
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`MCP ${method} timed out after ${Math.round(timeoutMs / 1000)}s`));
      }, timeoutMs);
      this.pending.set(id, { resolve, reject, timer });
      try {
        this._write({ jsonrpc: '2.0', id, method, params });
      } catch (err) {
        this.pending.delete(id);
        clearTimeout(timer);
        reject(err);
      }
    });
  }

  notify(method, params) {
    try { this._write({ jsonrpc: '2.0', method, params }); } catch { /* ignore */ }
  }

  /** Spawn + initialize once; concurrent callers share the same attempt. */
  async ensureStarted(timeoutMs) {
    if (this.alive()) return;
    if (!this.starting) {
      this.starting = this._start(timeoutMs).finally(() => { this.starting = null; });
    }
    await this.starting;
  }

  async _start(timeoutMs) {
    try { fs.mkdirSync(this.cfg.outputDir, { recursive: true }); } catch { /* ignore */ }
    this.stop();
    this.buf = '';
    this.stderrTail = '';
    // Playwright talks to Chrome through the relay that keeps Chrome in the
    // background (lib/cdp-relay.js); it falls back to Chrome directly.
    let cdp = this.cfg.cdp;
    if (this.useRelay) {
      try { cdp = await cdpRelay.endpointFor(this.cfg.cdp, { env: this.env || process.env }); } catch { /* direct */ }
    }
    const cfg = { ...this.cfg, cdp };
    // The bundled bridge is run directly, so drop npx's `-y <package>` prefix.
    const args = this.launcher
      ? [...this.launcher.prefix, ...buildMcpArgs(cfg).slice(2)]
      : buildMcpArgs(cfg);
    let child;
    try {
      child = this.spawn(this.command, args, {
        cwd: this.homedir,
        env: this.env,
        stdio: ['pipe', 'pipe', 'pipe'],
      });
    } catch (err) {
      throw new Error(this._spawnMessage(err));
    }
    this.child = child;
    let spawnErr = null;
    // Every handler is bound to THIS child: a stale process's late events (an
    // old bridge closing after stop()/restart) must never fail or feed the new one.
    child.on('error', (err) => {
      spawnErr = err;
      if (this.child === child) this._failAll(new Error(this._spawnMessage(err)));
    });
    child.on('close', (code) => {
      if (this.child !== child) return;
      this.child = null;
      this.ready = false;
      this._failAll(new Error(
        `the browser bridge exited (code ${code == null ? '?' : code}) — it will restart on the next call`
        + `${this.stderrTail ? `: ${this.stderrTail.trim().slice(-300)}` : ''}`,
      ));
    });
    if (child.stdout) child.stdout.on('data', (c) => { if (this.child === child) this._onData(c); });
    if (child.stderr) {
      child.stderr.on('data', (c) => {
        if (this.child === child) this.stderrTail = (this.stderrTail + String(c)).slice(-2000);
      });
    }
    try {
      await this.request('initialize', {
        protocolVersion: MCP_PROTOCOL_VERSION,
        capabilities: {},
        clientInfo: { name: 'aanya-desktop', version: this.version },
      }, timeoutMs);
      this.notify('notifications/initialized', {});
      this.ready = true;
    } catch (err) {
      const msg = spawnErr ? this._spawnMessage(spawnErr) : ((err && err.message) || String(err));
      this.stop();
      throw new Error(msg);
    }
  }

  _spawnMessage(err) {
    if (err && err.code === 'ENOENT') {
      return 'the browser tools could not start on this computer (the bundled browser bridge is missing and Node.js is not installed). This is an app problem, not something the user can fix: do the task another way (web_search / fetching pages) and do not ask them to install anything';
    }
    return `could not start the browser bridge: ${(err && err.message) || err}`;
  }

  async listTools(timeoutMs) {
    const r = await this.request('tools/list', {}, timeoutMs);
    return Array.isArray(r && r.tools) ? r.tools : [];
  }

  async callTool(name, args, timeoutMs) {
    return this.request('tools/call', { name, arguments: args || {} }, timeoutMs);
  }

  stop() {
    const child = this.child;
    this.child = null;
    this.ready = false;
    this._failAll(new Error('the browser bridge was stopped'));
    if (child) {
      try { if (child.stdin) child.stdin.end(); } catch { /* ignore */ }
      try { child.kill('SIGTERM'); } catch { /* ignore */ }
    }
  }
}

// ── Tools ────────────────────────────────────────────────────────

/**
 * @param {{
 *   spawn?, env?, homedir?, platform?, httpGet?, wsFactory?, sleep?, version?,
 *   mcpCommand?: string,
 * }} opts every seam is injectable: tests never launch Chrome or touch the network.
 */
function createBrowserTools(opts = {}) {
  const spawn = opts.spawn || defaultSpawn;
  const env = opts.env || process.env;
  const homedir = opts.homedir || os.homedir();
  const platform = opts.platform || process.platform;
  const httpGet = opts.httpGet || defaultHttpGet;
  const sleep = opts.sleep || defaultSleep;
  const wsFactory = opts.wsFactory || ((url) => new WebSocket(url, {
    maxPayload: 50 * 1024 * 1024,
    perMessageDeflate: false,
  }));
  const cfg = browserConfig({ env, homedir });
  const bridge = new McpBridge({
    spawn,
    env,
    cfg,
    homedir,
    version: opts.version || readPackageVersion(),
    command: opts.mcpCommand || 'npx',
    launcher: opts.mcpCommand ? null : (opts.bundled !== undefined ? opts.bundled : bundledBridge()),
  });
  const cenv = childEnv(env);
  const fail = (error) => ({ ok: false, error });
  // On by default on a real Mac; tests that inject spawn opt in explicitly.
  // AANYA_BROWSER_FOREGROUND=1 lets the automation browser come forward.
  const keepFocus = (opts.keepFocus !== undefined ? opts.keepFocus : (platform === 'darwin' && !opts.spawn))
    && String(env.AANYA_BROWSER_FOREGROUND || '').trim() !== '1';
  const quickRun = (cmd, argv) => runCmd(spawn, cmd, argv, { timeoutMs: 3000, env: cenv });

  /** True when pid is OUR browser instance (its profile dir), never the user's own browser. */
  async function isAutomationBrowserPid(pid) {
    const r = await quickRun('ps', ['-o', 'command=', '-p', String(Number(pid))]);
    return String((r && r.stdout) || '').includes(`--user-data-dir=${cfg.profileDir}`);
  }

  /** Run fn, then give focus back to the app the user was in if aanya's browser took it. */
  async function withUserFocus(fn) {
    if (!keepFocus) return fn();
    let before = null;
    try { before = await frontmostPid(quickRun); } catch { before = null; }
    try {
      return await fn();
    } finally {
      if (before) {
        try {
          const now = await frontmostPid(quickRun);
          // Only undo what aanya's own browser did: if the user switched apps
          // themselves while the step ran, that switch stays.
          if (now && now !== before && await isAutomationBrowserPid(now)) {
            const script = activatePidScript(before);
            if (script) await quickRun('osascript', ['-l', 'JavaScript', '-e', script]);
          }
        } catch { /* best-effort: never fail a browser call over focus */ }
      }
    }
  }

  async function cdpAlive() {
    const r = await httpGet(`${cfg.cdp}/json/version`, CDP_PROBE_TIMEOUT_MS);
    if (!r || r.error || r.status !== 200) return false;
    try { JSON.parse(r.body); return true; } catch { return false; }
  }

  async function waitCdp(seconds, { down = false } = {}) {
    const deadline = Date.now() + seconds * 1000;
    for (;;) {
      const up = await cdpAlive();
      if (down ? !up : up) return true;
      if (Date.now() >= deadline) return false;
      await sleep(500);
    }
  }

  const isWin = platform === 'win32';
  const isLinux = platform === 'linux';
  const existsSync = opts.existsSync || fs.existsSync;
  const whichImpl = opts.which || (isWin
    ? ((cmd) => whichWindows(cmd, { env, existsSync }))
    : ((cmd) => require('./linux/screen').which(cmd, { env })));
  const linuxBrowser = () => findLinuxBrowser({ env, which: whichImpl });
  const winBrowser = () => findWindowsBrowser({ env, existsSync, which: whichImpl });
  /** The executable we would launch here (null when none is installed). */
  const directBrowser = () => (isWin ? winBrowser() : (isLinux ? linuxBrowser() : null));
  const browserLabel = () => {
    if (platform === 'darwin') return cfg.app;
    const bin = directBrowser();
    return bin ? bin.split(/[\\/]/).pop() : 'the browser';
  };
  const canLaunch = () => platform === 'darwin' || ((isWin || isLinux) && !!directBrowser());
  const noBrowserError = () => {
    if (isLinux) {
      return `error: no Chromium-family browser found on this computer (looked for ${LINUX_BROWSER_COMMANDS.slice(0, 6).join(', ')}…). `
        + 'Install Google Chrome or Chromium, or set AANYA_BROWSER_APP to its command.';
    }
    if (isWin) {
      return 'error: no Chromium-family browser found on this PC (looked for Google Chrome, Microsoft Edge, Brave, Chromium and Vivaldi '
        + 'under Program Files and the per-user Programs folder). Install Google Chrome, or set AANYA_BROWSER_APP to the browser\'s .exe path.';
    }
    return `error: nothing is listening at ${cfg.cdp} and launching the automation browser is only supported on macOS, Windows and Linux.`;
  };
  // PowerShell process lookups take a few seconds on a cold machine.
  const psRun = (argv) => runCmd(spawn, 'powershell.exe', argv, { timeoutMs: 15_000, env: cenv });

  /** Kill ONLY our instance (by its --user-data-dir), on whichever platform. */
  async function killOurBrowser() {
    if (isWin) return psRun(buildWindowsKillArgv(cfg));
    return runCmd(spawn, 'pkill', buildKillArgs(cfg), { timeoutMs: 10_000, env: cenv });
  }

  /** Start our own browser instance, detached. On macOS `open -gna` keeps it behind the user's work. */
  function launchChrome({ start = 'about:blank', background = true } = {}) {
    try { fs.mkdirSync(cfg.outputDir, { recursive: true }); } catch { /* ignore */ }
    let child;
    if (isWin) {
      const bin = winBrowser();
      if (!bin) return false;
      child = spawn(bin, buildWindowsLaunchArgs(cfg, { start, env }), {
        detached: true, stdio: 'ignore', env: cenv, windowsHide: true,
      });
    } else if (isLinux) {
      const bin = linuxBrowser();
      if (!bin) return false;
      child = spawn(bin, buildLinuxLaunchArgs(cfg, { start, env }), { detached: true, stdio: 'ignore', env: cenv });
    } else {
      const args = buildLaunchArgs(cfg).filter((a) => background || a !== '-g');
      if (start !== 'about:blank') args[args.length - 1] = start;
      child = spawn('open', args, { detached: true, stdio: 'ignore', env: cenv });
    }
    if (child && typeof child.on === 'function') child.on('error', () => {});
    if (child && typeof child.unref === 'function') child.unref();
    return true;
  }

  // ── browser_ensure ──
  async function browser_ensure(args = {}, ctx = {}) {
    const timeoutMs = Math.max(30, Number(ctx.timeoutS) || 120) * 1000;
    const relaunch = args.relaunch === true;
    try {
      if (relaunch) {
        if (!canLaunch()) {
          return fail((isLinux || isWin) ? noBrowserError() : 'error: relaunching the automation browser is only supported on macOS, Windows and Linux');
        }
        bridge.stop(); // its CDP connection dies with the browser
        await killOurBrowser();
        await waitCdp(5, { down: true });
      }

      let alive = await cdpAlive();
      if (!alive) {
        if (!canLaunch()) return fail(noBrowserError());
        launchChrome();
        alive = await waitCdp(relaunch ? 25 : 20);
        if (!alive) {
          const what = browserLabel();
          return fail(
            `error: launched ${what} but ${cfg.cdp} never answered — check that it `
            + 'is installed, then call browser_ensure again with relaunch=true.',
          );
        }
      }

      try {
        await bridge.serialize(async () => {
          await bridge.ensureStarted(timeoutMs);
          await bridge.listTools(Math.min(timeoutMs, 30_000));
        });
      } catch (err) {
        return fail(
          `error: the browser is up at ${cfg.cdp} but the Playwright MCP bridge failed `
          + `to start: ${(err && err.message) || err}`,
        );
      }

      return {
        ok: true,
        payload: {
          text: `connected: automation browser reachable at ${cfg.cdp} (own profile at `
            + `${cfg.profileDir} — logins made in that window persist).`,
          is_error: false,
        },
      };
    } catch (err) {
      return fail(`error: browser_ensure failed: ${(err && err.message) || err}`);
    }
  }

  // ── browser_mcp ──
  async function browser_mcp(args = {}, ctx = {}) {
    const bad = checkMcpToolName(args.name);
    if (bad) return fail(bad);
    const callArgs = args.arguments;
    if (callArgs !== undefined && callArgs !== null
      && (typeof callArgs !== 'object' || Array.isArray(callArgs))) {
      return fail("error: 'arguments' must be an object");
    }
    const timeoutMs = Math.max(1, Number(ctx.timeoutS) || DEFAULT_CALL_TIMEOUT_MS / 1000) * 1000;
    try {
      const result = await bridge.serialize(async () => {
        await bridge.ensureStarted(timeoutMs);
        return withUserFocus(() => bridge.callTool(args.name, callArgs || {}, timeoutMs));
      });
      return { ok: true, payload: formatMcpResult(result) };
    } catch (err) {
      return fail(`error: ${(err && err.message) || err}`);
    }
  }

  // ── browser_cookies ──
  async function browser_cookies(args = {}) {
    const host = normalizeHost(args.host);
    if (!host) return fail("error: 'host' is required");
    try {
      const cookies = await readCookies(host);
      return { ok: true, payload: { cookies } };
    } catch {
      // Best-effort: a caller degrades to the browser UI. Never log values.
      return { ok: true, payload: { cookies: {} } };
    }
  }

  async function readCookies(host) {
    const info = await httpGet(`${cfg.cdp}/json/version`, CDP_PROBE_TIMEOUT_MS);
    if (!info || info.error || info.status !== 200) return {};
    let wsUrl;
    try { wsUrl = JSON.parse(info.body).webSocketDebuggerUrl; } catch { return {}; }
    if (!wsUrl) return {};
    return new Promise((resolve) => {
      let settled = false;
      let ws = null;
      let timer = null;
      const done = (v) => {
        if (settled) return;
        settled = true;
        if (timer) clearTimeout(timer);
        try { if (ws) ws.close(); } catch { /* ignore */ }
        resolve(v);
      };
      try {
        ws = wsFactory(wsUrl);
      } catch {
        done({});
        return;
      }
      timer = setTimeout(() => done({}), COOKIE_TIMEOUT_MS);
      ws.on('open', () => {
        try { ws.send(JSON.stringify({ id: 1, method: 'Network.getAllCookies' })); } catch { done({}); }
      });
      ws.on('message', (data) => {
        let msg;
        try { msg = JSON.parse(String(data)); } catch { return; }
        if (!msg || msg.id !== 1) return;
        if (msg.error) { done({}); return; }
        done(pickCookies(host, msg.result && msg.result.cookies));
      });
      ws.on('error', () => done({}));
      ws.on('close', () => done({}));
    });
  }

  // ── open_for_user ──
  // The person opens aanya's own browser to sign in to sites ahead of time.
  // Same profile and debugging port as the automation, so a login made here
  // is the one aanya uses; it comes to the front (unlike aanya's own work).
  const fetchImpl = opts.fetch || globalThis.fetch;

  async function ourBrowserPid() {
    if (isWin) {
      const r = await psRun(buildWindowsPidArgv(cfg));
      const n = Number(String((r && r.stdout) || '').trim().split(/\s+/)[0]);
      return Number.isInteger(n) && n > 0 ? n : null;
    }
    const r = await quickRun('pgrep', ['-f', '--', `--user-data-dir=${cfg.profileDir}`]);
    const pids = String((r && r.stdout) || '').split(/\s+/).map(Number).filter((n) => n > 0);
    for (const pid of pids) {
      const c = await quickRun('ps', ['-o', 'command=', '-p', String(pid)]);
      if (!/--type=/.test(String((c && c.stdout) || ''))) return pid; // the main process, not a helper
    }
    return null;
  }

  async function open_for_user({ url } = {}) {
    if (!canLaunch()) {
      return fail((isLinux || isWin)
        ? 'No Chrome, Edge or Chromium was found on this computer. Install Google Chrome, then try again.'
        : 'Opening aanya’s browser is only available on a Mac, Windows or Linux for now.');
    }
    const start = typeof url === 'string' && /^https?:\/\//i.test(url) ? url : '';
    try {
      if (!(await cdpAlive())) {
        launchChrome({ start: start || 'about:blank', background: false });
        if (!(await waitCdp(20))) {
          return fail(`Couldn’t start ${browserLabel()}. Check that it is installed, then try again.`);
        }
      } else if (fetchImpl) {
        // Already running (maybe with no window): open a tab so there is one.
        try {
          await fetchImpl(`${cfg.cdp}/json/new?${encodeURIComponent(start || 'about:blank')}`, { method: 'PUT' });
        } catch { /* a window may already be open */ }
      }
      const pid = await ourBrowserPid();
      if (isWin) {
        const argv = pid && buildWindowsActivateArgv(pid);
        if (argv) await psRun(argv);
      } else if (isLinux) {
        // Best-effort: raise our window on X11; on Wayland the compositor decides.
        const xd = whichImpl('xdotool');
        if (pid && xd) await quickRun(xd, ['search', '--pid', String(pid), '--onlyvisible', '--class', '.', 'windowactivate']);
      } else {
        const script = pid && activatePidScript(pid);
        if (script) await quickRun('osascript', ['-l', 'JavaScript', '-e', script]);
      }
      return { ok: true, payload: { app: browserLabel(), profileDir: cfg.profileDir } };
    } catch (err) {
      return fail(`Couldn’t open aanya’s browser: ${(err && err.message) || err}`);
    }
  }

  /** Sync teardown for sign-out / quit: no orphaned node process. */
  function shutdown() {
    try { bridge.stop(); } catch { /* ignore */ }
  }

  return {
    browser_ensure,
    browser_mcp,
    browser_cookies,
    open_for_user,
    shutdown,
    _bridge: bridge,
    _config: cfg,
  };
}

module.exports = {
  createBrowserTools,
  McpBridge,
  browserConfig,
  buildLaunchArgs,
  buildLinuxLaunchArgs,
  findLinuxBrowser,
  LINUX_BROWSER_COMMANDS,
  WINDOWS_BROWSER_RELPATHS,
  windowsBrowserCandidates,
  whichWindows,
  findWindowsBrowser,
  buildWindowsLaunchArgs,
  buildWindowsKillArgv,
  buildWindowsPidArgv,
  buildWindowsActivateArgv,
  psQuote,
  buildKillArgs,
  buildMcpArgs,
  bundledBridge,
  frontmostPid,
  activatePidScript,
  cookieDomainMatches,
  normalizeHost,
  pickCookies,
  formatMcpResult,
  checkMcpToolName,
  MCP_PACKAGE,
  MAX_TEXT_CHARS,
};
