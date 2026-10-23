'use strict';

/**
 * Device bridge for the packaged Electron app.
 *
 * While signed in, this module:
 *   1. Serves a loopback-only HTTP shell bridge (127.0.0.1, random port).
 *   2. Opens a reverse SSH tunnel so aanya-server can reach that port.
 *   3. Registers + heartbeats with the server as a live device owned by
 *      the signed-in user.
 *
 * Why Electron owns this (not just the Python client): the shipped app is
 * what Harsh actually leaves running — without a bridge here, the server's
 * `device_remote` tool always sees "No devices currently connected" and
 * every Mac-local tool runs in Mumbai instead.
 *
 * Security notes (deliberate, not accidental):
 *   - The HTTP port binds ONLY 127.0.0.1. It is reachable from the server
 *     ONLY through the reverse SSH tunnel that the server itself terminates
 *     on its own loopback — never a public port.
 *   - Auth on every request uses a per-process bridge_secret (never written
 *     to disk, never logged, never sent to the renderer). The app's session
 *     / legacy token authenticates register/heartbeat to the server; the
 *     bridge_secret authenticates the server back to this bridge.
 *   - Host-key checking uses a dedicated ~/.aanya/bridge_known_hosts file
 *     (never ~/.ssh/known_hosts) and NEVER StrictHostKeyChecking=no. Spot
 *     instance replacement rotates the host key under a stable EIP; see
 *     decideHostKeyAction() for the deliberate rotate-vs-refuse tradeoff.
 *
 * Pure Node: no Electron import. Electron-specific values (signed-in state,
 * server URL, token) are injected by main.js. Failures never throw into
 * the app — every path is caught and surfaced via status().
 */

const crypto = require('crypto');
const fs = require('fs');
const http = require('http');
const https = require('https');
const os = require('os');
const path = require('path');
const { spawn: defaultSpawn, execFileSync } = require('child_process');
const { URL } = require('url');

const DEFAULT_RUN_TIMEOUT_S = 60;
const DEFAULT_SERVER_BRIDGE_PORT = 43210;
const DEFAULT_HEARTBEAT_S = 20;
const DEFAULT_SSH_USER = 'ubuntu';
const DEFAULT_SSH_KEY = '~/.ssh/aanya_bridge';
const CANDIDATE_PORT_COUNT = 10;
const TUNNEL_GRACE_MS = 4000;
const TUNNEL_RETRY_BASE_MS = 10_000;
const TUNNEL_RETRY_MAX_MS = 60_000;
// Bounded transient retries. After this many CONSECUTIVE transient failures
// (network error / 5xx / dead tunnel) the bridge PARKS: no fast retries at
// all, only one slow probe per PARKED_PROBE_MS. Tradeoff (deliberate): a
// long outage costs at most 1 request / 5 min instead of a retry storm, and
// the device still self-heals without user action once the server is back —
// at the price of up to 5 min extra reconnect latency after a very long
// outage. Auth-class failures never park-and-probe; see AUTH_STOP_STATUSES.
const MAX_TRANSIENT_RETRIES = 20;
const PARKED_PROBE_MS = 300_000;
// HTTP statuses that mean "this token is not getting through" — 401/403 are
// a rejected session; 429 is the server's IP lockout / rate limit. Retrying
// through any of them only deepens the lockout, so the bridge latches.
const AUTH_STOP_STATUSES = Object.freeze([401, 403, 429]);
const MAX_BODY_BYTES = 256 * 1024;
const MAX_OUTPUT_BYTES = 1024 * 1024;
const FORWARD_FAIL_RE =
  /remote port forwarding failed|forwarding failed|Address already in use/i;
const WATCHDOG_POLL_MS = 3000;
const DEATH_SIGNALS = ['SIGTERM', 'SIGINT', 'SIGHUP'];

// ── Process-death teardown (orphan-ssh guard) ─────────────────────
//
// Electron does not reliably run before-quit/will-quit on SIGTERM (e.g.
// `pkill -TERM`), and never reaps detached children. The reverse SSH tunnel
// is spawned detached, so without an explicit kill it survives as an orphan
// and holds the server's fixed bridge port. Handlers below SIGKILL the
// tunnel synchronously (no await, no network). A separate parent-watchdog
// covers SIGKILL of the app itself, where no handler runs at all.

let _deathHandlersInstalled = false;
const _deathHandlerRefs = []; // [{ event, fn }, ...] for test teardown
const _liveCleanups = new Set();

/**
 * Synchronously SIGKILL an ssh (or any) child. Safe with null / missing kill.
 * Does not await, does not touch the network — for signal/`exit` handlers.
 */
function killTunnelNow(proc) {
  if (!proc) return;
  try {
    if (typeof proc.kill === 'function') proc.kill('SIGKILL');
  } catch {
    /* ignore */
  }
  try {
    if (proc.pid) process.kill(-proc.pid, 'SIGKILL');
  } catch {
    /* ignore — process group may already be gone or not exist */
  }
}

/**
 * Build argv for the parent-death watchdog. Pids are numeric only — never
 * shell-interpolated strings — so there is no quoting hazard.
 *
 * Tradeoff (deliberate): one extra short-lived node process per tunnel so an
 * orphaned ssh cannot hold the server's bridge port after the app is gone
 * (including hard SIGKILL, where signal handlers never run). Reaped on
 * normal stop() alongside the tunnel.
 *
 * @returns {{ command: string, args: string[] }}
 */
function parentWatchdogArgs(appPid, sshPid) {
  const a = Number(appPid);
  const s = Number(sshPid);
  // Inline script: poll until app pid is gone, then SIGKILL the ssh child.
  const script =
    'var a=' + a + ',s=' + s + ';'
    + 'setInterval(function(){'
    + 'try{process.kill(a,0)}catch(e){'
    + 'try{process.kill(s,"SIGKILL")}catch(x){}'
    + 'try{process.kill(-s,"SIGKILL")}catch(y){}'
    + 'process.exit(0)'
    + '}'
    + '},' + WATCHDOG_POLL_MS + ');';
  return { command: process.execPath, args: ['-e', script] };
}

/**
 * Spawn the parent-death watchdog. Returns the ChildProcess or null.
 * Uses spawnImpl when provided (tests stub this).
 */
function spawnParentWatchdog(appPid, sshPid, spawnImpl) {
  const a = Number(appPid);
  const s = Number(sshPid);
  if (!Number.isFinite(a) || !Number.isFinite(s) || a <= 0 || s <= 0) return null;
  const spawn = spawnImpl || defaultSpawn;
  const { command, args } = parentWatchdogArgs(a, s);
  try {
    const child = spawn(command, args, {
      detached: true,
      stdio: 'ignore',
      env: process.env,
    });
    if (child && typeof child.unref === 'function') child.unref();
    return child;
  } catch {
    return null;
  }
}

function _runLiveCleanups() {
  for (const fn of [..._liveCleanups]) {
    try { fn(); } catch { /* ignore */ }
  }
}

function ensureDeathHandlers() {
  if (_deathHandlersInstalled) return;
  _deathHandlersInstalled = true;

  const onSignal = () => {
    _runLiveCleanups();
    // process.once replaces Node's default terminate — exit ourselves after
    // the sync kill so we don't hang as a zombie Electron.
    try { process.exit(0); } catch { /* ignore */ }
  };
  for (const sig of DEATH_SIGNALS) {
    process.once(sig, onSignal);
    _deathHandlerRefs.push({ event: sig, fn: onSignal });
  }
  const onExit = () => {
    _runLiveCleanups();
  };
  process.once('exit', onExit);
  _deathHandlerRefs.push({ event: 'exit', fn: onExit });
}

