#!/usr/bin/env node
'use strict';

/**
 * lib/onboarding-state.js — who gets first-run setup, and when.
 *   node scripts/test-onboarding-state.js
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');

const S = require('../lib/onboarding-state');

let passed = 0;
function pass(msg) { passed += 1; console.log(`  ✓ ${msg}`); }

function testUserKey() {
  assert.strictEqual(S.userKeyFor(null), null);
  assert.strictEqual(S.userKeyFor({ mode: 'none' }), null);
  assert.strictEqual(S.userKeyFor({ mode: 'legacy' }), 'legacy');
  assert.strictEqual(S.userKeyFor({ mode: 'session', user: { id: 42, email: 'A@X.com' } }), 'user:42');
  assert.strictEqual(S.userKeyFor({ mode: 'session', user: { email: ' A@X.com ' } }), 'email:a@x.com');
  assert.strictEqual(S.userKeyFor({ mode: 'session', user: {} }), null);
  pass('userKeyFor: session by id, then email; legacy shared; signed out null');
}

function testDecide() {
  // Nobody signed in: never.
  let d = S.decide({ userKey: null, state: S.emptyState() });
  assert.strictEqual(d.show, false);
  assert.strictEqual(d.reason, S.REASONS.NO_USER);

  // A person never seen: shown, counted as 1 show.
  d = S.decide({ userKey: 'user:1', state: S.emptyState(), now: '2026-10-21T10:00:00Z' });
  assert.strictEqual(d.show, true);
  assert.strictEqual(d.reason, S.REASONS.NEW_USER);
  assert.strictEqual(d.resume, false);
  assert.deepStrictEqual(d.nextState.users['user:1'].status, 'shown');
  assert.strictEqual(d.nextState.users['user:1'].shows, 1);
  assert.strictEqual(d.nextState.users['user:1'].at, '2026-10-21T10:00:00.000Z');

  // Quit half-way (still 'shown'): shown again, as a resume.
  let st = d.nextState;
  d = S.decide({ userKey: 'user:1', state: st });
  assert.strictEqual(d.show, true);
  assert.strictEqual(d.reason, S.REASONS.RESUME);
  assert.strictEqual(d.resume, true);
  assert.strictEqual(d.nextState.users['user:1'].shows, 2);

  // Third show is the last; a fourth is refused.
  st = S.decide({ userKey: 'user:1', state: d.nextState }).nextState;
  assert.strictEqual(st.users['user:1'].shows, 3);
  d = S.decide({ userKey: 'user:1', state: st });
  assert.strictEqual(d.show, false);
  assert.strictEqual(d.reason, S.REASONS.GAVE_UP);
  assert.strictEqual(d.nextState.users['user:1'].shows, 3, 'a refused show is not counted');

  // A second account on the same profile is its own person.
  d = S.decide({ userKey: 'user:2', state: st });
  assert.strictEqual(d.show, true);
  assert.strictEqual(d.reason, S.REASONS.NEW_USER);
  assert.ok(d.nextState.users['user:1'], 'the first person is still recorded');
  pass('decide: new -> shown; unfinished -> resume (max 3); per person');
}

function testOutcomes() {
  const shown = S.decide({ userKey: 'user:1', state: S.emptyState() }).nextState;
  let st = S.markOutcome(shown, 'user:1', 'skipped');
  assert.strictEqual(st.users['user:1'].status, 'skipped');
  let d = S.decide({ userKey: 'user:1', state: st });
  assert.strictEqual(d.show, false);
  assert.strictEqual(d.reason, S.REASONS.DONE);

  st = S.markOutcome(shown, 'user:1', 'completed', { interests: ['email', 'code', 7, 'web'] });
  assert.strictEqual(st.users['user:1'].status, 'completed');
  assert.deepStrictEqual(st.users['user:1'].interests, ['email', 'code', 'web']);
  d = S.decide({ userKey: 'user:1', state: st });
  assert.strictEqual(d.show, false);
  assert.deepStrictEqual(d.interests, ['email', 'code', 'web'], 'interests are handed back for a later replay');

  // An unknown outcome keeps the previous status; interests persist.
  const kept = S.markOutcome(st, 'user:1', 'weird');
  assert.strictEqual(kept.users['user:1'].status, 'completed');
  assert.deepStrictEqual(kept.users['user:1'].interests, ['email', 'code', 'web']);

  // Marking someone never decided on (a replay from the menu) still records it.
  const fresh = S.markOutcome(S.emptyState(), 'user:9', 'completed');
  assert.strictEqual(fresh.users['user:9'].status, 'completed');
  assert.strictEqual(S.markOutcome(st, '', 'completed').users['user:1'].status, 'completed', 'empty key is a no-op');

  // reset forgets one person only.
  const two = S.markOutcome(st, 'user:2', 'skipped');
  const r = S.reset(two, 'user:1');
  assert.strictEqual(r.users['user:1'], undefined);
  assert.strictEqual(r.users['user:2'].status, 'skipped');
  pass('markOutcome: completed/skipped are final, interests kept; reset is per person');
}

function testFileRoundTrip() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-ob-'));
  try {
    assert.deepStrictEqual(S.loadState(dir), S.emptyState(), 'missing file reads empty');
    fs.writeFileSync(S.statePath(dir), '{not json');
    assert.deepStrictEqual(S.loadState(dir), S.emptyState(), 'corrupt file reads empty');
    fs.writeFileSync(S.statePath(dir), JSON.stringify({ schema: 1, users: { 'user:1': { status: 'bogus', shows: -4, interests: 'x' }, '': {} } }));
    const loaded = S.loadState(dir);
    assert.deepStrictEqual(loaded.users['user:1'], { status: 'shown', shows: 1, at: null, interests: [] }, 'bad fields are normalised');
    assert.strictEqual(loaded.users[''], undefined);

    const st = S.markOutcome(S.emptyState(), 'user:1', 'completed', { interests: ['email'] });
    S.saveState(dir, st);
    const back = S.loadState(dir);
    assert.strictEqual(back.users['user:1'].status, 'completed');
    assert.deepStrictEqual(back.users['user:1'].interests, ['email']);
    assert.ok(!fs.existsSync(`${S.statePath(dir)}.tmp`), 'the temp file is renamed away');
    const mode = fs.statSync(S.statePath(dir)).mode & 0o777;
    assert.strictEqual(mode, 0o600);
    pass('load/save: atomic, 0600, tolerant of missing/corrupt/odd files');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

try {
  testUserKey();
  testDecide();
  testOutcomes();
  testFileRoundTrip();
  console.log(`\n${passed} onboarding-state checks passed`);
} catch (err) {
  console.error('\nFAILED:', err && err.stack ? err.stack : err);
  process.exit(1);
}
