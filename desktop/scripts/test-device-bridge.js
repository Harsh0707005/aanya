'use strict';

/**
 * Unit + light integration tests for desktop/lib/device-bridge.js.
 * Plain node + assert, no Electron, no real SSH, no real aanya-server.
 * Run: npm run test:device-bridge  (from desktop/)
 */

const assert = require('assert');
const crypto = require('crypto');
const fs = require('fs');
const http = require('http');
const os = require('os');
const path = require('path');

const bridge = require('../lib/device-bridge');

const {
  createDeviceBridge,
  deviceIdFile,
  loadOrCreateDeviceId,
  candidateRemotePorts,
  parseForwardFailure,
  decideHostKeyAction,
  isAuthorizedHeader,
  buildRegisterBody,
  buildAuthHeaders,
  sshArgs,
  killTunnelNow,
  parentWatchdogArgs,
  spawnParentWatchdog,
  _testing_removeDeathHandlers,
  jitteredBackoffMs,
  TUNNEL_RETRY_BASE_MS,
  TUNNEL_RETRY_MAX_MS,
  MAX_TRANSIENT_RETRIES,
  PARKED_PROBE_MS,
  AUTH_STOP_STATUSES,
  DEATH_SIGNALS,
  DEFAULT_SERVER_BRIDGE_PORT,
} = bridge;

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function tmpDir(prefix) {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

function httpJson(method, url, headers, body) {
  return new Promise((resolve, reject) => {
    const u = new URL(url);
    const payload = body == null ? null : Buffer.from(JSON.stringify(body), 'utf8');
    const req = http.request(
      {
        hostname: u.hostname,
        port: u.port,
        path: u.pathname,
        method,
        headers: {
          ...(headers || {}),
          ...(payload ? { 'Content-Length': String(payload.length), 'Content-Type': 'application/json' } : {}),
        },
        timeout: 15_000,
      },
      (res) => {
        const chunks = [];
        res.on('data', (c) => chunks.push(c));
        res.on('end', () => {
          const raw = Buffer.concat(chunks).toString('utf8');
          let parsed = null;
          try { parsed = raw ? JSON.parse(raw) : null; } catch { parsed = raw; }
          resolve({ status: res.statusCode, body: parsed });
        });
      },
    );
    req.on('error', reject);
    req.on('timeout', () => {
      req.destroy();
      reject(new Error('timeout'));
    });
    if (payload) req.write(payload);
    req.end();
  });
}

async function assertHttpBridge() {
  const secret = crypto.randomBytes(32).toString('hex');
  const logs = [];
  const b = createDeviceBridge({
    getServerUrl: () => 'http://127.0.0.1:9',
    getToken: () => 'app-token',
    isSignedIn: () => true,
    skipTunnel: true,
    assumeTunnelUp: false,
    bridgeSecret: secret,
    log: (m) => logs.push(String(m)),
    logError: (m) => logs.push(String(m)),
    env: { AANYA_DESKTOP_BRIDGE: '1' },
  });

  const st = await b.start();
  assert.ok(st.localPort, 'localPort assigned');
  assert.strictEqual(typeof st.localPort, 'number');
  const base = `http://127.0.0.1:${st.localPort}`;

  const noAuth = await httpJson('GET', `${base}/ping`, {});
  assert.strictEqual(noAuth.status, 401);
  assert.strictEqual(noAuth.body.error, 'invalid or missing token');

  const badAuth = await httpJson('GET', `${base}/ping`, {
    Authorization: 'Bearer wrong-token-definitely-not',
  });
  assert.strictEqual(badAuth.status, 401);

  const okPing = await httpJson('GET', `${base}/ping`, {
    Authorization: `Bearer ${secret}`,
  });
  assert.strictEqual(okPing.status, 200);
  assert.strictEqual(okPing.body.ok, true);

  const xToken = await httpJson('GET', `${base}/ping`, {
    'X-Aanya-Token': secret,
  });
  assert.strictEqual(xToken.status, 200);

  const run = await httpJson(
    'POST',
    `${base}/run`,
    { Authorization: `Bearer ${secret}` },
    { command: 'echo hello-bridge', timeout: 10 },
  );
  assert.strictEqual(run.status, 200);
  assert.ok(String(run.body.stdout).includes('hello-bridge'));
  assert.strictEqual(run.body.exit_code, 0);
  assert.strictEqual(run.body.timed_out, false);

  const t0 = Date.now();
  const timed = await httpJson(
    'POST',
    `${base}/run`,
    { Authorization: `Bearer ${secret}` },
    { command: 'sleep 5', timeout: 1 },
  );
  const elapsed = Date.now() - t0;
  assert.strictEqual(timed.status, 200);
  assert.strictEqual(timed.body.timed_out, true);
  assert.strictEqual(timed.body.exit_code, -1);
  assert.ok(elapsed < 4000, `sleep kill too slow: ${elapsed}ms`);

  const missing = await httpJson('GET', `${base}/nope`, {
    Authorization: `Bearer ${secret}`,
  });
  assert.strictEqual(missing.status, 404);
  assert.strictEqual(missing.body.error, 'not found');

  await b.stop({ unregister: false });
  pass('HTTP bridge: auth 401/200, /run echo, sleep timeout kills process group, 404');
}

function assertPortsAndForwardFail() {
  const ports = candidateRemotePorts(43210, 10);
  assert.deepStrictEqual(ports, [43210, 43211, 43212, 43213, 43214, 43215, 43216, 43217, 43218, 43219]);
  assert.strictEqual(parseForwardFailure('Error: remote port forwarding failed for listen port 43210'), true);
  assert.strictEqual(parseForwardFailure('bind: Address already in use'), true);
  assert.strictEqual(parseForwardFailure('Forwarding failed.'), true);
  assert.strictEqual(parseForwardFailure('all good'), false);
  pass('candidateRemotePorts 43210..43219; parseForwardFailure detects collision stderr');
}

function assertHostKeyDecisions() {
  const fpA = 'SHA256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa';
  const fpB = 'SHA256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb';
  const fpPin = 'SHA256:ccccccccccccccccccccccccccccccccccccccccccc';

  assert.strictEqual(
    decideHostKeyAction({
      offeredFingerprint: fpA,
      existingFingerprint: fpA,
    }).action,
    'ok',
  );
  assert.strictEqual(
    decideHostKeyAction({
      offeredFingerprint: fpA,
      existingFingerprint: '',
    }).action,
    'accept-new',
  );
  assert.strictEqual(
    decideHostKeyAction({
      offeredFingerprint: fpB,
      existingFingerprint: fpA,
      pinnedFingerprint: '',
      strict: false,
    }).action,
    'rotate',
  );
  assert.strictEqual(
    decideHostKeyAction({
      offeredFingerprint: fpPin,
      existingFingerprint: fpA,
      pinnedFingerprint: fpPin,
    }).action,
    'rotate',
  );
  assert.strictEqual(
    decideHostKeyAction({
      offeredFingerprint: fpB,
      existingFingerprint: fpA,
      pinnedFingerprint: fpPin,
    }).action,
    'refuse',
  );
  assert.strictEqual(
    decideHostKeyAction({
      offeredFingerprint: fpB,
      existingFingerprint: fpA,
      strict: true,
    }).action,
    'refuse',
  );
  pass('decideHostKeyAction: ok / accept-new / rotate / refuse (pin+strict)');
}

function assertDeviceId() {
  const home = tmpDir('aanya-bridge-id-');
  try {
    const id1 = loadOrCreateDeviceId(home, 'testhost');
    assert.ok(id1.startsWith('testhost-'));
    assert.strictEqual(id1.length, 'testhost-'.length + 8);
    const file = deviceIdFile(home);
    assert.ok(fs.existsSync(file));
    const mode = fs.statSync(file).mode & 0o777;
    // On some filesystems (esp. /tmp on macOS) mode may be masked by umask;
    // still require owner-only write at least (not world-writable).
    assert.ok((mode & 0o002) === 0, `device_id should not be world-writable, mode=${mode.toString(8)}`);
    const id2 = loadOrCreateDeviceId(home, 'testhost');
    assert.strictEqual(id1, id2);

    // Unwritable dir: point at a file-as-dir so mkdir/write fails → hostname fallback.
    const badHome = path.join(home, 'not-a-dir');
    fs.writeFileSync(badHome, 'x');
    const fallback = loadOrCreateDeviceId(badHome, 'fallback-host');
    assert.strictEqual(fallback, 'fallback-host');
  } finally {
    fs.rmSync(home, { recursive: true, force: true });
  }
  pass('loadOrCreateDeviceId: persists same id; unwritable falls back to hostname');
}

async function assertRegisterBodyAndSecretNeverLogged() {
  const home = tmpDir('aanya-bridge-reg-');
  const secret = 'bridge-secret-MUST-NOT-APPEAR-in-logs-' + crypto.randomBytes(8).toString('hex');
  const appToken = 'app-session-token-' + crypto.randomBytes(4).toString('hex');
  const logs = [];

  // Local throwaway server that records register requests.
  const recorded = [];
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf8');
      let body = null;
      try { body = raw ? JSON.parse(raw) : null; } catch { body = raw; }
      recorded.push({
        method: req.method,
        url: req.url,
        auth: req.headers.authorization || '',
        body,
      });
      const payload = Buffer.from(JSON.stringify({ ok: true, device: { device_id: 'x' } }), 'utf8');
      res.writeHead(200, { 'Content-Type': 'application/json', 'Content-Length': payload.length });
      res.end(payload);
    });
  });
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  const port = server.address().port;

  try {
    const b = createDeviceBridge({
      getServerUrl: () => `http://127.0.0.1:${port}`,
      getToken: () => appToken,
      isSignedIn: () => true,
      skipTunnel: true,
      assumeTunnelUp: true,
      skipHostKeyCheck: true,
      bridgeSecret: secret,
      homeDir: home,
      deviceName: 'test-mac',
      log: (m) => logs.push(String(m)),
      logError: (m) => logs.push(String(m)),
      env: {
        AANYA_DESKTOP_BRIDGE: '1',
        AANYA_BRIDGE_SERVER_PORT: '43210',
      },
    });

    await b.start();
    // Allow register POST to land.
    await new Promise((r) => setTimeout(r, 200));

    const reg = recorded.find((r) => r.url === '/device/register');
    assert.ok(reg, 'expected /device/register');
    assert.strictEqual(reg.auth, `Bearer ${appToken}`);
    assert.ok(reg.body.device_id);
    assert.strictEqual(reg.body.bridge_port, 43210);
    assert.strictEqual(reg.body.name, 'test-mac');
    assert.strictEqual(reg.body.bridge_secret, secret);
    assert.strictEqual(reg.body.platform, process.platform);

    // Pure helper shape check too.
    const shaped = buildRegisterBody({
      deviceId: 'd1',
      bridgePort: 43210,
      name: 'n',
      bridgeSecret: secret,
      platform: 'darwin',
    });
    assert.deepStrictEqual(Object.keys(shaped).sort(), [
      'bridge_port',
      'bridge_secret',
      'device_id',
      'name',
      'platform',
    ]);
    assert.strictEqual(buildAuthHeaders(appToken).Authorization, `Bearer ${appToken}`);

    const joined = logs.join('\n');
    assert.ok(!joined.includes(secret), 'bridge secret must never appear in logs');

    await b.stop({ unregister: false });
  } finally {
    await new Promise((r) => server.close(r));
    fs.rmSync(home, { recursive: true, force: true });
  }
  pass('register body has required fields + app auth; bridge secret never logged');
}

