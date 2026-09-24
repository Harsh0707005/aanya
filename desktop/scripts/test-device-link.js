'use strict';

/**
 * Unit tests for desktop/lib/device-link.js.
 * Plain node + assert — no Electron, no real aanya-server, no real notifications.
 * Run: npm run test:device-link  (from desktop/)
 */

const assert = require('assert');
const { EventEmitter } = require('events');
const fs = require('fs');
const os = require('os');
const path = require('path');

const link = require('../lib/device-link');

const {
  createDeviceLink,
  deviceWsUrl,
  backoffMs,
  buildHelloFrame,
  buildMacNotificationArgv,
  executeCall,
  isAuthStopCloseCode,
  CAPABILITIES,
  MIN_BACKOFF_MS,
  MAX_BACKOFF_MS,
  USE_SESSION_REFUSAL,
} = link;

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function tmpDir(prefix) {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

function assertCapabilities() {
  assert.ok(CAPABILITIES.includes('run_shell'));
  assert.ok(CAPABILITIES.includes('terminal'));
  assert.ok(CAPABILITIES.includes('mac_notification'));
  // Mac eyes + browser are advertised now (see test-device-tools.js).
  for (const name of [
    'screen_capture', 'view_image', 'image_locate', 'browser_vision',
    'desktop_control', 'family:browser',
  ]) {
    assert.ok(CAPABILITIES.includes(name), `must advertise ${name}`);
  }
  const forbidden = [
    'contacts_integration',
    'whatsapp_local',
    'teams_local',
    'read_file',
    'write_file',
  ];
  for (const name of forbidden) {
    assert.ok(!CAPABILITIES.includes(name), `must NOT advertise ${name}`);
  }

  const hello = buildHelloFrame({
    deviceId: 'test-device-abc',
    name: 'TestHost',
    platform: 'darwin',
    capabilities: CAPABILITIES,
    version: '1.0.13',
  });
  assert.strictEqual(hello.type, 'hello');
  assert.strictEqual(hello.device_id, 'test-device-abc');
  assert.strictEqual(hello.name, 'TestHost');
  assert.strictEqual(hello.platform, 'darwin');
  assert.strictEqual(hello.version, '1.0.13');
  assert.deepStrictEqual(hello.capabilities, [...CAPABILITIES]);
  pass('hello frame: device_id/name/platform/capabilities (exact set)');
}

function assertWsUrl() {
  assert.strictEqual(
    deviceWsUrl('https://api.doitaanya.com'),
    'wss://api.doitaanya.com/device/ws',
  );
  assert.strictEqual(
    deviceWsUrl('https://api.doitaanya.com/'),
    'wss://api.doitaanya.com/device/ws',
  );
  assert.strictEqual(
    deviceWsUrl('https://api.doitaanya.com///'),
    'wss://api.doitaanya.com/device/ws',
  );
  assert.strictEqual(
    deviceWsUrl('http://127.0.0.1:8010'),
    'ws://127.0.0.1:8010/device/ws',
  );
  assert.strictEqual(
    deviceWsUrl('http://localhost:8010/'),
    'ws://localhost:8010/device/ws',
  );
  assert.strictEqual(
    deviceWsUrl('https://example.com:8443/v1'),
    'wss://example.com:8443/device/ws',
  );
  pass('ws URL: http→ws, https→wss, trailing slashes, explicit port');
}

function assertBackoff() {
  // Fixed random = 0 → no jitter, pure exponential.
  assert.strictEqual(backoffMs(1, () => 0), MIN_BACKOFF_MS);
  assert.strictEqual(backoffMs(2, () => 0), MIN_BACKOFF_MS * 2);
  assert.strictEqual(backoffMs(3, () => 0), MIN_BACKOFF_MS * 4);
  assert.strictEqual(backoffMs(10, () => 0), MAX_BACKOFF_MS); // capped
  // Jitter is in [0, 0.3*base)
  const withJitter = backoffMs(1, () => 0.999);
  assert.ok(withJitter >= MIN_BACKOFF_MS);
  assert.ok(withJitter < MIN_BACKOFF_MS + MIN_BACKOFF_MS * 0.3 + 1);
  pass('backoff maths: exponential + jitter + 15s cap (no sleep)');
}

function assertAuthStopCodes() {
  assert.strictEqual(isAuthStopCloseCode(4401), true);
  assert.strictEqual(isAuthStopCloseCode(4408), true);
  assert.strictEqual(isAuthStopCloseCode(1000), false);
  assert.strictEqual(isAuthStopCloseCode(4503), false);
  pass('auth-stop close codes: 4401/4408 only');
}

async function assertRunShellReal() {
  const result = await executeCall(
    {
      type: 'call',
      id: 'c1',
      tool: 'run_shell',
      args: { command: 'echo device-link-ok && uname -m' },
      timeout_s: 10,
    },
    {},
  );
  assert.strictEqual(result.type, 'result');
  assert.strictEqual(result.id, 'c1');
  assert.strictEqual(result.ok, true);
  assert.ok(result.payload);
  assert.strictEqual(typeof result.payload.exit_code, 'number');
  assert.strictEqual(result.payload.exit_code, 0);
  assert.strictEqual(typeof result.payload.stdout, 'string');
  assert.strictEqual(typeof result.payload.stderr, 'string');
  assert.strictEqual(typeof result.payload.timed_out, 'boolean');
  assert.ok(
    result.payload.stdout.includes('device-link-ok'),
    `expected echo output, got: ${result.payload.stdout}`,
  );
  assert.ok(result.payload.stdout.trim().length > 0);
  pass('run_shell call → ok + shell payload; real echo/uname executed');
}

async function assertRefusals() {
  let shellRan = false;
  const fakeShell = async () => {
    shellRan = true;
    return { exit_code: 0, stdout: 'SHOULD NOT RUN', stderr: '', timed_out: false };
  };

  const termRead = await executeCall(
    {
      type: 'call',
      id: 't1',
      tool: 'terminal',
      args: { action: 'read' },
      timeout_s: 5,
    },
    { runShellImpl: fakeShell },
  );
  assert.strictEqual(termRead.ok, false);
  assert.ok(
    String(termRead.error).includes("action='read'")
      || String(termRead.error).includes('action=\'read\''),
    `expected action refusal, got: ${termRead.error}`,
  );
  assert.strictEqual(shellRan, false, 'terminal(read) must not execute');

  const useSession = await executeCall(
    {
      type: 'call',
      id: 't2',
      tool: 'run_shell',
      args: { command: 'echo hi', use_session: true },
      timeout_s: 5,
    },
    { runShellImpl: fakeShell },
  );
  assert.strictEqual(useSession.ok, false);
  assert.ok(
    String(useSession.error).includes('use_session')
      || String(useSession.error).includes(USE_SESSION_REFUSAL.slice(0, 20)),
  );
  assert.strictEqual(shellRan, false, 'use_session must not execute');

  const unadvertised = await executeCall(
    {
      type: 'call',
      id: 't3',
      tool: 'contacts_integration',
      args: { action: 'list' },
      timeout_s: 5,
    },
    { runShellImpl: fakeShell },
  );
  assert.strictEqual(unadvertised.ok, false);
  assert.ok(
    String(unadvertised.error).toLowerCase().includes('not supported'),
    `expected not-supported, got: ${unadvertised.error}`,
  );
  assert.strictEqual(shellRan, false, 'unadvertised tool must not execute');

  pass('refusals: terminal(read), use_session, unadvertised — none execute');
}

function assertMacNotificationArgv() {
  const built = buildMacNotificationArgv({
    title: 'Hello "World"',
    message: 'Line with \\ backslash',
    subtitle: 'sub',
    sound: 'Glass',
  });
  assert.strictEqual(built.ok, true);
  assert.ok(Array.isArray(built.argv));
  assert.strictEqual(built.argv[0], '/usr/bin/osascript');
  assert.strictEqual(built.argv[1], '-e');
  const script = built.argv[2];
  assert.ok(script.includes('display notification'), script);
  assert.ok(script.includes('with title'), script);
  // JSON-escaped quotes/backslashes must appear in the script, not raw.
  assert.ok(script.includes('\\"') || script.includes('"Hello \\"World\\""'), script);
  assert.ok(script.includes('sound name'), script);
  assert.ok(script.includes('Glass'), script);

  const missing = buildMacNotificationArgv({ title: '', message: 'x' });
  assert.strictEqual(missing.ok, false);

  // Inject a fake spawn — assert argv, do NOT post a real notification.
  let spawned = null;
  const fakeSpawn = (cmd, args) => {
    spawned = { cmd, args };
    const ee = new EventEmitter();
    ee.stdout = new EventEmitter();
    ee.stderr = new EventEmitter();
    ee.kill = () => {};
    process.nextTick(() => ee.emit('close', 0));
    return ee;
  };

  return executeCall(
    {
      type: 'call',
      id: 'n1',
      tool: 'mac_notification',
      args: { title: 'T', message: 'M', sound: 'Ping' },
      timeout_s: 5,
    },
    { spawnImpl: fakeSpawn },
  ).then((result) => {
    assert.strictEqual(result.ok, true);
    assert.ok(result.payload && typeof result.payload.text === 'string');
    assert.ok(spawned, 'osascript should have been spawned');
    assert.ok(spawned.cmd.includes('osascript') || spawned.cmd === '/usr/bin/osascript');
    const joined = [spawned.cmd, ...(spawned.args || [])].join(' ');
    assert.ok(joined.includes('display notification'), joined);
    assert.ok(joined.includes('T') && joined.includes('M'), joined);
    pass('mac_notification: escaped argv with display notification (fake spawn)');
  });
}

function assertAuthFailureStopsReconnect() {
  const userData = tmpDir('aanya-link-auth-');
  const scheduled = [];
  const fakeTimers = {
    setTimeout: (fn, ms) => {
      scheduled.push({ fn, ms });
      return scheduled.length;
    },
    clearTimeout: () => {},
    setInterval: () => 1,
    clearInterval: () => {},
  };

  // Fake WebSocket that emits open then close(4401).
  class FakeWs extends EventEmitter {
    constructor() {
      super();
      this.readyState = 0;
      this.sent = [];
      process.nextTick(() => {
        this.readyState = 1;
        this.emit('open');
        process.nextTick(() => {
          this.readyState = 3;
          this.emit('close', 4401);
        });
      });
    }
    send(data) { this.sent.push(String(data)); }
    close() { this.readyState = 3; this.emit('close', 1000); }
    terminate() { this.readyState = 3; }
  }

  const dl = createDeviceLink({
    getServerUrl: () => 'https://example.com',
    getToken: () => 'bad-token',
    isSignedIn: () => true,
    userDataDir: userData,
    appVersion: '1.0.0',
    wsFactory: FakeWs,
    timers: fakeTimers,
    randomFn: () => 0,
  });

  dl.start();
  // Let the fake socket fire open + close(4401).
  return new Promise((resolve) => {
    setTimeout(() => {
      const st = dl.status();
      assert.strictEqual(st.phase, 'auth-failed', `phase=${st.phase}`);
      // No reconnect should have been scheduled after auth failure.
      assert.strictEqual(
        scheduled.length,
        0,
        `auth-failed must not schedule reconnect, got ${scheduled.length}`,
      );
      dl.stopNow();
      try { fs.rmSync(userData, { recursive: true, force: true }); } catch { /* ignore */ }
      pass('auth-failure (4401) stops reconnect — no backoff scheduled');
      resolve();
    }, 30);
  });
}

function assertErrorFrameStopsReconnect() {
  const userData = tmpDir('aanya-link-err-');
  const scheduled = [];
  const fakeTimers = {
    setTimeout: (fn, ms) => {
      scheduled.push({ fn, ms });
      return scheduled.length;
    },
    clearTimeout: () => {},
    setInterval: () => 1,
    clearInterval: () => {},
  };

  let instance;
  class FakeWs extends EventEmitter {
    constructor() {
      super();
      instance = this;
      this.readyState = 0;
      this.sent = [];
      process.nextTick(() => {
        this.readyState = 1;
        this.emit('open');
      });
    }
    send(data) { this.sent.push(String(data)); }
    close() { this.readyState = 3; this.emit('close', 1000); }
    terminate() { this.readyState = 3; }
  }

  const dl = createDeviceLink({
    getServerUrl: () => 'https://example.com',
    getToken: () => 'tok',
    isSignedIn: () => true,
    userDataDir: userData,
    appVersion: '1.0.0',
    wsFactory: FakeWs,
    timers: fakeTimers,
    randomFn: () => 0,
  });
  dl.start();

  return new Promise((resolve) => {
    setTimeout(() => {
      assert.ok(instance, 'ws constructed');
      // Simulate server error frame then close.
      instance.emit('message', JSON.stringify({
        type: 'error',
        error: 'Unauthorized — invalid token',
      }));
      instance.readyState = 3;
      instance.emit('close', 1000);
      setTimeout(() => {
        const st = dl.status();
        assert.strictEqual(st.phase, 'auth-failed', `phase=${st.phase}`);
        assert.ok(st.lastError && /unauthorized|invalid token/i.test(st.lastError));
        assert.strictEqual(scheduled.length, 0, 'must not reconnect after auth error frame');
        dl.stopNow();
        try { fs.rmSync(userData, { recursive: true, force: true }); } catch { /* ignore */ }
        pass('error frame (auth) records lastError and stops reconnect');
        resolve();
      }, 20);
    }, 20);
  });
}

function assertHelloOnOpen() {
  const userData = tmpDir('aanya-link-hello-');
  let instance;
  class FakeWs extends EventEmitter {
    constructor() {
      super();
      instance = this;
      this.readyState = 0;
      this.sent = [];
      process.nextTick(() => {
        this.readyState = 1;
        this.emit('open');
      });
    }
    send(data) { this.sent.push(String(data)); }
    close() {}
    terminate() {}
  }

  const dl = createDeviceLink({
    getServerUrl: () => 'http://127.0.0.1:8010',
    getToken: () => 'session-tok',
    isSignedIn: () => true,
    userDataDir: userData,
    appVersion: '9.9.9',
    hostname: 'unit-test-host',
    platform: 'darwin',
    wsFactory: FakeWs,
    timers: {
      setTimeout: (fn) => { process.nextTick(fn); return 1; },
      clearTimeout: () => {},
      setInterval: () => 1,
      clearInterval: () => {},
    },
  });
  dl.start();

  return new Promise((resolve) => {
    setTimeout(() => {
      assert.ok(instance && instance.sent.length >= 1, 'hello should be sent on open');
      const hello = JSON.parse(instance.sent[0]);
      assert.strictEqual(hello.type, 'hello');
      assert.ok(hello.device_id);
      assert.strictEqual(hello.name, 'unit-test-host');
      assert.strictEqual(hello.platform, 'darwin');
      assert.strictEqual(hello.version, '9.9.9');
      assert.deepStrictEqual(hello.capabilities, [...CAPABILITIES]);
      // device_id persisted under userData, not ~/.aanya
      const idFile = path.join(userData, '.aanya', 'device_id');
      assert.ok(fs.existsSync(idFile), `expected ${idFile}`);
      assert.strictEqual(fs.readFileSync(idFile, 'utf8').trim(), hello.device_id);
      dl.stopNow();
      try { fs.rmSync(userData, { recursive: true, force: true }); } catch { /* ignore */ }
      pass('on open: hello sent; device_id under userData/.aanya');
      resolve();
    }, 40);
  });
}

async function main() {
  assertCapabilities();
  assertWsUrl();
  assertBackoff();
  assertAuthStopCodes();
  await assertRunShellReal();
  await assertRefusals();
  await assertMacNotificationArgv();
  await assertAuthFailureStopsReconnect();
  await assertErrorFrameStopsReconnect();
  await assertHelloOnOpen();

  console.log(`\n${passed} passed`);
}

main().catch((err) => {
  console.error('FAIL ', err && err.stack ? err.stack : err);
  process.exit(1);
});
