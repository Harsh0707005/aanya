'use strict';

/**
 * Tests for the updater's check cadence: computeCheckDelay (pure), the
 * self-scheduling loop with failure backoff, and notifyActive() throttling.
 * Plain node + assert; fake fetch + fake clock/timers, no network, no electron.
 * Run: npm run test:updater-cadence  (from desktop/)
 */

const assert = require('assert');
const os = require('os');
const path = require('path');

const {
  computeCheckDelay,
  createUpdater,
  CHECK_INTERVAL_MS,
  MAX_BACKOFF_MS,
  ACTIVE_CHECK_MIN_GAP_MS,
} = require('../lib/updater');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

const MIN = 60 * 1000;

function manifestFor(version) {
  return {
    version,
    dmg_url: `https://example.com/aanya-desktop-${version}-arm64.dmg`,
    sha256: 'a'.repeat(64),
    size_bytes: 1000,
    released_at: '2026-09-24T00:00:00Z',
    min_macos: '13.0',
  };
}

/** Fake fetch: `mode` is 'ok' (same version → up to date) or 'fail'. */
function makeHarness({ mode = 'ok', started = false } = {}) {
  const h = { mode, fetches: 0, clock: 1_000_000, timers: [], cleared: 0 };
  const fetchImpl = async () => {
    h.fetches += 1;
    if (h.mode === 'fail') throw new Error('offline');
    const m = manifestFor('1.0.19');
    return { ok: true, status: 200, text: async () => JSON.stringify(m) };
  };
  const timers = {
    setTimeout: (fn, ms) => {
      // A timer that has fired is no longer pending, like a real one.
      const t = { ms, active: true, unref() {} };
      t.fn = () => { t.active = false; return fn(); };
      h.timers.push(t);
      return t;
    },
    clearTimeout: (t) => {
      if (t && t.active) { t.active = false; h.cleared += 1; }
    },
  };
  h.active = () => h.timers.filter((t) => t.active);
  h.updater = createUpdater({
    isPackaged: true,
    currentVersion: '1.0.19',
    exePath: '/Applications/aanya.app/Contents/MacOS/aanya',
    userDataDir: path.join(os.tmpdir(), `aanya-cadence-${process.pid}`),
    feedUrl: 'https://example.com/latest.json',
    fetchImpl,
    now: () => h.clock,
    timers,
  });
  if (started) h.updater.start();
  return h;
}

function assertComputeDelay() {
  const base = 3 * MIN;
  const max = 30 * MIN;
  assert.strictEqual(computeCheckDelay({ failures: 0, baseMs: base, maxMs: max }), 3 * MIN);
  assert.strictEqual(computeCheckDelay({ failures: 1, baseMs: base, maxMs: max }), 6 * MIN);
  assert.strictEqual(computeCheckDelay({ failures: 2, baseMs: base, maxMs: max }), 12 * MIN);
  assert.strictEqual(computeCheckDelay({ failures: 3, baseMs: base, maxMs: max }), 24 * MIN);
  assert.strictEqual(computeCheckDelay({ failures: 4, baseMs: base, maxMs: max }), 30 * MIN, 'capped at max');
  assert.strictEqual(computeCheckDelay({ failures: 50, baseMs: base, maxMs: max }), 30 * MIN, 'huge N still capped');
  // Defaults are the shipped constants.
  assert.strictEqual(computeCheckDelay({}), CHECK_INTERVAL_MS);
  assert.strictEqual(CHECK_INTERVAL_MS, 3 * MIN);
  assert.strictEqual(MAX_BACKOFF_MS, 30 * MIN);
  assert.strictEqual(computeCheckDelay({ failures: 99 }), MAX_BACKOFF_MS);
  // Garbage in → defaults, never throws / NaN.
  assert.doesNotThrow(() => computeCheckDelay({ failures: NaN, baseMs: -5, maxMs: undefined }));
  assert.strictEqual(computeCheckDelay({ failures: -3 }), CHECK_INTERVAL_MS);
  assert.strictEqual(computeCheckDelay(), CHECK_INTERVAL_MS);
  pass('computeCheckDelay: 0 failures = base, doubling per failure, capped at max, bad input safe');
}