async function assertUnregisterAndClose() {
  const home = tmpDir('aanya-bridge-unreg-');
  const secret = crypto.randomBytes(16).toString('hex');
  const recorded = [];
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf8');
      let body = null;
      try { body = raw ? JSON.parse(raw) : null; } catch { body = raw; }
      recorded.push({ method: req.method, url: req.url, body });
      const payload = Buffer.from(JSON.stringify({ ok: true, removed: true }), 'utf8');
      res.writeHead(200, { 'Content-Type': 'application/json', 'Content-Length': payload.length });
      res.end(payload);
    });
  });
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  const port = server.address().port;

  let localPort;
  try {
    const b = createDeviceBridge({
      getServerUrl: () => `http://127.0.0.1:${port}`,
      getToken: () => 'tok',
      isSignedIn: () => true,
      skipTunnel: true,
      assumeTunnelUp: true,
      skipHostKeyCheck: true,
      bridgeSecret: secret,
      homeDir: home,
      log: () => {},
      logError: () => {},
      env: { AANYA_DESKTOP_BRIDGE: '1' },
    });
    const st = await b.start();
    localPort = st.localPort;
    assert.ok(localPort);
    await new Promise((r) => setTimeout(r, 150));

    await b.stop({ unregister: true });
    const unregs = recorded.filter((r) => r.url === '/device/unregister');
    assert.strictEqual(unregs.length, 1, `expected exactly one unregister, got ${unregs.length}`);
    assert.ok(unregs[0].body && unregs[0].body.device_id);

    // Local port closed — connection refused.
    let closed = false;
    try {
      await httpJson('GET', `http://127.0.0.1:${localPort}/ping`, {
        Authorization: `Bearer ${secret}`,
      });
    } catch (err) {
      closed = /ECONNREFUSED|ECONNRESET/.test(String(err && err.message));
    }
    assert.ok(closed, 'local HTTP port should be closed after stop');
  } finally {
    await new Promise((r) => server.close(r));
    fs.rmSync(home, { recursive: true, force: true });
  }
  pass('stop({unregister:true}) posts /device/unregister once and closes local port');
}

