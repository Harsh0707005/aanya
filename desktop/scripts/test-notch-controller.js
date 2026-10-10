#!/usr/bin/env node
'use strict';

/**
 * Hermetic tests for desktop/lib/notch-window.js engine management — a fake
 * voice engine, no Electron window, no microphone.
 *
 *   - voice never runs while signed out, and stops on sign-out
 *   - a new token (sign-in, renewal, another account) restarts the engine
 *     with that token; the same token does not
 *   - macOS microphone permission is checked before the mic opens: asked
 *     once when undecided, a denial stops it and calls onMicDenied, and a
 *     later grant (recheckMic) starts it without a restart
 *   - a mic denial reported by the engine itself stops it instead of retrying
 *
 * Run: node desktop/scripts/test-notch-controller.js
 */

const assert = require('assert');
const { createNotchController } = require('../lib/notch-window');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function fakeEngineFactory(log) {
  return (handlers) => {
    let running = false;
    const engine = {
      handlers,
      async start(opts) {
        log.push({ op: 'start', token: opts && opts.token, serverUrl: opts && opts.serverUrl });
        await new Promise((r) => setTimeout(r, 5));
        running = true;
        handlers.onStatus({ state: 'connected', detail: 'fake' });
        return engine.status();
      },
      async stop() {
        log.push({ op: 'stop' });
        running = false;
        handlers.onStatus({ state: 'disconnected', detail: 'stopped' });
        return engine.status();
      },
      status() { return { running, state: running ? 'connected' : 'disconnected', engine: running ? 'connected' : 'disconnected' }; },
    };
    log.engine = engine;
    return engine;
  };
}

function setup({ auth, mic = 'granted', askResult = true } = {}) {
  const log = [];
  const state = {
    auth: auth || { signedIn: true, token: 'tok-A', serverUrl: 'https://api.example.test' },
    mic,
    askCalls: 0,
    denied: [],
  };
  const ctl = createNotchController({
    getEnabled: () => true,
    getAuth: () => state.auth,
    useRelay: false,
    createEngine: fakeEngineFactory(log),
    micAccess: {
      status: () => state.mic,
      ask: async () => { state.askCalls += 1; state.mic = askResult ? 'granted' : 'denied'; return askResult; },
    },
    onMicDenied: (info) => state.denied.push(info),
  });
  return { ctl, log, state, ops: () => log.map((e) => (e.op === 'start' ? `start:${e.token}` : e.op)) };
}

async function testSignedOutNeverStarts() {
  const { ctl, ops, state } = setup({ auth: { signedIn: false, token: '', serverUrl: 'x' } });
  ctl.refresh();
  await ctl.settled();
  assert.deepStrictEqual(ops(), [], 'no engine while signed out');
  assert.strictEqual(ctl.status().engine, 'unavailable');
  assert.ok(/sign in/i.test(ctl.status().reason));

  state.auth = { signedIn: true, token: 'tok-A', serverUrl: 'https://api.example.test' };
  ctl.syncAuth();
  await ctl.settled();
  assert.deepStrictEqual(ops(), ['start:tok-A'], 'starts on sign-in with the current token');
  pass('voice stays off while signed out and starts on sign-in');
}

async function testTokenChangeRestarts() {
  const { ctl, ops, state } = setup();
  ctl.refresh();
  await ctl.settled();
  ctl.syncAuth();
  await ctl.settled();
  assert.deepStrictEqual(ops(), ['start:tok-A'], 'same token: no restart');

  state.auth = { ...state.auth, token: 'tok-B' };
  ctl.syncAuth();
  await ctl.settled();
  assert.deepStrictEqual(ops(), ['start:tok-A', 'stop', 'start:tok-B'], 'new token: restart with it');

  state.auth = { signedIn: false, token: '', serverUrl: state.auth.serverUrl };
  ctl.syncAuth();
  await ctl.settled();
  assert.deepStrictEqual(ops().slice(-1), ['stop'], 'sign-out stops the mic');
  pass('a new token restarts the engine with it; sign-out stops it');
}

