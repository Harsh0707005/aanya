'use strict';

/**
 * Unit tests for desktop/lib/walkthrough-state.js — plain node + assert, no deps.
 * Run: npm run test:walkthroughs   (from desktop/)
 *
 * The point of these is the update-only rule: nothing on a fresh profile,
 * exactly one showing after an update, and never again for that version.
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');

const ws = require('../lib/walkthrough-state');

const V = '1.0.23';
const OLD = '1.0.22';

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function assertFreshInstallShowsNothing() {
  const r = ws.decide({ currentVersion: V, state: ws.emptyState(), hasWalkthrough: true, profileExisted: false });
  assert.strictEqual(r.show, false, 'fresh install must not show a walkthrough');
  assert.strictEqual(r.reason, ws.REASONS.FRESH_INSTALL);
  assert.strictEqual(r.nextState.previousVersion, V, 'fresh launch must still record the version');
  assert.deepStrictEqual(r.nextState.seen, {}, 'fresh install must not mark the version as seen');
  pass('fresh install (no profile, no previous version) → nothing shown, version recorded');
}

function assertUpdateShows() {
  const state = { schema: 1, previousVersion: OLD, seen: {} };
  const r = ws.decide({ currentVersion: V, state, hasWalkthrough: true, profileExisted: true });
  assert.strictEqual(r.show, true, 'an update onto a version with a walkthrough must show it');
  assert.strictEqual(r.reason, ws.REASONS.UPDATED);
  assert.strictEqual(r.previousVersion, OLD);
  assert.strictEqual(r.nextState.seen[V], 'shown', 'seen is recorded at show time, not at completion');
  assert.strictEqual(r.nextState.previousVersion, V);
  pass('updated from 1.0.22 → 1.0.23 with a walkthrough → shown once, marked seen immediately');
}

function assertPreExistingProfileWithoutVersionShows() {
  const r = ws.decide({ currentVersion: V, state: ws.emptyState(), hasWalkthrough: true, profileExisted: true });
  assert.strictEqual(r.show, true, 'a profile that predates version tracking is an update, not a fresh install');
  assert.strictEqual(r.reason, ws.REASONS.PRE_EXISTING_PROFILE);
  pass('existing profile with no recorded version (first release to ship walkthroughs) → shown');
}

function assertSameVersionNeverRepeats() {
  const state = { schema: 1, previousVersion: V, seen: { [V]: 'completed' } };
  const r = ws.decide({ currentVersion: V, state, hasWalkthrough: true, profileExisted: true });
  assert.strictEqual(r.show, false);
  assert.strictEqual(r.reason, ws.REASONS.SAME_VERSION);
  pass('relaunching the same version → nothing');
}

function assertSkipDoesNotRetrigger() {
  // The user skipped half-way through on the update launch: seen[V] === 'skipped'.
  const skipped = ws.markOutcome(
    { schema: 1, previousVersion: V, seen: { [V]: 'shown' } },
    V,
    'skipped'
  );
  assert.strictEqual(skipped.seen[V], 'skipped');

  // A later launch of the same version must stay quiet…
  const same = ws.decide({ currentVersion: V, state: skipped, hasWalkthrough: true, profileExisted: true });
  assert.strictEqual(same.show, false, 'a skipped walkthrough must not come back for the same version');
  assert.strictEqual(same.reason, ws.REASONS.SAME_VERSION);

  // …and so must a relaunch where the recorded version somehow lagged behind.
  const lagged = { schema: 1, previousVersion: OLD, seen: skipped.seen };
  const after = ws.decide({ currentVersion: V, state: lagged, hasWalkthrough: true, profileExisted: true });
  assert.strictEqual(after.show, false);
  assert.strictEqual(after.reason, ws.REASONS.ALREADY_SEEN, 'skipping counts as having seen it');
  pass('skipping mid-way → never re-triggered for that version (same version or a lagging state file)');
}

function assertNoWalkthroughIsQuiet() {
  const state = { schema: 1, previousVersion: OLD, seen: {} };
  const r = ws.decide({ currentVersion: '1.0.24', state, hasWalkthrough: false, profileExisted: true });
  assert.strictEqual(r.show, false, 'a version with no walkthrough shows nothing (graceful degradation)');
  assert.strictEqual(r.reason, ws.REASONS.NO_WALKTHROUGH);
  assert.strictEqual(r.nextState.previousVersion, '1.0.24', 'the version still advances');
  pass('update onto a version with no walkthrough → nothing, no error');
}

function assertMissingVersionIsSafe() {
  const r = ws.decide({ currentVersion: '', state: ws.emptyState(), hasWalkthrough: true, profileExisted: true });
  assert.strictEqual(r.show, false);
  assert.strictEqual(r.reason, ws.REASONS.NO_VERSION);
  pass('no readable version → nothing, never throws');
}

function assertStateRoundTrip() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-wt-'));
  try {
    assert.deepStrictEqual(ws.loadState(dir), ws.emptyState(), 'missing file reads as empty state');
    assert.strictEqual(ws.statePath(dir), path.join(dir, 'walkthrough-state.json'));

    const d = ws.decide({ currentVersion: V, state: ws.loadState(dir), hasWalkthrough: true, profileExisted: true });
    ws.saveState(dir, d.nextState);
    const back = ws.loadState(dir);
    assert.deepStrictEqual(back, d.nextState, 'state survives a save/load round trip');

    // The launch after the showing must be silent even though the file on disk
    // is what a real restart would read.
    const again = ws.decide({
      currentVersion: V,
      state: ws.loadState(dir),
      hasWalkthrough: true,
      profileExisted: true,
    });
    assert.strictEqual(again.show, false, 'second launch of the same version reads the state file and stays quiet');

    // A corrupt file must never crash a launch.
    fs.writeFileSync(ws.statePath(dir), '{ not json');
    assert.deepStrictEqual(ws.loadState(dir), ws.emptyState(), 'corrupt state file reads as empty');

    const mode = fs.statSync(ws.statePath(dir)).mode & 0o777;
    assert.strictEqual(mode, 0o600, 'state file is written 0600');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
  pass('state file: round trip, second launch stays quiet, corrupt file tolerated, mode 0600');
}

function assertMarkOutcomeGuards() {
  const state = { schema: 1, previousVersion: V, seen: { [V]: 'shown' } };
  assert.strictEqual(ws.markOutcome(state, V, 'completed').seen[V], 'completed');
  assert.strictEqual(ws.markOutcome(state, '9.9.9', 'completed').seen[V], 'shown', 'unknown version is ignored');
  assert.strictEqual(ws.markOutcome(state, V, 'nonsense').seen[V], 'shown', 'unknown outcome falls back to shown');
  // The "user asked" path never goes through decide(), so marking must not
  // resurrect a version the user never actually saw.
  assert.strictEqual(ws.hasSeen({ seen: {} }, V), false);
  pass('markOutcome: completed/skipped recorded, unknown versions and outcomes ignored');
}

try {
  assertFreshInstallShowsNothing();
  assertUpdateShows();
  assertPreExistingProfileWithoutVersionShows();
  assertSameVersionNeverRepeats();
  assertSkipDoesNotRetrigger();
  assertNoWalkthroughIsQuiet();
  assertMissingVersionIsSafe();
  assertStateRoundTrip();
  assertMarkOutcomeGuards();
  console.log(`\n${passed} passed`);
  process.exit(0);
} catch (err) {
  console.error('FAIL', err && err.message ? err.message : err);
  process.exit(1);
}