function assertAuthHelperAndSshArgs() {
  const secret = 'abc123secret';
  assert.strictEqual(isAuthorizedHeader({ authorization: `Bearer ${secret}` }, secret), true);
  assert.strictEqual(isAuthorizedHeader({ 'x-aanya-token': secret }, secret), true);
  assert.strictEqual(isAuthorizedHeader({ authorization: 'Bearer nope' }, secret), false);
  assert.strictEqual(isAuthorizedHeader({}, secret), false);

  const args = sshArgs({
    remotePort: 43210,
    localPort: 5555,
    user: 'ubuntu',
    host: 'api.example.com',
    keyPath: '/tmp/key',
    knownHostsPath: '/tmp/kh',
  });
  assert.ok(args.includes('-R'));
  assert.ok(args.includes('43210:127.0.0.1:5555'));
  assert.ok(args.includes('ubuntu@api.example.com'));
  assert.ok(args.includes('ExitOnForwardFailure=yes'));
  assert.ok(args.includes('UserKnownHostsFile=/tmp/kh'));
  assert.ok(args.includes('StrictHostKeyChecking=accept-new'));
  assert.ok(!args.some((a) => /StrictHostKeyChecking=no/.test(a)));
  assert.strictEqual(DEFAULT_SERVER_BRIDGE_PORT, 43210);
  pass('isAuthorizedHeader + sshArgs shape (no StrictHostKeyChecking=no)');
}