/** Test-only: remove handlers we installed and reset the once-guard. */
function _testing_removeDeathHandlers() {
  for (const { event, fn } of _deathHandlerRefs) {
    try { process.removeListener(event, fn); } catch { /* ignore */ }
  }
  _deathHandlerRefs.length = 0;
  _deathHandlersInstalled = false;
  _liveCleanups.clear();
}

function _testing_deathHandlersInstalled() {
  return _deathHandlersInstalled;
}

// ── Pure / lightly-I/O helpers (exported for unit tests) ─────────

function aanyaDir(homeDir) {
  const home = homeDir || os.homedir();
  return path.join(home, '.aanya');
}

/** Same on-disk id path the Python bridge uses, so both halves agree. */
function deviceIdFile(homeDir) {
  return path.join(aanyaDir(homeDir), 'device_id');
}

function bridgeKnownHostsFile(homeDir) {
  return path.join(aanyaDir(homeDir), 'bridge_known_hosts');
}

/**
 * Stable per-device id, kept in the same file across app restarts.
 * Creates ~/.aanya/device_id as `<hostname>-<8 hex>` (mode 0600) when absent.
 * Falls back to hostname-only if the file cannot be written — never throws.
 */
function loadOrCreateDeviceId(homeDir, hostname) {
  const host = String(hostname || os.hostname() || 'unknown-device').trim() || 'unknown-device';
  const file = deviceIdFile(homeDir);
  try {
    if (fs.existsSync(file)) {
      const existing = fs.readFileSync(file, 'utf8').trim();
      if (existing) return existing;
    }
  } catch {
    /* fall through to create */
  }
  const newId = `${host}-${crypto.randomBytes(4).toString('hex')}`;
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, newId + '\n', { encoding: 'utf8', mode: 0o600 });
    try {
      fs.chmodSync(file, 0o600);
    } catch {
      /* best-effort */
    }
    return newId;
  } catch {
    return host;
  }
}

/** base, base+1, … base+(n-1) — collision candidates for the reverse-forward. */
function candidateRemotePorts(base, n) {
  const start = Number(base) || DEFAULT_SERVER_BRIDGE_PORT;
  const count = Math.max(1, Number(n) || CANDIDATE_PORT_COUNT);
  const out = [];
  for (let i = 0; i < count; i += 1) out.push(start + i);
  return out;
}

function parseForwardFailure(stderr) {
  const text = String(stderr || '');
  if (!text) return false;
  return FORWARD_FAIL_RE.test(text);
}

/**
 * Decide what to do when the offered SSH host key differs from what we have.
 *
 * aanya-server runs on an AWS SPOT instance: when AWS replaces it the SSH
 * host key changes while the Elastic IP stays the same.
 * `StrictHostKeyChecking=accept-new` is NOT enough (it only accepts a host
 * with NO existing entry) — that's exactly why tunnels fail with
 * "REMOTE HOST IDENTIFICATION HAS CHANGED".
 *
 * Tradeoff, deliberate:
 *   - No pin + not strict → 'rotate' that ONE host's entry in our dedicated
 *     known_hosts (TOFU-with-rotation for the spot-replacement case). We log
 *     both fingerprints loudly so a real MITM would still leave an audit trail.
 *   - Pin set + offered matches pin → 'rotate' (expected, intentional).
 *   - Pin set + offered mismatches → 'refuse' (never auto-trust an arbitrary cert).
 *   - strict=1 + changed → 'refuse'.
 * Never returns an action that would disable host-key checking globally.
 *
 * @returns {{ action: 'ok'|'accept-new'|'rotate'|'refuse', reason: string }}
 */
function decideHostKeyAction({
  pinnedFingerprint,
  existingFingerprint,
  offeredFingerprint,
  strict,
} = {}) {
  const offered = _normFp(offeredFingerprint);
  const existing = _normFp(existingFingerprint);
  const pinned = _normFp(pinnedFingerprint);
  const isStrict = _truthy(strict);

  if (!offered) {
    return { action: 'refuse', reason: 'no offered host key fingerprint' };
  }
  if (existing && offered === existing) {
    return { action: 'ok', reason: 'offered matches existing entry' };
  }
  if (!existing) {
    return { action: 'accept-new', reason: 'no existing entry — trust on first use for this host' };
  }
  // existing is set and differs from offered from here on.
  if (isStrict) {
    return {
      action: 'refuse',
      reason: `host key changed under AANYA_BRIDGE_SSH_STRICT=1 (had ${existing}, offered ${offered})`,
    };
  }
  if (pinned) {
    if (offered === pinned) {
      return {
        action: 'rotate',
        reason: `offered matches pinned fingerprint ${pinned} — rotating dedicated known_hosts entry`,
      };
    }
    return {
      action: 'refuse',
      reason:
        `pinned fingerprint mismatch (pinned ${pinned}, offered ${offered}, had ${existing}) — `
        + 'possible MITM; verify the host or update AANYA_BRIDGE_SSH_HOST_FINGERPRINT',
    };
  }
  return {
    action: 'rotate',
    reason:
      `host key changed with no pin (had ${existing}, offered ${offered}) — `
      + 'rotating dedicated known_hosts entry (spot replacement); set '
      + 'AANYA_BRIDGE_SSH_HOST_FINGERPRINT to pin',
  };
}

function _normFp(fp) {
  if (fp == null) return '';
  let s = String(fp).trim();
  if (!s) return '';
  // ssh-keygen -lf prints "256 SHA256:xxx …" — accept bare or prefixed.
  const m = s.match(/SHA256:[A-Za-z0-9+/=]+/);
  if (m) return m[0];
  if (/^[A-Za-z0-9+/=]+$/.test(s) && !s.startsWith('SHA256:')) {
    return `SHA256:${s}`;
  }
  return s;
}

function _truthy(v) {
  if (v === true || v === 1) return true;
  const s = String(v == null ? '' : v).trim().toLowerCase();
  return s === '1' || s === 'true' || s === 'yes' || s === 'on';
}

function _falsyOff(v) {
  const s = String(v == null ? '' : v).trim().toLowerCase();
  return s === '0' || s === 'false' || s === 'no' || s === 'off';
}

/**
 * Timing-safe bearer check. Accepts Authorization: Bearer <t> or X-Aanya-Token.
 * Returns false (never throws) on missing/mismatched/length-differing tokens.
 */
function isAuthorizedHeader(headers, expectedSecret) {
  const expected = String(expectedSecret || '');
  if (!expected) return false;
  const h = headers || {};
  const auth = String(h.authorization || h.Authorization || '');
  let supplied = '';
  if (/^bearer\s+/i.test(auth)) {
    supplied = auth.replace(/^bearer\s+/i, '').trim();
  } else {
    supplied = String(h['x-aanya-token'] || h['X-Aanya-Token'] || '').trim();
  }
  if (!supplied) return false;
  const a = Buffer.from(supplied, 'utf8');
  const b = Buffer.from(expected, 'utf8');
  if (a.length !== b.length) return false;
  try {
    return crypto.timingSafeEqual(a, b);
  } catch {
    return false;
  }
}

function sshArgs({
  remotePort,
  localPort,
  user,
  host,
  keyPath,
  knownHostsPath,
} = {}) {
  return [
    'ssh',
    '-N',
    '-T',
    '-R',
    `${remotePort}:127.0.0.1:${localPort}`,
    `${user}@${host}`,
    '-i',
    keyPath,
    '-o',
    'IdentitiesOnly=yes',
    '-o',
    'BatchMode=yes',
    '-o',
    'ServerAliveInterval=15',
    '-o',
    'ServerAliveCountMax=3',
    '-o',
    'ExitOnForwardFailure=yes',
    '-o',
    'ForwardAgent=no',
    '-o',
    `UserKnownHostsFile=${knownHostsPath}`,
    '-o',
    'StrictHostKeyChecking=accept-new',
  ];
}