async function testStopDuringStartIsOrdered() {
  const { ctl, ops, state } = setup();
  // Signing out before the queued start runs: it never starts at all.
  ctl.refresh();
  state.auth = { signedIn: false, token: '', serverUrl: 'x' };
  ctl.syncAuth();
  await ctl.settled();
  assert.deepStrictEqual(ops(), [], 'signed out before it ran: never started');

  // Signing out while the start is mid-flight (loading): stop lands after it.
  state.auth = { signedIn: true, token: 'tok-A', serverUrl: 'x' };
  ctl.syncAuth();
  while (!ops().length) await new Promise((r) => setImmediate(r));
  state.auth = { signedIn: false, token: '', serverUrl: 'x' };
  ctl.syncAuth(); // sign-out queued behind the start
  await ctl.settled();
  assert.deepStrictEqual(ops(), ['start:tok-A', 'stop'], 'the stop lands after the start, never before');
  assert.strictEqual(ctl.status().engine, 'unavailable');
  pass('start and stop are serialized: a sign-out mid-start ends with the mic off');
}

async function testMicPermission() {
  // Undecided: ask once, granted → start.
  let t = setup({ mic: 'not-determined', askResult: true });
  t.ctl.refresh();
  await t.ctl.settled();
  assert.strictEqual(t.state.askCalls, 1);
  assert.deepStrictEqual(t.ops(), ['start:tok-A']);

  // Undecided, user says no → no start, one onMicDenied.
  t = setup({ mic: 'not-determined', askResult: false });
  t.ctl.refresh();
  await t.ctl.settled();
  assert.deepStrictEqual(t.ops(), [], 'mic never opened');
  assert.strictEqual(t.state.denied.length, 1);
  assert.strictEqual(t.ctl.status().engine, 'unavailable');
  assert.strictEqual(t.ctl.status().blockedBy, 'mic');

  // Denied: no ask, no start; recheck while still denied does nothing.
  t = setup({ mic: 'denied' });
  t.ctl.refresh();
  await t.ctl.settled();
  assert.strictEqual(t.state.askCalls, 0);
  assert.deepStrictEqual(t.ops(), []);
  assert.strictEqual(t.ctl.recheckMic(), false);
  await t.ctl.settled();
  assert.deepStrictEqual(t.ops(), []);

  // User turns it on in System Settings, comes back → starts without restart.
  t.state.mic = 'granted';
  assert.strictEqual(t.ctl.recheckMic(), true);
  await t.ctl.settled();
  assert.deepStrictEqual(t.ops(), ['start:tok-A']);
  assert.strictEqual(t.ctl.status().blockedBy, undefined);
  pass('mic permission: asked once, denial stops + explains, a later grant starts voice on focus');
}

async function testEngineReportedDenialStops() {
  const t = setup();
  t.ctl.refresh();
  await t.ctl.settled();
  assert.deepStrictEqual(t.ops(), ['start:tok-A']);
  t.log.engine.handlers.onStatus({ state: 'unavailable', detail: 'denied', micDenied: true });
  await t.ctl.settled();
  assert.deepStrictEqual(t.ops(), ['start:tok-A', 'stop'], 'engine stopped instead of retrying the mic');
  assert.strictEqual(t.state.denied.length, 1);
  assert.strictEqual(t.ctl.status().blockedBy, 'mic');
  pass('a denial reported by the capture window stops the engine and explains once');
}

async function main() {
  await testSignedOutNeverStarts();
  await testTokenChangeRestarts();
  await testStopDuringStartIsOrdered();
  await testMicPermission();
  await testEngineReportedDenialStops();
  console.log(`\n${passed} passed`);
}

main().catch((err) => {
  console.error('FAIL ', err && err.stack ? err.stack : err);
  process.exit(1);
});