function assertKillTunnelNow() {
  const kills = [];
  const stub = {
    pid: 99901,
    kill(sig) {
      kills.push(sig);
    },
  };
  killTunnelNow(stub);
  assert.deepStrictEqual(kills, ['SIGKILL']);
  // Second call / no child must not throw.
  killTunnelNow(stub);
  assert.strictEqual(kills.length, 2);
  assert.doesNotThrow(() => killTunnelNow(null));
  assert.doesNotThrow(() => killTunnelNow(undefined));
  assert.doesNotThrow(() => killTunnelNow({}));
  pass('killTunnelNow SIGKILLs stub child; null/missing kill is a no-op');
}

async function assertDeathHandlersRegisteredOnce() {
  // Restore any handlers a prior failed run may have left, then measure baseline.
  _testing_removeDeathHandlers();
  const before = {};
  for (const sig of DEATH_SIGNALS) {
    before[sig] = process.listenerCount(sig);
  }
  before.exit = process.listenerCount('exit');

  const mk = () => createDeviceBridge({
    getServerUrl: () => 'http://127.0.0.1:9',
    getToken: () => 'tok',
    isSignedIn: () => true,
    skipTunnel: true,
    assumeTunnelUp: false,
    bridgeSecret: crypto.randomBytes(8).toString('hex'),
    log: () => {},
    logError: () => {},
    env: { AANYA_DESKTOP_BRIDGE: '1' },
  });

  const b1 = mk();
  await b1.start();
  for (const sig of DEATH_SIGNALS) {
    assert.strictEqual(
      process.listenerCount(sig),
      before[sig] + 1,
      `${sig} should gain exactly one listener after first start`,
    );
  }
  assert.strictEqual(process.listenerCount('exit'), before.exit + 1);

  // start() again on the same bridge (already running) must not double-register.
  await b1.start();
  for (const sig of DEATH_SIGNALS) {
    assert.strictEqual(process.listenerCount(sig), before[sig] + 1);
  }

  // A second bridge's start() must also reuse the once-installed handlers.
  const b2 = mk();
  await b2.start();
  for (const sig of DEATH_SIGNALS) {
    assert.strictEqual(
      process.listenerCount(sig),
      before[sig] + 1,
      `${sig} must stay at +1 after a second bridge start()`,
    );
  }
  assert.strictEqual(process.listenerCount('exit'), before.exit + 1);

  await b1.stop({ unregister: false });
  await b2.stop({ unregister: false });

  // Restore so this test does not leak handlers into the rest of the suite / process.
  _testing_removeDeathHandlers();
  for (const sig of DEATH_SIGNALS) {
    assert.strictEqual(process.listenerCount(sig), before[sig]);
  }
  assert.strictEqual(process.listenerCount('exit'), before.exit);
  pass('death handlers (SIGTERM/SIGINT/SIGHUP/exit) register exactly once across start()s');
}