async function assertLoopBackoff() {
  const h = makeHarness({ mode: 'fail', started: true });
  // start() arms exactly one recurring timer at the idle cadence.
  assert.strictEqual(h.active().length, 1, 'one timer after start');
  assert.strictEqual(h.active()[0].ms, 3 * MIN);

  const expected = [6 * MIN, 12 * MIN, 24 * MIN, 30 * MIN, 30 * MIN];
  for (const want of expected) {
    const t = h.active()[0];
    await t.fn(); // fire the timer: runs a failing check, then re-arms
    assert.strictEqual(h.active().length, 1, 'still exactly one timer (no competing retry path)');
    assert.strictEqual(h.active()[0].ms, want, `next delay ${want / MIN}m`);
  }
  assert.ok(h.updater._internal.getFailureCount() >= 5);

  // A success resets the backoff to the base cadence.
  h.mode = 'ok';
  await h.active()[0].fn();
  assert.strictEqual(h.updater._internal.getFailureCount(), 0);
  assert.strictEqual(h.active().length, 1);
  assert.strictEqual(h.active()[0].ms, 3 * MIN, 'reset to base after a good check');

  // stop() clears the timer — nothing leaks.
  h.updater.stop();
  assert.strictEqual(h.active().length, 0, 'stop() clears the loop timer');
  pass('loop: single timer, 3m→6m→12m→24m→30m cap on failures, reset on success, stop() clears it');
}

async function assertNoTimerWhenNotStarted() {
  const h = makeHarness({ mode: 'fail', started: false });
  await h.updater.check({ manual: true });
  assert.strictEqual(h.active().length, 0, 'check() alone never schedules a timer');
  pass('check() without start() leaves no timers behind');
}

async function assertNotifyActiveThrottle() {
  const h = makeHarness({ mode: 'ok' });
  h.updater.notifyActive();
  h.updater.notifyActive(); // immediate second call
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(h.fetches, 1, 'two rapid calls → one check');

  h.clock += ACTIVE_CHECK_MIN_GAP_MS - 1000; // still inside the window
  h.updater.notifyActive();
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(h.fetches, 1, 'inside the 45s window → no check');

  h.clock += 2000; // now past the window
  h.updater.notifyActive();
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(h.fetches, 2, 'after the window → a second check');
  assert.strictEqual(ACTIVE_CHECK_MIN_GAP_MS, 45 * 1000);
  pass('notifyActive: throttled to one check per 45s, allowed again after the window');
}

async function assertNotifyActiveGuards() {
  // Not packaged → strict no-op, no throw.
  const fetches = { n: 0 };
  const u = createUpdater({
    isPackaged: false,
    currentVersion: '1.0.19',
    exePath: '/x',
    userDataDir: os.tmpdir(),
    feedUrl: 'https://example.com/latest.json',
    fetchImpl: async () => { fetches.n += 1; throw new Error('should not be called'); },
  });
  assert.doesNotThrow(() => u.notifyActive());
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(fetches.n, 0, 'unpackaged never touches the network');

  // A ready update is not disturbed by a quiet check.
  const h = makeHarness({ mode: 'ok' });
  h.updater._internal.forceReady({ manifest: manifestFor('1.0.20') });
  h.updater.notifyActive();
  await new Promise((r) => setImmediate(r));
  assert.strictEqual(h.fetches, 0, 'phase ready → no re-check');
  assert.strictEqual(h.updater.getState().phase, 'ready');

  // A throwing fetch never escapes notifyActive.
  const h2 = makeHarness({ mode: 'fail' });
  assert.doesNotThrow(() => h2.updater.notifyActive());
  await new Promise((r) => setImmediate(r));
  pass('notifyActive: no-op when unpackaged / update ready; never throws');
}

async function main() {
  assertComputeDelay();
  await assertLoopBackoff();
  await assertNoTimerWhenNotStarted();
  await assertNotifyActiveThrottle();
  await assertNotifyActiveGuards();
  console.log(`\n${passed} passed`);
}

main().catch((err) => {
  console.error('FAIL ', err && err.message ? err.message : err);
  if (err && err.stack) console.error(err.stack);
  process.exit(1);
});