/**
 * Jittered delay for the tunnel retry loop. baseMs is the (already grown)
 * un-jittered backoff, clamped to TUNNEL_RETRY_MAX_MS; jitter adds 0–30% on
 * top so many clients that lost the server together do not retry in
 * lockstep. randomFn()==0 returns exactly the clamped base. Transient
 * failures ONLY — auth failures never use backoff, they latch.
 */
function jitteredBackoffMs(baseMs, randomFn) {
  const rnd = typeof randomFn === 'function' ? randomFn : Math.random;
  const n = Number(baseMs);
  const base = Math.min(
    TUNNEL_RETRY_MAX_MS,
    Math.max(1, Number.isFinite(n) && n > 0 ? n : TUNNEL_RETRY_BASE_MS),
  );
  const r = Math.min(1, Math.max(0, Number(rnd()) || 0));
  return base + Math.floor(r * base * 0.3);
}

/** True for HTTP statuses on which the bridge must stop and latch. */
function isAuthStopStatus(status) {
  return AUTH_STOP_STATUSES.includes(Number(status));
}

/** Honest, user-facing reason for an auth-class stop. */
function authStopMessage(status, where) {
  const s = Number(status);
  if (s === 429) {
    return (
      `server is rate-limiting this device (${where} HTTP 429) — `
      + 'stopped retrying; sign in again to retry'
    );
  }
  return `session expired — sign in again (${where} HTTP ${s})`;
}

function buildRegisterBody({ deviceId, bridgePort, name, bridgeSecret, platform }) {
  return {
    device_id: String(deviceId || ''),
    bridge_port: Number(bridgePort),
    name: String(name || ''),
    bridge_secret: String(bridgeSecret || ''),
    platform: String(platform || process.platform || ''),
  };
}

function buildAuthHeaders(appToken) {
  return {
    Authorization: `Bearer ${String(appToken || '')}`,
    'Content-Type': 'application/json',
    Accept: 'application/json',
  };
}

function hostnameFromServerUrl(serverUrl) {
  try {
    const u = new URL(String(serverUrl || '').trim());
    return u.hostname || '';
  } catch {
    return '';
  }
}

function resolveSshHost(env, serverUrl) {
  const e = env || process.env;
  const explicit = String(e.AANYA_BRIDGE_SSH_HOST || '').trim();
  if (explicit) return explicit;
  return hostnameFromServerUrl(serverUrl);
}

function resolveSshUser(env) {
  const e = env || process.env;
  return String(e.AANYA_BRIDGE_SSH_USER || '').trim() || DEFAULT_SSH_USER;
}