function assertWatchdogArgsAndStopReaps() {
  const appPid = 112233;
  const sshPid = 445566;
  const wd = parentWatchdogArgs(appPid, sshPid);
  assert.strictEqual(wd.command, process.execPath);
  assert.strictEqual(wd.args[0], '-e');
  assert.ok(typeof wd.args[1] === 'string');
  assert.ok(wd.args[1].includes(String(appPid)), 'watchdog script embeds app pid');
  assert.ok(wd.args[1].includes(String(sshPid)), 'watchdog script embeds ssh pid');
  // Numeric embedding only — no shell string around the pids.
  assert.ok(/var a=112233,s=445566;/.test(wd.args[1]));

  // spawnParentWatchdog via a stub spawner — no real long-lived process.
  const spawned = [];
  const fakeChild = {
    pid: 778899,
    killed: null,
    kill(sig) {
      this.killed = sig;
    },
    unref() {},
  };
  const spawnImpl = (cmd, args, opts) => {
    spawned.push({ cmd, args, opts });
    return fakeChild;
  };
  const child = spawnParentWatchdog(appPid, sshPid, spawnImpl);
  assert.strictEqual(child, fakeChild);
  assert.strictEqual(spawned.length, 1);
  assert.strictEqual(spawned[0].cmd, process.execPath);
  assert.deepStrictEqual(spawned[0].args, wd.args);
  assert.strictEqual(spawned[0].opts.detached, true);
  assert.strictEqual(spawned[0].opts.stdio, 'ignore');

  // stop({unregister:false}) must tear the watchdog down too (via installFakeTunnel).
  const sshKills = [];
  const wdKills = [];
  const b = createDeviceBridge({
    getServerUrl: () => 'http://127.0.0.1:9',
    getToken: () => 'tok',
    isSignedIn: () => true,
    skipTunnel: true,
    bridgeSecret: 'x',
    log: () => {},
    logError: () => {},
    env: { AANYA_DESKTOP_BRIDGE: '1' },
  });
  b._internals.installFakeTunnel({
    tunnel: {
      pid: sshPid,
      kill(sig) { sshKills.push(sig); },
    },
    watchdog: {
      pid: 778899,
      kill(sig) { wdKills.push(sig); },
    },
  });
  assert.strictEqual(b.status().watchdog, true);
  // stop is async but kill path is sync — we still await to settle state.
  return b.stop({ unregister: false }).then(() => {
    assert.ok(wdKills.includes('SIGKILL'), `watchdog should be SIGKILLed on stop, got ${wdKills}`);
    assert.strictEqual(b.status().watchdog, false);
    assert.strictEqual(b._internals.getWatchdog(), null);
    // Ensure the stub spawner path left nothing running (we never spawned a real proc).
    assert.strictEqual(fakeChild.killed, null);
    pass('watchdog argv carries app+ssh pids; stop({unregister:false}) reaps watchdog');
  });
}

