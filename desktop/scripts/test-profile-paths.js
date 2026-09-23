'use strict';

/**
 * Unit tests for desktop/lib/profile.js — plain node + assert, no deps.
 * Run: npm run test:profile  (from desktop/)
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');

const profile = require('../lib/profile');

const {
  PACKAGED_DIR_NAME,
  DEV_DIR_NAME,
  LEGACY_DEV_DIR_NAME,
  userDataDirName,
  resolveUserDataPath,
  migrateLegacyDevProfile,
} = profile;

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function assertResolvePaths() {
  const base = '/tmp/X';
  const dev = resolveUserDataPath(base, false);
  const pkg = resolveUserDataPath(base, true);

  assert.notStrictEqual(dev, pkg, 'dev and packaged paths must differ');
  assert.strictEqual(pkg, path.join(base, 'aanya'));
  assert.strictEqual(dev, path.join(base, 'aanya-dev'));
  assert.notStrictEqual(dev, path.join(base, LEGACY_DEV_DIR_NAME));
  assert.strictEqual(userDataDirName(true), PACKAGED_DIR_NAME);
  assert.strictEqual(userDataDirName(false), DEV_DIR_NAME);
  pass('resolveUserDataPath: packaged=aanya, dev=aanya-dev (not legacy aanya-desktop)');
}

function assertPackagedIdentity() {
  // Top-level productName in package.json is "aanya" — Electron would infer
  // userData as <appData>/aanya from that name. Our explicit packed path must
  // equal that identity so packaged installs stay consistent.
  assert.strictEqual(PACKAGED_DIR_NAME, 'aanya');
  assert.strictEqual(
    resolveUserDataPath('/Users/x/Library/Application Support', true),
    path.join('/Users/x/Library/Application Support', 'aanya'),
  );
  const pkgJson = JSON.parse(
    fs.readFileSync(path.join(__dirname, '..', 'package.json'), 'utf8'),
  );
  assert.strictEqual(
    pkgJson.productName,
    PACKAGED_DIR_NAME,
    'top-level productName must match PACKAGED_DIR_NAME',
  );
  pass('packaged path equals Electron identity from top-level productName "aanya"');
}

function assertMigration() {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-profile-'));
  try {
    const legacyDir = path.join(tmp, LEGACY_DEV_DIR_NAME);
    const newDir = path.join(tmp, DEV_DIR_NAME);
    const fake = { serverUrl: 'http://127.0.0.1:8010', token: 'T' };
    const fakeJson = JSON.stringify(fake);

    fs.mkdirSync(legacyDir, { recursive: true });
    fs.writeFileSync(path.join(legacyDir, 'settings.json'), fakeJson, 'utf8');
    assert.ok(!fs.existsSync(newDir), 'precondition: aanya-dev must not exist yet');

    const r1 = migrateLegacyDevProfile({ appDataDir: tmp, isPackaged: false });
    assert.strictEqual(r1.migrated, true);
    assert.strictEqual(r1.reason, 'copied_settings');
    const copied = fs.readFileSync(path.join(newDir, 'settings.json'), 'utf8');
    assert.strictEqual(copied, fakeJson, 'settings.json content must match');
    assert.strictEqual(
      fs.readFileSync(path.join(legacyDir, 'settings.json'), 'utf8'),
      fakeJson,
      'legacy dir must be untouched',
    );
    pass('migration: copies settings.json legacy → aanya-dev, leaves legacy intact');

    // Second run: new dir exists with a CHANGED file — must not overwrite.
    const changed = JSON.stringify({ serverUrl: 'http://changed', token: 'CHANGED' });
    fs.writeFileSync(path.join(newDir, 'settings.json'), changed, 'utf8');
    const r2 = migrateLegacyDevProfile({ appDataDir: tmp, isPackaged: false });
    assert.strictEqual(r2.migrated, false);
    assert.strictEqual(r2.reason, 'already_exists');
    assert.strictEqual(
      fs.readFileSync(path.join(newDir, 'settings.json'), 'utf8'),
      changed,
      'second run must not overwrite existing aanya-dev/settings.json',
    );
    pass('migration: second run does not overwrite existing aanya-dev');

    // Packaged is always a no-op (even with legacy present).
    const r3 = migrateLegacyDevProfile({ appDataDir: tmp, isPackaged: true });
    assert.strictEqual(r3.migrated, false);
    assert.strictEqual(r3.reason, 'packaged');
    pass('migration: no-op when isPackaged=true');
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

function main() {
  assertResolvePaths();
  assertPackagedIdentity();
  assertMigration();
  console.log(`\n${passed} passed`);
}

try {
  main();
} catch (err) {
  console.error('FAIL ', err && err.message ? err.message : err);
  if (err && err.stack) console.error(err.stack);
  process.exit(1);
}