function resolveSshKeyPath(env, homeDir) {
  const e = env || process.env;
  const raw = String(e.AANYA_BRIDGE_SSH_KEY || '').trim() || DEFAULT_SSH_KEY;
  if (raw.startsWith('~')) {
    const home = homeDir || os.homedir();
    return path.join(home, raw.slice(1).replace(/^\//, ''));
  }
  return path.resolve(raw);
}

function resolveBaseRemotePort(env) {
  const e = env || process.env;
  const raw = String(e.AANYA_BRIDGE_SERVER_PORT || '').trim();
  if (!raw) return DEFAULT_SERVER_BRIDGE_PORT;
  const n = Number(raw);
  return Number.isFinite(n) && n > 0 && n <= 65535 ? Math.floor(n) : DEFAULT_SERVER_BRIDGE_PORT;
}

function resolveHeartbeatSeconds(env) {
  const e = env || process.env;
  const raw = String(e.AANYA_BRIDGE_HEARTBEAT || '').trim();
  if (!raw) return DEFAULT_HEARTBEAT_S;
  const n = Number(raw);
  return Number.isFinite(n) && n >= 5 ? n : DEFAULT_HEARTBEAT_S;
}

function truncateOutput(buf, maxBytes) {
  const b = Buffer.isBuffer(buf) ? buf : Buffer.from(String(buf || ''), 'utf8');
  if (b.length <= maxBytes) return b.toString('utf8');
  return b.slice(0, maxBytes).toString('utf8') + `\n…[truncated ${b.length - maxBytes} bytes]`;
}

/**
 * argv + spawn options for a shell command, per platform. On macOS/Linux a
 * detached `/bin/sh -c` so the WHOLE process group can be killed with
 * process.kill(-pid); on Windows `cmd.exe /d /s /c` (ComSpec), hidden window,
 * killed with taskkill /T (process.kill(-pid) is a no-op there).
 */
function shellSpawnSpec(command, platform = process.platform, env = process.env) {
  if (platform === 'win32') {
    // PowerShell is the Windows workhorse (full .NET/COM/WMI, winget, services,
    // registry, clipboard, window management) and still runs the cmd-style
    // one-liners a model tends to write (dir, cd, type…). AANYA_WIN_SHELL=cmd
    // restores plain cmd.exe for anyone who needs it.
    const useCmd = String(env.AANYA_WIN_SHELL || '').trim().toLowerCase() === 'cmd';
    if (useCmd) {
      const comspec = env.ComSpec || env.COMSPEC || 'cmd.exe';
      return {
        file: comspec,
        args: ['/d', '/s', '/c', String(command)],
        options: { windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'], env },
        win: true,
        shell: 'cmd',
      };
    }
    return {
      file: 'powershell.exe',
      args: ['-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command', String(command)],
      options: { windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'], env },
      win: true,
      shell: 'powershell',
    };
  }
  return {
    file: '/bin/sh',
    args: ['-c', String(command)],
    options: { detached: true, stdio: ['ignore', 'pipe', 'pipe'], env },
    win: false,
    shell: 'sh',
  };
}

/** Kill a spawned shell child's whole tree, per platform. */
function killShellTree(child, win, spawn) {
  if (!child || !child.pid) return;
  if (win) {
    try {
      spawn('taskkill', ['/pid', String(child.pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' });
      return;
    } catch { /* fall through to child.kill */ }
    try { child.kill(); } catch { /* ignore */ }
    return;
  }
  try {
    process.kill(-child.pid, 'SIGKILL');
  } catch {
    try { child.kill('SIGKILL'); } catch { /* ignore */ }
  }
}

/**
 * Run a shell command with a hard timeout; kill the WHOLE process tree on
 * expiry so a backgrounded child cannot outlive the call — mirrors
 * orchestrator/bounded_subprocess.py. Cross-platform: `/bin/sh -c` +
 * process-group kill on macOS/Linux, `cmd.exe /c` + taskkill on Windows.
 */
function runShellCommand(command, timeoutSeconds, spawnImpl, platform = process.platform) {
  const spawn = spawnImpl || defaultSpawn;
  const timeoutS = Math.max(1, Number(timeoutSeconds) || DEFAULT_RUN_TIMEOUT_S);
  const spec = shellSpawnSpec(command, platform);
  return new Promise((resolve) => {
    let stdout = Buffer.alloc(0);
    let stderr = Buffer.alloc(0);
    let settled = false;
    let timedOut = false;
    let child;
    try {
      child = spawn(spec.file, spec.args, spec.options);
    } catch (err) {
      resolve({
        stdout: '',
        stderr: (err && err.message) || String(err),
        exit_code: -1,
        timed_out: false,
      });
      return;
    }

    const finish = (exitCode) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve({
        stdout: truncateOutput(stdout, MAX_OUTPUT_BYTES),
        stderr: truncateOutput(stderr, MAX_OUTPUT_BYTES)
          || (timedOut ? `timed out after ${timeoutS}s` : ''),
        exit_code: timedOut ? -1 : (typeof exitCode === 'number' ? exitCode : -1),
        timed_out: timedOut,
      });
    };

    const timer = setTimeout(() => {
      timedOut = true;
      killShellTree(child, spec.win, spawn);
      // Give pipes a moment to drain, then force-finish.
      setTimeout(() => finish(-1), 250);
    }, timeoutS * 1000);

    child.stdout.on('data', (chunk) => {
      stdout = Buffer.concat([stdout, chunk]);
      if (stdout.length > MAX_OUTPUT_BYTES * 2) {
        stdout = stdout.slice(0, MAX_OUTPUT_BYTES);
      }
    });
    child.stderr.on('data', (chunk) => {
      stderr = Buffer.concat([stderr, chunk]);
      if (stderr.length > MAX_OUTPUT_BYTES * 2) {
        stderr = stderr.slice(0, MAX_OUTPUT_BYTES);
      }
    });
    child.on('error', (err) => {
      if (!settled) {
        stderr = Buffer.from((err && err.message) || String(err), 'utf8');
        finish(-1);
      }
    });
    child.on('close', (code) => {
      finish(code);
    });
  });
}

/**
 * Minimal JSON HTTP(S) client. Never throws — returns { status, body, error }.
 * Supports optional CA pin via AANYA_SERVER_CA_CERT (same idea as orchestrator/server_connection.py).
 */
function runHttpRequest({
  method = 'POST',
  url,
  headers = {},
  body = null,
  timeoutMs = 30_000,
  caPath = null,
  env = null,
} = {}) {
  return new Promise((resolve) => {
    let parsed;
    try {
      parsed = new URL(String(url || ''));
    } catch (err) {
      resolve({ status: 0, body: null, error: (err && err.message) || 'bad url' });
      return;
    }
    const isHttps = parsed.protocol === 'https:';
    const lib = isHttps ? https : http;
    const e = env || process.env;
    const caEnv = String((caPath != null ? caPath : e.AANYA_SERVER_CA_CERT) || '').trim();
    const payload = body == null ? null : Buffer.from(JSON.stringify(body), 'utf8');
    const opts = {
      protocol: parsed.protocol,
      hostname: parsed.hostname,
      port: parsed.port || (isHttps ? 443 : 80),
      path: parsed.pathname + parsed.search,
      method,
      headers: { ...headers },
      timeout: timeoutMs,
    };
    if (payload) {
      opts.headers['Content-Length'] = String(payload.length);
    }
    if (isHttps && caEnv) {
      try {
        opts.ca = fs.readFileSync(path.resolve(caEnv.replace(/^~/, os.homedir())));
      } catch (err) {
        resolve({ status: 0, body: null, error: `CA cert unreadable: ${err.message}` });
        return;
      }
    }

    let settled = false;
    const done = (result) => {
      if (settled) return;
      settled = true;
      resolve(result);
    };

    let req;
    try {
      req = lib.request(opts, (res) => {
        const chunks = [];
        res.on('data', (c) => chunks.push(c));
        res.on('end', () => {
          const raw = Buffer.concat(chunks).toString('utf8');
          let parsedBody = null;
          try {
            parsedBody = raw ? JSON.parse(raw) : null;
          } catch {
            parsedBody = raw || null;
          }
          done({ status: res.statusCode || 0, body: parsedBody, error: null });
        });
      });
    } catch (err) {
      done({ status: 0, body: null, error: (err && err.message) || String(err) });
      return;
    }
    req.on('timeout', () => {
      try { req.destroy(); } catch { /* ignore */ }
      done({ status: 0, body: null, error: 'request timed out' });
    });
    req.on('error', (err) => {
      done({ status: 0, body: null, error: (err && err.message) || String(err) });
    });
    if (payload) req.write(payload);
    req.end();
  });
}

/**
 * Read offered host-key fingerprint via ssh-keyscan + ssh-keygen -lf.
 * Returns '' on any failure (caller decides refuse/skip).
 */
function probeHostFingerprint(host, { execFileSyncImpl, timeoutSec } = {}) {
  const exec = execFileSyncImpl || execFileSync;
  const h = String(host || '').trim();
  if (!h) return '';
  try {
    const scanned = exec(
      'ssh-keyscan',
      ['-T', String(timeoutSec || 10), '-t', 'ed25519,rsa,ecdsa', h],
      { encoding: 'utf8', timeout: ((timeoutSec || 10) + 2) * 1000, stdio: ['ignore', 'pipe', 'pipe'] },
    );
    if (!scanned || !String(scanned).trim()) return '';
    // Prefer ed25519 line, else first non-comment.
    const lines = String(scanned).split('\n').filter((l) => l && !l.startsWith('#'));
    const ed = lines.find((l) => /\sed25519\s/.test(l)) || lines[0];
    if (!ed) return '';
    const fpOut = exec('ssh-keygen', ['-lf', '-'], {
      encoding: 'utf8',
      input: ed + '\n',
      timeout: 5000,
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    return _normFp(fpOut);
  } catch {
    return '';
  }
}

/**
 * Parse the fingerprint for `host` out of a known_hosts file (if present).
 */
function existingHostFingerprint(knownHostsPath, host, { execFileSyncImpl } = {}) {
  const exec = execFileSyncImpl || execFileSync;
  const h = String(host || '').trim();
  if (!h || !knownHostsPath || !fs.existsSync(knownHostsPath)) return '';
  try {
    const raw = fs.readFileSync(knownHostsPath, 'utf8');
    const lines = raw.split('\n').filter((l) => {
      if (!l || l.startsWith('#')) return false;
      // known_hosts host field may be comma-separated names / [host]:port
      const hostField = l.split(/\s+/)[0] || '';
      return hostField.split(',').some((part) => {
        const p = part.replace(/^\[|\]$/g, '').split(':')[0];
        return p === h;
      });
    });
    if (!lines.length) return '';
    const ed = lines.find((l) => /\sed25519\s/.test(l)) || lines[0];
    const fpOut = exec('ssh-keygen', ['-lf', '-'], {
      encoding: 'utf8',
      input: ed + '\n',
      timeout: 5000,
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    return _normFp(fpOut);
  } catch {
    return '';
  }
}

/**
 * Rewrite ONLY this host's entries in the dedicated known_hosts file with
 * freshly scanned keys. Never touches ~/.ssh/known_hosts.
 */
function rewriteHostKnownHosts(knownHostsPath, host, { execFileSyncImpl } = {}) {
  const exec = execFileSyncImpl || execFileSync;
  const h = String(host || '').trim();
  if (!h || !knownHostsPath) return false;
  try {
    fs.mkdirSync(path.dirname(knownHostsPath), { recursive: true });
    let scanned = '';
    try {
      scanned = exec(
        'ssh-keyscan',
        ['-T', '10', '-t', 'ed25519,rsa,ecdsa', h],
        { encoding: 'utf8', timeout: 12_000, stdio: ['ignore', 'pipe', 'pipe'] },
      );
    } catch {
      return false;
    }
    const newLines = String(scanned || '')
      .split('\n')
      .filter((l) => l && !l.startsWith('#'));
    if (!newLines.length) return false;

    let existing = '';
    try {
      existing = fs.readFileSync(knownHostsPath, 'utf8');
    } catch {
      existing = '';
    }
    const kept = existing.split('\n').filter((l) => {
      if (!l || l.startsWith('#')) return true;
      const hostField = l.split(/\s+/)[0] || '';
      return !hostField.split(',').some((part) => {
        const p = part.replace(/^\[|\]$/g, '').split(':')[0];
        return p === h;
      });
    });
    const out = kept.filter((l) => l.length > 0).concat(newLines).join('\n') + '\n';
    fs.writeFileSync(knownHostsPath, out, { encoding: 'utf8', mode: 0o600 });
    try {
      fs.chmodSync(knownHostsPath, 0o600);
    } catch {
      /* best-effort */
    }
    return true;
  } catch {
    return false;
  }
}

// ── HTTP loopback bridge ─────────────────────────────────────────

function createLocalHttpServer({ bridgeSecret, logError, runCommand }) {
  const doRun = runCommand || runShellCommand;
  const noteErr = typeof logError === 'function' ? logError : () => {};

  const server = http.createServer(async (req, res) => {
    const send = (status, obj) => {
      try {
        const payload = Buffer.from(JSON.stringify(obj), 'utf8');
        res.writeHead(status, {
          'Content-Type': 'application/json',
          'Content-Length': String(payload.length),
        });
        res.end(payload);
      } catch (err) {
        noteErr(`[device-bridge] response write failed: ${err && err.message}`);
      }
    };

    try {
      if (!isAuthorizedHeader(req.headers, bridgeSecret)) {
        send(401, { error: 'invalid or missing token' });
        return;
      }

      const urlPath = String(req.url || '').split('?')[0].replace(/\/+$/, '') || '/';

      if (req.method === 'GET' && urlPath === '/ping') {
        send(200, { ok: true });
        return;
      }

      if (req.method === 'POST' && urlPath === '/run') {
        const chunks = [];
        let total = 0;
        let tooLarge = false;
        await new Promise((resolve) => {
          req.on('data', (c) => {
            total += c.length;
            if (total > MAX_BODY_BYTES) {
              tooLarge = true;
              try { req.destroy(); } catch { /* ignore */ }
              resolve();
              return;
            }
            chunks.push(c);
          });
          req.on('end', resolve);
          req.on('error', resolve);
        });
        if (tooLarge) {
          send(413, { error: 'request body too large' });
          return;
        }
        let body = {};
        try {
          body = JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}');
        } catch {
          body = {};
        }
        const command = body && body.command;
        if (typeof command !== 'string' || !command.trim()) {
          send(400, { error: 'command is required' });
          return;
        }
        let timeout = Number(body.timeout);
        if (!Number.isFinite(timeout) || timeout < 1) timeout = DEFAULT_RUN_TIMEOUT_S;
        const result = await doRun(command.trim(), timeout);
        send(200, result);
        return;
      }

      send(404, { error: 'not found' });
    } catch (err) {
      noteErr(`[device-bridge] request handler error: ${err && err.message}`);
      try {
        send(500, { error: 'internal error' });
      } catch {
        /* ignore */
      }
    }
  });

  // Refuse any accidental non-loopback bind — defense in depth.
  server.on('connection', (socket) => {
    try {
      const addr = socket.address();
      // Remote peer must be loopback; if somehow not, destroy.
      const remote = socket.remoteAddress || '';
      if (remote && remote !== '127.0.0.1' && remote !== '::1' && remote !== '::ffff:127.0.0.1') {
        socket.destroy();
      }
      void addr;
    } catch {
      /* ignore */
    }
  });

  return server;
}

// ── Bridge controller ────────────────────────────────────────────

/**
 * @param {{
 *   getServerUrl: () => string,
 *   getToken: () => string,
 *   isSignedIn: () => boolean,
 *   log?: (msg: string) => void,
 *   logError?: (msg: string) => void,
 *   deviceName?: string | (() => string),
 *   env?: NodeJS.ProcessEnv,
 *   homeDir?: string,
 *   spawnImpl?: typeof defaultSpawn,
 *   httpRequestImpl?: typeof runHttpRequest,
 *   skipTunnel?: boolean,
 *   assumeTunnelUp?: boolean,
 *   skipHostKeyCheck?: boolean,
 *   bridgeSecret?: string,
 *   execFileSyncImpl?: typeof execFileSync,
 * }} opts
 */
function createDeviceBridge(opts = {}) {
  const env = opts.env || process.env;
  const log = typeof opts.log === 'function' ? opts.log : () => {};
  const logError = typeof opts.logError === 'function'
    ? opts.logError
    : (msg) => { try { console.error(msg); } catch { /* ignore */ } };
  const spawnImpl = opts.spawnImpl || defaultSpawn;
  const httpRequest = opts.httpRequestImpl || runHttpRequest;
  const homeDir = opts.homeDir || undefined;

  let enabled = true;
  let running = false;
  let phase = 'idle';
  let localPort = null;
  let remotePort = null;
  let deviceId = null;
  let lastError = null;
  let lastRegisterAt = null;
  let tunnelAttempts = 0;
  let bridgeSecret = null;
  let httpServer = null;
  let tunnelProc = null;
  let watchdogProc = null;
  let stopRequested = false;
  let startInFlight = null;
  let heartbeatTimer = null;
  let tunnelRetryTimer = null;
  let tunnelUp = false;
  let registered = false;
  let noKeyLogged = false;
  let backoffMs = TUNNEL_RETRY_BASE_MS;
  let cleanupRegistered = false;
  // Auth latch: once the server rejects a token (401/403/429) the bridge
  // remembers WHICH token failed and makes zero further requests with it.
  // Only a different token (a fresh sign-in) re-arms — for exactly one
  // attempt, since a failing new token re-latches on its first response.
  let authLatch = null; // { token, status } | null
  // Transient-failure budget (see MAX_TRANSIENT_RETRIES).
  let transientFailures = 0;
  let parked = false;
  let parkTimer = null;
  const randomFn = typeof opts.randomFn === 'function' ? opts.randomFn : Math.random;
  const maxTransientRetries = Number.isFinite(opts.maxTransientRetries)
    ? opts.maxTransientRetries
    : MAX_TRANSIENT_RETRIES;
  const parkedProbeMs = Number.isFinite(opts.parkedProbeMs)
    ? opts.parkedProbeMs
    : PARKED_PROBE_MS;

  function resolveDeviceName() {
    if (typeof opts.deviceName === 'function') {
      try { return String(opts.deviceName() || os.hostname()); } catch { /* fall */ }
    }
    if (opts.deviceName) return String(opts.deviceName);
    return os.hostname() || 'device';
  }

  function status() {
    return {
      enabled,
      running,
      phase,
      localPort,
      remotePort,
      deviceId,
      lastError,
      lastRegisterAt,
      tunnelAttempts,
      watchdog: Boolean(watchdogProc),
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
    return Boolean(authLatch) && currentToken() === authLatch.token;
  }

  function setPhase(p, errMsg) {
    phase = p;
    if (errMsg != null) lastError = String(errMsg);
  }

  function clearHeartbeat() {
    if (heartbeatTimer) {
      clearInterval(heartbeatTimer);
      heartbeatTimer = null;
    }
  }

  function clearTunnelRetry() {
    if (tunnelRetryTimer) {
      clearTimeout(tunnelRetryTimer);
      tunnelRetryTimer = null;
    }
  }

  function clearParkTimer() {
    if (parkTimer) {
      clearTimeout(parkTimer);
      parkTimer = null;
    }
  }

  function resetTransient() {
    transientFailures = 0;
    parked = false;
    clearParkTimer();
  }

  /** Re-assert the honest parked status (probes can overwrite phase/lastError). */
  function applyParkedStatus() {
    setPhase(
      'error',
      `gave up after ${maxTransientRetries} attempts — `
      + 'will retry on next sign-in or app restart',
    );
  }

  /**
   * One slow probe while parked: a single register (tunnel already up) or a
   * single tunnel attempt + register. Success un-parks; failure stays parked.
   */
  async function parkedProbe() {
    if (stopRequested || isAuthLatched()) return;
    registered = false;
    let ok = false;
    if (tunnelUp || opts.assumeTunnelUp) {
      ok = await registerNow();
    } else if (!opts.skipTunnel && localPort != null) {
      if (await tryTunnelOnce(localPort)) ok = await registerNow();
    }
    if (ok) {
      resetTransient();
      startHeartbeat();
      return;
    }
    if (parked) applyParkedStatus();
  }

  function scheduleParkedProbe() {
    clearParkTimer();
    if (stopRequested || !parked || isAuthLatched()) return;
    parkTimer = setTimeout(() => {
      parkTimer = null;
      parkedProbe()
        .catch((err) => {
          logError(`[device-bridge] parked probe error: ${err && err.message}`);
        })
        .finally(() => {
          if (parked && !stopRequested) scheduleParkedProbe();
        });
    }, parkedProbeMs);
    if (typeof parkTimer.unref === 'function') parkTimer.unref();
  }

  function park() {
    parked = true;
    clearHeartbeat();
    clearTunnelRetry();
    applyParkedStatus();
    logError(
      `[device-bridge] gave up after ${maxTransientRetries} consecutive failures; `
      + `parked (one probe every ${Math.round(parkedProbeMs / 1000)}s)`,
    );
    scheduleParkedProbe();
  }

  /**
   * Count one transient failure. Returns true if this failure parked the
   * bridge (caller must then NOT schedule its own fast retry).
   */
  function noteTransientFailure() {
    if (parked) return true;
    if (isAuthLatched()) return true;
    transientFailures += 1;
    if (transientFailures >= maxTransientRetries) {
      park();
      return true;
    }
    return false;
  }

  /** Latch an auth-class rejection for `token`: stop everything, permanently. */
  function latchAuth(token, status, where) {
    authLatch = { token, status };
    registered = false;
    clearHeartbeat();
    clearTunnelRetry();
    resetTransient();
    setPhase('unauthorized', authStopMessage(status, where));
    logError(`[device-bridge] ${lastError} — no further requests until the token changes`);
  }

  function killWatchdogNow() {
    const w = watchdogProc;
    watchdogProc = null;
    if (!w) return;
    try {
      if (typeof w.kill === 'function') w.kill('SIGKILL');
    } catch {
      /* ignore */
    }
  }

  /** Sync path for signals/`exit`: SIGKILL tunnel + watchdog, close HTTP. */
  function deathCleanup() {
    killWatchdogNow();
    const proc = tunnelProc;
    tunnelProc = null;
    tunnelUp = false;
    killTunnelNow(proc);
    closeHttp();
  }

  function registerDeathCleanup() {
    if (cleanupRegistered) return;
    cleanupRegistered = true;
    _liveCleanups.add(deathCleanup);
    ensureDeathHandlers();
  }

  function unregisterDeathCleanup() {
    if (!cleanupRegistered) return;
    cleanupRegistered = false;
    _liveCleanups.delete(deathCleanup);
  }

  function killTunnel() {
    killWatchdogNow();
    const proc = tunnelProc;
    tunnelProc = null;
    tunnelUp = false;
    if (!proc) return;
    try {
      if (proc.pid) process.kill(-proc.pid, 'SIGTERM');
    } catch {
      try { proc.kill('SIGTERM'); } catch { /* ignore */ }
    }
    setTimeout(() => {
      try {
        if (proc.exitCode == null && proc.pid) process.kill(-proc.pid, 'SIGKILL');
      } catch {
        try { proc.kill('SIGKILL'); } catch { /* ignore */ }
      }
    }, 2000);
  }

  function closeHttp() {
    const srv = httpServer;
    httpServer = null;
    localPort = null;
    if (!srv) return;
    try { srv.close(); } catch { /* ignore */ }
  }

  async function postDevice(pathSuffix, body) {
    const base = String(
      (typeof opts.getServerUrl === 'function' ? opts.getServerUrl() : '') || '',
    ).replace(/\/+$/, '');
    const token = currentToken();
    if (!base || !token) {
      return { status: 0, body: null, error: 'missing serverUrl or token' };
    }
    // The ONE choke point for every device HTTP call. Same token that was
    // rejected before => no network call at all. A different token clears the
    // latch and is allowed through; if it also fails it re-latches below.
    if (authLatch) {
      if (authLatch.token === token) {
        return {
          status: 0, body: null, error: 'auth-stopped', skipped: true, latched: true,
        };
      }
      authLatch = null;
    }
    const res = await httpRequest({
      method: 'POST',
      url: `${base}${pathSuffix}`,
      headers: buildAuthHeaders(token),
      body,
      env,
    });
    if (res && isAuthStopStatus(res.status)) {
      latchAuth(token, res.status, pathSuffix.replace(/^\/device\//, ''));
      return { ...res, latched: true };
    }
    return res;
  }

  async function registerNow() {
    if (!tunnelUp && !opts.assumeTunnelUp) return false;
    if (!bridgeSecret || localPort == null || remotePort == null) return false;
    const body = buildRegisterBody({
      deviceId,
      bridgePort: remotePort,
      name: resolveDeviceName(),
      bridgeSecret,
      platform: process.platform,
    });
    // Never log body — it contains bridge_secret.
    const res = await postDevice('/device/register', body);
    if (res.status === 200) {
      registered = true;
      lastRegisterAt = Date.now();
      resetTransient();
      setPhase('registered', null);
      lastError = null;
      log(`[device-bridge] registered device ${deviceId} on bridge port ${remotePort}`);
      if (res.body && res.body.warning) {
        logError(`[device-bridge] register warning: ${res.body.warning}`);
      }
      return true;
    }
    if (res.latched || isAuthStopStatus(res.status)) {
      // postDevice already latched (message + timers cleared) — never retry.
      if (phase !== 'unauthorized') setPhase('unauthorized');
      clearHeartbeat();
      return false;
    }
    const detail = res.error || `HTTP ${res.status}`;
    if (!parked) setPhase(tunnelUp ? 'tunnel-up' : 'error', `register failed: ${detail}`);
    logError(`[device-bridge] register failed: ${detail}`);
    return false;
  }

  async function heartbeatOnce() {
    if (stopRequested || !registered) return;
    if (!tunnelUp && !opts.assumeTunnelUp) return;
    const body = buildRegisterBody({
      deviceId,
      bridgePort: remotePort,
      name: resolveDeviceName(),
      bridgeSecret,
      platform: process.platform,
    });
    const res = await postDevice('/device/heartbeat', body);
    if (res.status === 200) {
      lastRegisterAt = Date.now();
      resetTransient();
      if (phase !== 'registered') setPhase('registered', null);
      return;
    }
    if (res.latched || isAuthStopStatus(res.status)) {
      // Latched in postDevice: heartbeat timer cleared, phase 'unauthorized'.
      if (phase !== 'unauthorized') setPhase('unauthorized');
      registered = false;
      clearHeartbeat();
      return;
    }
    if (res.status === 404) {
      log('[device-bridge] heartbeat 404 — re-registering');
      registered = false;
      if (!(await registerNow()) && !isAuthLatched()) noteTransientFailure();
      return;
    }
    // Network / 5xx — keep tunnel, retry next tick, but only up to the
    // consecutive-failure budget; then park (one slow probe per PARKED_PROBE_MS).
    logError(`[device-bridge] heartbeat failed: ${res.error || `HTTP ${res.status}`}`);
    noteTransientFailure();
  }

  function startHeartbeat() {
    clearHeartbeat();
    const intervalMs = resolveHeartbeatSeconds(env) * 1000;
    heartbeatTimer = setInterval(() => {
      heartbeatOnce().catch(() => {});
    }, intervalMs);
    if (typeof heartbeatTimer.unref === 'function') heartbeatTimer.unref();
  }

  function ensureHostKey(host) {
    if (opts.skipHostKeyCheck) return { ok: true };
    const knownHosts = bridgeKnownHostsFile(homeDir);
    const pinned = String(env.AANYA_BRIDGE_SSH_HOST_FINGERPRINT || '').trim();
    const strict = env.AANYA_BRIDGE_SSH_STRICT;
    const offered = probeHostFingerprint(host, { execFileSyncImpl: opts.execFileSyncImpl });
    if (!offered) {
      // ssh-keyscan failed — still allow accept-new via ssh itself, but log.
      logError(`[device-bridge] could not probe host key for ${host}; ssh will use accept-new`);
      try {
        fs.mkdirSync(path.dirname(knownHosts), { recursive: true });
        if (!fs.existsSync(knownHosts)) {
          fs.writeFileSync(knownHosts, '', { encoding: 'utf8', mode: 0o600 });
          try { fs.chmodSync(knownHosts, 0o600); } catch { /* ignore */ }
        }
      } catch {
        /* ignore */
      }
      return { ok: true, knownHosts };
    }
    const existing = existingHostFingerprint(knownHosts, host, {
      execFileSyncImpl: opts.execFileSyncImpl,
    });
    const decision = decideHostKeyAction({
      pinnedFingerprint: pinned,
      existingFingerprint: existing,
      offeredFingerprint: offered,
      strict,
    });
    if (decision.action === 'refuse') {
      logError(`[device-bridge] HOST KEY REFUSED for ${host}: ${decision.reason}`);
      return { ok: false, reason: decision.reason, knownHosts };
    }
    if (decision.action === 'accept-new' || decision.action === 'rotate') {
      if (decision.action === 'rotate') {
        logError(`[device-bridge] HOST KEY ROTATION for ${host}: ${decision.reason}`);
      } else {
        log(`[device-bridge] accepting new host key for ${host}`);
      }
      rewriteHostKnownHosts(knownHosts, host, { execFileSyncImpl: opts.execFileSyncImpl });
    }
    return { ok: true, knownHosts, decision };
  }

  /**
   * Try candidate remote ports in order. A forward that dies within the
   * grace window (ExitOnForwardFailure) is treated as "port taken".
   * @returns {Promise<boolean>} true if a tunnel is up
   */
  function tryTunnelOnce(local) {
    return new Promise((resolve) => {
      const host = resolveSshHost(env, typeof opts.getServerUrl === 'function' ? opts.getServerUrl() : '');
      const user = resolveSshUser(env);
      const keyPath = resolveSshKeyPath(env, homeDir);
      const basePort = resolveBaseRemotePort(env);

      if (!host) {
        setPhase('error', 'no SSH host (set AANYA_BRIDGE_SSH_HOST or server URL)');
        logError('[device-bridge] no SSH host — tunnel skipped');
        resolve(false);
        return;
      }
      if (!fs.existsSync(keyPath)) {
        if (!noKeyLogged) {
          noKeyLogged = true;
          logError(
            `[device-bridge] SSH key not found at ${keyPath} — tunnel disabled `
            + '(normal for installs without a bridge key; set AANYA_BRIDGE_SSH_KEY to enable)',
          );
        }
        setPhase('error', `SSH key not found at ${keyPath}`);
        // Do not retry hot — missing key won't appear mid-session.
        resolve(false);
        return;
      }

      const hk = ensureHostKey(host);
      if (!hk.ok) {
        setPhase('error', hk.reason || 'host key refused');
        resolve(false);
        return;
      }
      const knownHostsPath = hk.knownHosts || bridgeKnownHostsFile(homeDir);

      const ports = candidateRemotePorts(basePort, CANDIDATE_PORT_COUNT);
      let idx = 0;

      const tryNext = () => {
        if (stopRequested) {
          resolve(false);
          return;
        }
        if (idx >= ports.length) {
          setPhase(
            'error',
            `all bridge ports ${ports[0]}–${ports[ports.length - 1]} unavailable`,
          );
          logError(
            `[device-bridge] all candidate bridge ports ${ports[0]}–${ports[ports.length - 1]} `
            + 'failed — not registering',
          );
          resolve(false);
          return;
        }
        const candidate = ports[idx];
        idx += 1;
        tunnelAttempts += 1;
        const argv = sshArgs({
          remotePort: candidate,
          localPort: local,
          user,
          host,
          keyPath,
          knownHostsPath,
        });
        // argv[0] is 'ssh'; rest are args.
        let stderrBuf = '';
        let proc;
        try {
          proc = spawnImpl(argv[0], argv.slice(1), {
            detached: true,
            stdio: ['ignore', 'ignore', 'pipe'],
            env: process.env,
          });
        } catch (err) {
          logError(`[device-bridge] failed to spawn ssh: ${err && err.message}`);
          setPhase('error', `spawn ssh: ${err && err.message}`);
          resolve(false);
          return;
        }
        tunnelProc = proc;
        if (proc.stderr) {
          proc.stderr.on('data', (c) => {
            stderrBuf += c.toString('utf8');
            if (stderrBuf.length > 8000) stderrBuf = stderrBuf.slice(-4000);
          });
        }

        let settled = false;
        const graceTimer = setTimeout(() => {
          if (settled) return;
          // Still alive after grace → forward established.
          settled = true;
          tunnelUp = true;
          remotePort = candidate;
          backoffMs = TUNNEL_RETRY_BASE_MS;
          setPhase('tunnel-up', null);
          lastError = null;
          log(`[device-bridge] reverse tunnel up (remote ${candidate} → 127.0.0.1:${local})`);
          // Parent-death watchdog: kills ssh if this app pid disappears
          // (covers SIGKILL, where signal handlers never run). See
          // parentWatchdogArgs() for the deliberate extra-process tradeoff.
          if (proc && proc.pid) {
            killWatchdogNow();
            watchdogProc = spawnParentWatchdog(process.pid, proc.pid, spawnImpl);
          }
          resolve(true);
        }, TUNNEL_GRACE_MS);

        proc.on('exit', (code) => {
          if (tunnelProc === proc) tunnelProc = null;
          killWatchdogNow();
          clearTimeout(graceTimer);
          if (settled) {
            // Died after we thought it was up — supervisor will retry.
            tunnelUp = false;
            registered = false;
            clearHeartbeat();
            if (!stopRequested) {
              setPhase('error', `SSH tunnel exited (code ${code})`);
              logError(`[device-bridge] SSH tunnel exited (code ${code}); will retry`);
              retryTunnelOrPark(local);
            }
            return;
          }
          settled = true;
          const failedForward = parseForwardFailure(stderrBuf);
          if (failedForward || code !== 0) {
            if (candidate === ports[0] || failedForward) {
              log(
                `[device-bridge] server bridge port ${candidate} is in use by another device `
                + `— trying ${candidate + 1}`,
              );
            }
            tryNext();
            return;
          }
          // Exited cleanly within grace without forward-fail text — still try next.
          log(`[device-bridge] ssh exited early on port ${candidate}; trying next`);
          tryNext();
        });
      };

      tryNext();
    });
  }

  /** Count a failed tunnel/register cycle; retry with jitter unless that parked us. */
  function retryTunnelOrPark(local) {
    if (stopRequested || opts.skipTunnel) return;
    if (noteTransientFailure()) return;
    scheduleTunnelRetry(local);
  }

  function scheduleTunnelRetry(local) {
    clearTunnelRetry();
    if (stopRequested || opts.skipTunnel || parked || isAuthLatched()) return;
    const wait = jitteredBackoffMs(backoffMs, randomFn);
    backoffMs = Math.min(TUNNEL_RETRY_MAX_MS, Math.floor(backoffMs * 1.5));
    tunnelRetryTimer = setTimeout(() => {
      tunnelRetryTimer = null;
      if (stopRequested || isAuthLatched()) return;
      tryTunnelOnce(local)
        .then(async (up) => {
          if (up) {
            await registerNow();
            if (registered) {
              startHeartbeat();
              return;
            }
          }
          if (!isAuthLatched()) retryTunnelOrPark(local);
        })
        .catch((err) => {
          logError(`[device-bridge] tunnel retry error: ${err && err.message}`);
        });
    }, wait);
    if (typeof tunnelRetryTimer.unref === 'function') tunnelRetryTimer.unref();
  }

  async function startHttp() {
    const secret = opts.bridgeSecret || crypto.randomBytes(32).toString('hex');
    bridgeSecret = secret;
    const server = createLocalHttpServer({
      bridgeSecret: secret,
      logError,
      runCommand: (cmd, t) => runShellCommand(cmd, t, spawnImpl),
    });
    await new Promise((resolve, reject) => {
      const onErr = (err) => {
        server.removeListener('listening', onListen);
        reject(err);
      };
      const onListen = () => {
        server.removeListener('error', onErr);
        resolve();
      };
      server.once('error', onErr);
      server.once('listening', onListen);
      // Bind ONLY loopback. The port is reachable from the server ONLY via
      // the reverse SSH tunnel that the server terminates on its own loopback.
      server.listen(0, '127.0.0.1');
    });
    const addr = server.address();
    httpServer = server;
    localPort = addr && addr.port;
    return localPort;
  }

  async function start() {
    try {
      if (_falsyOff(env.AANYA_DESKTOP_BRIDGE)) {
        enabled = false;
        setPhase('disabled', 'AANYA_DESKTOP_BRIDGE=0');
        return status();
      }
      enabled = true;

      if (typeof opts.isSignedIn === 'function' && !opts.isSignedIn()) {
        setPhase('idle', 'not signed in');
        return status();
      }

      if (running) {
        // Token changed since an auth latch (fresh sign-in while the bridge
        // stayed up): exactly one fresh register attempt with the new token.
        if (authLatch && !isAuthLatched() && !startInFlight) {
          startInFlight = (async () => {
            resetTransient();
            registered = false;
            if (await registerNow()) startHeartbeat();
            return status();
          })()
            .catch(() => status())
            .finally(() => { startInFlight = null; });
          return startInFlight;
        }
        return status();
      }
      if (startInFlight) return startInFlight;

      // Same token the server already rejected: make no request at all (and do
      // not even bind the local port) — surface the honest state and stop.
      if (isAuthLatched()) {
        if (phase !== 'unauthorized') setPhase('unauthorized');
        return status();
      }

      startInFlight = (async () => {
        stopRequested = false;
        resetTransient();
        registerDeathCleanup();
        setPhase('starting', null);
        deviceId = loadOrCreateDeviceId(homeDir);

        try {
          await startHttp();
        } catch (err) {
          setPhase('error', `could not bind local HTTP: ${err && err.message}`);
          logError(`[device-bridge] could not bind local HTTP: ${err && err.message}`);
          bridgeSecret = null;
          return status();
        }
        running = true;
        log(`[device-bridge] listening on 127.0.0.1:${localPort}`);

        if (opts.skipTunnel) {
          if (opts.assumeTunnelUp) {
            tunnelUp = true;
            remotePort = resolveBaseRemotePort(env);
            setPhase('tunnel-up', null);
            await registerNow();
            if (registered) startHeartbeat();
          } else {
            setPhase('idle', 'tunnel skipped');
          }
          return status();
        }

        const up = await tryTunnelOnce(localPort);
        if (up) {
          await registerNow();
          if (registered) startHeartbeat();
        }
        return status();
      })()
        .catch((err) => {
          setPhase('error', (err && err.message) || String(err));
          logError(`[device-bridge] start failed: ${err && err.message}`);
          return status();
        })
        .finally(() => {
          startInFlight = null;
        });

      return startInFlight;
    } catch (err) {
      setPhase('error', (err && err.message) || String(err));
      logError(`[device-bridge] start threw: ${err && err.message}`);
      return status();
    }
  }

  async function stop({ unregister = false } = {}) {
    try {
      stopRequested = true;
      clearHeartbeat();
      clearTunnelRetry();
      clearParkTimer();

      // No unregister once an auth latch exists: the server already refused
      // this session, so the POST could only be another doomed 401 (and each
      // one counts toward the server's IP lockout). postDevice would skip it
      // anyway for the same token; skipping here also covers a token that
      // changed since the latch, so a sign-in transition sends nothing extra.
      if (
        unregister && deviceId && !authLatch && phase !== 'unauthorized'
        && (registered || tunnelUp || opts.assumeTunnelUp)
      ) {
        try {
          await postDevice('/device/unregister', { device_id: deviceId });
        } catch {
          /* best-effort */
        }
      }

      registered = false;
      killTunnel();
      closeHttp();
      bridgeSecret = null;
      remotePort = null;
      running = false;
      tunnelUp = false;
      unregisterDeathCleanup();
      if (phase !== 'unauthorized' && phase !== 'disabled') {
        setPhase('idle', null);
      }
      return status();
    } catch (err) {
      logError(`[device-bridge] stop error: ${err && err.message}`);
      return status();
    }
  }

  async function reload() {
    try {
      await stop({ unregister: true });
      return start();
    } catch (err) {
      logError(`[device-bridge] reload error: ${err && err.message}`);
      return status();
    }
  }

  return {
    start,
    stop,
    reload,
    status,
    _internals: {
      bridgeAuthToken: () => bridgeSecret,
      bridgeSecret: () => bridgeSecret,
      getDeviceId: () => deviceId,
      isTunnelUp: () => tunnelUp,
      killTunnelNow: deathCleanup,
      getWatchdog: () => watchdogProc,
      /** Test helper: plant fake tunnel/watchdog children without spawning ssh. */
      installFakeTunnel: ({ tunnel, watchdog } = {}) => {
        if (tunnel !== undefined) tunnelProc = tunnel;
        if (watchdog !== undefined) watchdogProc = watchdog;
        if (tunnel) tunnelUp = true;
      },
      buildRegisterBody: () => buildRegisterBody({
        deviceId,
        bridgePort: remotePort,
        name: resolveDeviceName(),
        bridgeSecret,
        platform: process.platform,
      }),
    },
  };
}

module.exports = {
  createDeviceBridge,
  // Pure / testable helpers
  deviceIdFile,
  loadOrCreateDeviceId,
  candidateRemotePorts,
  sshArgs,
  parseForwardFailure,
  decideHostKeyAction,
  runHttpRequest,
  isAuthorizedHeader,
  buildRegisterBody,
  buildAuthHeaders,
  hostnameFromServerUrl,
  resolveSshHost,
  resolveSshKeyPath,
  resolveBaseRemotePort,
  bridgeKnownHostsFile,
  runShellCommand,
  shellSpawnSpec,
  aanyaDir,
  killTunnelNow,
  parentWatchdogArgs,
  spawnParentWatchdog,
  ensureDeathHandlers,
  _testing_removeDeathHandlers,
  _testing_deathHandlersInstalled,
  DEATH_SIGNALS,
  jitteredBackoffMs,
  isAuthStopStatus,
  authStopMessage,
  DEFAULT_SERVER_BRIDGE_PORT,
  DEFAULT_HEARTBEAT_S,
  TUNNEL_RETRY_BASE_MS,
  TUNNEL_RETRY_MAX_MS,
  MAX_TRANSIENT_RETRIES,
  PARKED_PROBE_MS,
  AUTH_STOP_STATUSES,
};