// ── Auth-stop / bounded-retry tests ───────────────────────────────

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/** Fake aanya-server whose status is switchable at runtime; records requests. */
async function startStatusServer(initialStatus) {
  const state = { status: initialStatus };
  const recorded = [];
  const server = http.createServer((req, res) => {
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => {
      recorded.push({
        method: req.method,
        url: req.url,
        auth: req.headers.authorization || '',
        status: state.status,
      });
      const ok = state.status === 200;
      const payload = Buffer.from(JSON.stringify(ok ? { ok: true } : { detail: 'nope' }), 'utf8');
      res.writeHead(state.status, {
        'Content-Type': 'application/json',
        'Content-Length': payload.length,
      });
      res.end(payload);
    });
  });
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  return {
    state,
    recorded,
    port: server.address().port,
    close: () => new Promise((r) => server.close(r)),
  };
}

function authBridge(port, home, getToken, extra = {}) {
  return createDeviceBridge({
    getServerUrl: () => `http://127.0.0.1:${port}`,
    getToken,
    isSignedIn: () => true,
    skipTunnel: true,
    assumeTunnelUp: true,
    skipHostKeyCheck: true,
    bridgeSecret: crypto.randomBytes(16).toString('hex'),
    homeDir: home,
    log: () => {},
    logError: () => {},
    env: { AANYA_DESKTOP_BRIDGE: '1' },
    ...extra,
  });
}

async function cycles(b, n) {
  for (let i = 0; i < n; i += 1) {
    await b.start();
    await sleep(15);
    await b.stop({ unregister: true });
    await sleep(15);
  }
}

async function assertAuthStopStaleToken() {
  const home = tmpDir('aanya-bridge-auth401-');
  const srv = await startStatusServer(401);
  try {
    const b = authBridge(srv.port, home, () => 'stale-token');
    await cycles(b, 6);
    assert.strictEqual(
      srv.recorded.length, 1,
      `expected exactly 1 request, got ${JSON.stringify(srv.recorded.map((r) => r.url))}`,
    );
    assert.strictEqual(srv.recorded[0].url, '/device/register');
    assert.strictEqual(
      srv.recorded.filter((r) => r.url === '/device/unregister').length, 0,
    );
    const st = b.status();
    assert.strictEqual(st.phase, 'unauthorized');
    assert.strictEqual(st.authStopped, true);
    assert.match(String(st.lastError), /session expired — sign in again/);
  } finally {
    await srv.close();
    fs.rmSync(home, { recursive: true, force: true });
  }
  pass('auth-stop: stale token -> exactly ONE request, then latched');
}

async function assertAuthStop429NeverRetried() {
  const home = tmpDir('aanya-bridge-auth429-');
  const srv = await startStatusServer(429);
  try {
    const b = authBridge(srv.port, home, () => 'locked-out-token');
    await cycles(b, 6);
    assert.strictEqual(srv.recorded.length, 1, `got ${srv.recorded.length} requests`);
    assert.strictEqual(srv.recorded[0].status, 429);
    const st = b.status();
    assert.ok(['unauthorized', 'locked'].includes(st.phase), `phase=${st.phase}`);
    assert.strictEqual(st.authStopped, true);
    assert.match(String(st.lastError), /429/);
    await sleep(100);
    assert.strictEqual(srv.recorded.length, 1, 'a request followed the 429');
  } finally {
    await srv.close();
    fs.rmSync(home, { recursive: true, force: true });
  }
  pass('auth-stop: 429 is never retried');
}

