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

async function main() {
  assertAuthHelperAndSshArgs();
  assertPortsAndForwardFail();
  assertHostKeyDecisions();
  assertDeviceId();
  await assertHttpBridge();
  await assertRegisterBodyAndSecretNeverLogged();
  await assertUnregisterAndClose();

  console.log(`\n${passed} passed`);
}

main().catch((err) => {
  console.error('FAIL ', err && err.stack ? err.stack : err);
  process.exit(1);
});
