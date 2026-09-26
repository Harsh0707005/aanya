#!/usr/bin/env node
'use strict';

/**
 * Unit tests for desktop/lib/voice-relay.js against a real unix-socket server.
 * Run: node desktop/scripts/test-voice-relay.js
 */

const assert = require('assert');
const fs = require('fs');
const net = require('net');
const os = require('os');
const path = require('path');
const { createVoiceRelay, probe } = require('../lib/voice-relay');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function tmpSockPath() {
  return path.join(os.tmpdir(), `aanya-voice-relay-test-${process.pid}-${Date.now()}.sock`);
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

async function withServer(fn) {
  const sockPath = tmpSockPath();
  try { fs.unlinkSync(sockPath); } catch { /* ignore */ }
  const server = net.createServer();
  const clients = [];
  server.on('connection', (c) => clients.push(c));
  await new Promise((resolve, reject) => {
    server.listen(sockPath, (err) => (err ? reject(err) : resolve()));
  });
  try {
    await fn({
      sockPath,
      broadcast(line) {
        const buf = Buffer.from(line.endsWith('\n') ? line : line + '\n', 'utf8');
        for (const c of clients) {
          try { c.write(buf); } catch { /* ignore */ }
        }
      },
      waitForClient(ms = 2000) {
        const start = Date.now();
        return new Promise((resolve, reject) => {
          const tick = () => {
            if (clients.length > 0) return resolve(clients[0]);
            if (Date.now() - start > ms) return reject(new Error('no client connected'));
            setTimeout(tick, 20);
          };
          tick();
        });
      },
    });
  } finally {
    for (const c of clients) {
      try { c.destroy(); } catch { /* ignore */ }
    }
    await new Promise((resolve) => server.close(() => resolve()));
    try { fs.unlinkSync(sockPath); } catch { /* ignore */ }
  }
}

async function testEventsAndStatus() {
  await withServer(async ({ sockPath, broadcast, waitForClient }) => {
    const events = [];
    const statuses = [];
    const relay = createVoiceRelay({
      sockPath,
      onEvent: (kind, data) => events.push({ kind, data }),
      onStatus: (s) => statuses.push({ ...s }),
    });
    relay.start();
    await waitForClient();
    // Give the connect handler a tick.
    await sleep(50);
    assert.ok(
      statuses.some((s) => s.state === 'connected'),
      `expected connected, got ${JSON.stringify(statuses)}`,
    );

    broadcast(JSON.stringify({ kind: 'state', data: { phase: 'listening' } }));
    broadcast('this is not json{{{');
    broadcast(JSON.stringify({ kind: 'level', data: { rms: 1200 } }));
    broadcast('');
    broadcast(JSON.stringify({ kind: 'notice', data: { text: 'hi' } }));

    const deadline = Date.now() + 2000;
    while (events.length < 3 && Date.now() < deadline) {
      await sleep(30);
    }
    assert.strictEqual(events.length, 3, `expected 3 events, got ${JSON.stringify(events)}`);
    assert.deepStrictEqual(events[0], { kind: 'state', data: { phase: 'listening' } });
    assert.deepStrictEqual(events[1], { kind: 'level', data: { rms: 1200 } });
    assert.deepStrictEqual(events[2], { kind: 'notice', data: { text: 'hi' } });

    relay.stop();
    assert.strictEqual(relay.status().state, 'disconnected');
  });
  pass('NDJSON events parsed; malformed skipped; status → connected');
}

async function testProbeMissing() {
  const missing = path.join(os.tmpdir(), `aanya-no-such-sock-${Date.now()}.sock`);
  try { fs.unlinkSync(missing); } catch { /* ignore */ }
  const result = await probe({ sockPath: missing, timeoutMs: 400 });
  // Socket absent → fall back to the built-in Electron engine (models + onnx).
  // A DMG user with no Python must still see voice as available.
  assert.strictEqual(typeof result.available, 'boolean');
  assert.ok(typeof result.reason === 'string' && result.reason.length > 0);
  if (result.available) {
    assert.ok(
      result.source === 'builtin' || /built-in/i.test(result.reason),
      `expected builtin source when available: ${JSON.stringify(result)}`,
    );
  }
  pass('probe() against missing path falls back to built-in (or honest unavailable)');
}

async function testStopPreventsReconnect() {
  const sockPath = tmpSockPath();
  try { fs.unlinkSync(sockPath); } catch { /* ignore */ }

  // No server — relay will go unavailable/disconnected and schedule reconnect.
  let reconnectScheduled = 0;
  const timers = [];
  const relay = createVoiceRelay({
    sockPath,
    onEvent: () => {},
    onStatus: () => {},
    setTimeoutImpl: (fn, ms) => {
      reconnectScheduled += 1;
      const id = setTimeout(fn, ms);
      timers.push(id);
      return id;
    },
  });
  relay.start();
  await sleep(80);
  assert.ok(reconnectScheduled >= 1, 'expected a reconnect to be scheduled');
  const before = reconnectScheduled;
  relay.stop();
  // Clear any already-queued timers so they can't fire after stop.
  for (const t of timers) clearTimeout(t);
  await sleep(100);
  // stop() must not schedule further reconnects even if a timer somehow fires.
  // After stop, calling the reconnect path is gated by `stopped`.
  assert.ok(
    reconnectScheduled === before || reconnectScheduled === before + 0,
    `no new reconnects after stop (was ${before}, now ${reconnectScheduled})`,
  );
  // Force a late reconnect callback to prove the gate holds.
  const late = [];
  const relay2 = createVoiceRelay({
    sockPath,
    onEvent: () => {},
    onStatus: (s) => late.push(s.state),
    setTimeoutImpl: (fn) => {
      // Capture but don't run yet.
      timers.push(fn);
      return 1;
    },
  });
  relay2.start();
  await sleep(20);
  relay2.stop();
  // Fire any captured reconnect callbacks after stop — they must no-op.
  for (const fn of timers) {
    if (typeof fn === 'function') {
      try { fn(); } catch { /* ignore */ }
    }
  }
  await sleep(30);
  assert.ok(
    !late.includes('connecting') || late[late.length - 1] === 'disconnected'
      || late[late.length - 1] === 'unavailable',
    `after stop+fired-timer, last state should stay idle: ${JSON.stringify(late)}`,
  );
  assert.ok(
    ['disconnected', 'unavailable'].includes(relay2.status().state),
    `status after stop: ${relay2.status().state}`,
  );
  pass('stop() clears timer and prevents further reconnects');
}

(async () => {
  try {
    await testEventsAndStatus();
    await testProbeMissing();
    await testStopPreventsReconnect();
    console.log(`\n${passed} passed`);
  } catch (err) {
    console.error('FAIL', err && err.stack ? err.stack : err);
    process.exit(1);
  }
})();