async function assertNewTokenReArmsOnce() {
  const home = tmpDir('aanya-bridge-rearm-');
  const srv = await startStatusServer(401);
  let token = 'stale-token';
  try {
    const b = authBridge(srv.port, home, () => token);
    await cycles(b, 3);
    assert.strictEqual(srv.recorded.length, 1);
    assert.strictEqual(b.status().authStopped, true);

    // User signs in again: new token + server now accepts it.
    token = 'fresh-token';
    srv.state.status = 200;
    await b.start();
    assert.strictEqual(srv.recorded.length, 2, 'new token must make exactly one attempt');
    assert.strictEqual(srv.recorded[1].url, '/device/register');
    assert.strictEqual(srv.recorded[1].auth, 'Bearer fresh-token');
    let st = b.status();
    assert.strictEqual(st.phase, 'registered');
    assert.strictEqual(st.authStopped, false);

    // Server turns against the (now-valid-before) session: the unregister is
    // the first request to see it, re-latches, and nothing follows it.
    srv.state.status = 401;
    await b.stop({ unregister: true });
    assert.strictEqual(srv.recorded.length, 3);
    assert.strictEqual(srv.recorded[2].url, '/device/unregister');
    assert.strictEqual(b.status().authStopped, true);
    await cycles(b, 3);
    assert.strictEqual(srv.recorded.length, 3, 'latched token made another request');

    // A third token that ALSO fails re-latches after exactly one request.
    token = 'third-token';
    await b.start();
    assert.strictEqual(srv.recorded.length, 4);
    assert.strictEqual(srv.recorded[3].auth, 'Bearer third-token');
    st = b.status();
    assert.strictEqual(st.phase, 'unauthorized');
    assert.strictEqual(st.authStopped, true);
    await cycles(b, 3);
    assert.strictEqual(srv.recorded.length, 4, 'failed new token was not re-latched');
  } finally {
    await srv.close();
    fs.rmSync(home, { recursive: true, force: true });
  }
  pass('auth-stop: a NEW token re-arms exactly once; a failing new token re-latches');
}

async function assertNoUnregisterOnceAuthStopped() {
  const home = tmpDir('aanya-bridge-nounreg-');
  const srv = await startStatusServer(401);
  try {
    const b = authBridge(srv.port, home, () => 'stale-token');
    await b.start();
    await sleep(15);
    assert.strictEqual(b.status().authStopped, true);
    const before = srv.recorded.length;
    for (let i = 0; i < 5; i += 1) {
      await b.stop({ unregister: true });
    }
    assert.strictEqual(
      srv.recorded.filter((r) => r.url === '/device/unregister').length, 0,
    );
    assert.strictEqual(srv.recorded.length, before, 'stop() sent a request while latched');
  } finally {
    await srv.close();
    fs.rmSync(home, { recursive: true, force: true });
  }
  pass('stop({unregister:true}) issues no request once auth-stopped');
}

function assertJitteredBackoff() {
  assert.strictEqual(jitteredBackoffMs(TUNNEL_RETRY_BASE_MS, () => 0), TUNNEL_RETRY_BASE_MS);
  const j = jitteredBackoffMs(TUNNEL_RETRY_BASE_MS, () => 0.999);
  assert.ok(j > TUNNEL_RETRY_BASE_MS, `jitter must add time, got ${j}`);
  assert.ok(j <= TUNNEL_RETRY_BASE_MS * 1.3, `jitter must stay <=30%, got ${j}`);
  // Base is clamped to the cap before jitter is added.
  assert.strictEqual(jitteredBackoffMs(10 * TUNNEL_RETRY_MAX_MS, () => 0), TUNNEL_RETRY_MAX_MS);
  assert.ok(jitteredBackoffMs(10 * TUNNEL_RETRY_MAX_MS, () => 0.999) <= TUNNEL_RETRY_MAX_MS * 1.3);
  assert.strictEqual(TUNNEL_RETRY_MAX_MS, 60_000);
  assert.strictEqual(MAX_TRANSIENT_RETRIES, 20);
  assert.strictEqual(PARKED_PROBE_MS, 300_000);
  assert.deepStrictEqual([...AUTH_STOP_STATUSES], [401, 403, 429]);
  pass('transient retry backoff is jittered and capped (constants exported)');
}

/** Real heartbeat timer (min 5s) — run the two slow heartbeat tests in parallel. */
async function assertHeartbeat429Latches() {
  const home = tmpDir('aanya-bridge-hb429-');
  const srv = await startStatusServer(200);
  try {
    const b = authBridge(srv.port, home, () => 'good-then-locked', {
      env: { AANYA_DESKTOP_BRIDGE: '1', AANYA_BRIDGE_HEARTBEAT: '5' },
    });
    await b.start();
    assert.strictEqual(b.status().phase, 'registered');
    srv.state.status = 429;
    await sleep(5400); // first heartbeat tick -> 429 -> latch
    const hb = srv.recorded.filter((r) => r.url === '/device/heartbeat');
    assert.strictEqual(hb.length, 1, `expected 1 heartbeat, got ${hb.length}`);
    assert.strictEqual(b.status().phase, 'unauthorized');
    assert.strictEqual(b.status().authStopped, true);
    await sleep(5400); // would-be second tick: heartbeat timer must be gone
    assert.strictEqual(
      srv.recorded.filter((r) => r.url === '/device/heartbeat').length, 1,
      'heartbeat kept firing through a 429',
    );
    await b.stop({ unregister: true });
    assert.strictEqual(
      srv.recorded.filter((r) => r.url === '/device/unregister').length, 0,
    );
  } finally {
    await srv.close();
    fs.rmSync(home, { recursive: true, force: true });
  }
  pass('heartbeat 429 latches: no further heartbeat, no unregister');
}

async function assertTransientFailuresParkThenProbe() {
  const home = tmpDir('aanya-bridge-park-');
  const srv = await startStatusServer(200);
  try {
    const b = authBridge(srv.port, home, () => 'valid-token', {
      env: { AANYA_DESKTOP_BRIDGE: '1', AANYA_BRIDGE_HEARTBEAT: '5' },
      maxTransientRetries: 2,
      parkedProbeMs: 400,
    });
    await b.start();
    assert.strictEqual(b.status().phase, 'registered');
    srv.state.status = 503; // transient, NOT auth
    await sleep(10_400); // two heartbeat ticks -> 2 consecutive failures -> park
    let st = b.status();
    assert.strictEqual(st.parked, true, `expected parked, phase=${st.phase}`);
    assert.strictEqual(st.phase, 'error');
    assert.match(String(st.lastError), /gave up after 2 attempts/);
    assert.strictEqual(st.authStopped, false, '5xx must not latch auth');
    // While parked only the slow probe runs; server still 503 => stays parked.
    const n = srv.recorded.length;
    await sleep(1300);
    const probes = srv.recorded.length - n;
    assert.ok(probes >= 1 && probes <= 4, `probe count ${probes}`);
    assert.strictEqual(b.status().parked, true);
    assert.strictEqual(b.status().phase, 'error');
    // Server recovers: the next probe re-registers and un-parks.
    srv.state.status = 200;
    await sleep(1000);
    st = b.status();
    assert.strictEqual(st.parked, false);
    assert.strictEqual(st.phase, 'registered');
    await b.stop({ unregister: true });
  } finally {
    await srv.close();
    fs.rmSync(home, { recursive: true, force: true });
  }
  pass('transient failures park after the cap; slow probe self-heals');
}

async function main() {
  assertAuthHelperAndSshArgs();
  assertKillTunnelNow();
  assertPortsAndForwardFail();
  assertHostKeyDecisions();
  assertDeviceId();
  await assertHttpBridge();
  await assertRegisterBodyAndSecretNeverLogged();
  await assertUnregisterAndClose();
  await assertDeathHandlersRegisteredOnce();
  await assertWatchdogArgsAndStopReaps();
  await assertAuthStopStaleToken();
  await assertAuthStop429NeverRetried();
  await assertNewTokenReArmsOnce();
  await assertNoUnregisterOnceAuthStopped();
  assertJitteredBackoff();
  await Promise.all([assertHeartbeat429Latches(), assertTransientFailuresParkThenProbe()]);

  console.log(`\n${passed} passed`);
}

main().catch((err) => {
  console.error('FAIL ', err && err.stack ? err.stack : err);
  process.exit(1);
});
