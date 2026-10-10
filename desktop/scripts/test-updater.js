'use strict';

/**
 * Unit tests for desktop/lib/updater.js — plain node + assert, no deps.
 * Must load WITHOUT electron present as a runtime dependency.
 * Run: npm run test:updater  (from desktop/)
 */

const assert = require('assert');
const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');

const updater = require('../lib/updater');

const {
  parseVersion,
  compareVersions,
  isUpgrade,
  validateManifest,
  resolveBundlePath,
  verifyChecksum,
  formatBytes,
} = updater;

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function assertVersions() {
  assert.strictEqual(compareVersions('1.0.9', '1.0.10'), -1);
  assert.strictEqual(compareVersions('1.0.10', '1.0.9'), 1);
  assert.strictEqual(compareVersions('2.0.0', '1.99.99'), 1);
  assert.strictEqual(compareVersions('1.0.7', '1.0.7'), 0);
  assert.strictEqual(compareVersions('1.2', '1.2.0'), 0);
  assert.strictEqual(compareVersions('1.0.0-rc.1', '1.0.0'), -1);
  assert.strictEqual(compareVersions('v1.2.3', '1.2.3'), 0);
  // Invalid input must not throw — deterministic fallback.
  assert.doesNotThrow(() => compareVersions('not-a-version', '1.0.0'));
  assert.doesNotThrow(() => compareVersions(null, undefined));
  assert.doesNotThrow(() => parseVersion(''));
  assert.strictEqual(parseVersion('nope').valid, false);
  pass('version comparison: numeric segments, prerelease, v-prefix, invalid non-throw');
}

function assertIsUpgrade() {
  assert.strictEqual(isUpgrade('1.0.7', '1.0.8'), true);
  assert.strictEqual(isUpgrade('1.0.7', '1.0.7'), false);
  assert.strictEqual(isUpgrade('1.0.8', '1.0.7'), false);
  assert.strictEqual(isUpgrade('1.0.10', '1.0.9'), false);
  pass('isUpgrade: newer=true, equal/older=false');
}

function assertManifest() {
  const good = {
    version: '1.0.7',
    dmg_url: 'https://example.com/desktop/aanya-desktop-1.0.7-arm64.dmg',
    sha256: 'a'.repeat(64),
    size_bytes: 108014692,
    released_at: '2026-09-23T16:53:56Z',
    min_macos: '13.0',
  };
  const ok = validateManifest(good);
  assert.strictEqual(ok.ok, true);
  assert.strictEqual(ok.manifest.version, '1.0.7');
  assert.strictEqual(ok.manifest.sha256, 'a'.repeat(64));

  assert.strictEqual(validateManifest({ ...good, version: '' }).ok, false);
  assert.strictEqual(validateManifest({ ...good, version: undefined }).ok, false);
  assert.strictEqual(validateManifest({ ...good, dmg_url: 'http://insecure.example/x.dmg' }).ok, false);
  assert.strictEqual(validateManifest({ ...good, sha256: 'abc' }).ok, false);
  assert.strictEqual(validateManifest({ ...good, sha256: 'g'.repeat(64) }).ok, false);
  assert.strictEqual(validateManifest({ ...good, size_bytes: 0 }).ok, false);
  assert.strictEqual(validateManifest({ ...good, size_bytes: NaN }).ok, false);
  const noSize = { ...good };
  delete noSize.size_bytes;
  assert.strictEqual(validateManifest(noSize).ok, false);
  const noReleased = { ...good };
  delete noReleased.released_at;
  assert.strictEqual(validateManifest(noReleased).ok, false);
  pass('validateManifest: accepts real shape; rejects bad version/url/sha/size/released_at');
}

function assertBundlePath() {
  assert.strictEqual(
    resolveBundlePath('/Applications/aanya.app/Contents/MacOS/aanya'),
    '/Applications/aanya.app',
  );
  assert.strictEqual(
    resolveBundlePath('/Users/x/Desktop/Some Dir/aanya.app/Contents/MacOS/aanya'),
    '/Users/x/Desktop/Some Dir/aanya.app',
  );
  assert.strictEqual(resolveBundlePath('/usr/local/bin/aanya'), null);
  assert.strictEqual(resolveBundlePath(''), null);
  pass('resolveBundlePath: finds enclosing .app; non-app → null');
}

async function assertChecksum() {
  const tmp = path.join(os.tmpdir(), `aanya-upd-check-${process.pid}-${Date.now()}.bin`);
  const payload = Buffer.from('hello aanya updater checksum\n');
  try {
    fs.writeFileSync(tmp, payload);
    const real = crypto.createHash('sha256').update(payload).digest('hex');
    const pending = verifyChecksum(tmp, real);
    assert.strictEqual(typeof pending.then, 'function', 'verifyChecksum must return a Promise');
    const good = await pending;
    assert.strictEqual(good.ok, true);
    assert.strictEqual(good.actual, real);
    const bad = await verifyChecksum(tmp, '0'.repeat(64));
    assert.strictEqual(bad.ok, false);
    const missing = await verifyChecksum(tmp + '.missing', real);
    assert.strictEqual(missing.ok, false);
    assert.doesNotThrow(() => verifyChecksum(tmp + '.missing', real));
    pass('verifyChecksum: returns Promise; match / mismatch / missing (no throw)');
  } finally {
    try { fs.unlinkSync(tmp); } catch { /* ignore */ }
  }
}

function assertHelperScriptSafety() {
  const body = updater._helperScriptBody();
  assert.ok(typeof body === 'string' && body.length > 0);

  // (e) abort before any mv when TARGET or STAGED is missing (non-zero exit).
  const missingGuard = body.indexOf('[ ! -d "$TARGET" ] || [ ! -d "$STAGED" ]');
  assert.ok(missingGuard >= 0, 'must refuse when TARGET or STAGED is missing');
  assert.ok(body.includes('exit 2'), 'missing TARGET/STAGED must exit non-zero');

  // (a)+(b) backup mv of TARGET before staged mv into TARGET.
  const backupMv = body.indexOf('mv "$TARGET" "$BACKUP/aanya.app"');
  const stagedMv = body.indexOf('mv "$STAGED" "$TARGET"');
  assert.ok(backupMv >= 0, 'must back up TARGET before swap');
  assert.ok(stagedMv >= 0, 'must move STAGED into TARGET');
  assert.ok(backupMv < stagedMv, 'backup mv must come before staged mv');
  assert.ok(missingGuard < backupMv, 'missing-path abort must run before any mv');

  // (c) restore path when staged move fails.
  assert.ok(
    body.includes('mv "$BACKUP/aanya.app" "$TARGET"'),
    'must restore backup if staged move fails',
  );

  // (d) quarantine strip after successful swap.
  assert.ok(
    body.includes('xattr -dr com.apple.quarantine'),
    'must strip quarantine on installed bundle after swap',
  );

  // (f) open gated on relaunch flag.
  assert.ok(
    /if \[ "\$RELAUNCH" = "1" \]/.test(body),
    'open must be gated on RELAUNCH=1',
  );
  assert.ok(body.includes('$OPEN_CMD "$TARGET"'), 'must open TARGET when relaunching');
  assert.ok(body.includes('OPEN_CMD="${AANYA_UPDATE_OPEN_CMD:-open}"'), 'opens with `open` unless a test overrides it');
  // Every failure after the app quit relaunches the existing version (the
  // user clicked Restart & install — they must not be left with no app).
  for (const code of ['exit 2', 'exit 4', 'exit 5', 'exit 6']) {
    const at = body.indexOf(code);
    assert.ok(at > 0, `helper has ${code}`);
    const before = body.slice(Math.max(0, at - 160), at);
    assert.ok(before.includes('relaunch_existing'), `${code} relaunches the existing app first`);
  }

  // Logging every step (g) — at least the key milestones.
  assert.ok(body.includes('log "waiting for pid'));
  assert.ok(body.includes('log "backed up existing app"'));
  assert.ok(body.includes('log "swap complete"'));

  pass('helper script: backup-before-swap, restore, xattr, relaunch gate, missing abort');
}

function assertFormatBytes() {
  assert.strictEqual(formatBytes(1024), '1.0 KB');
  // 108014692 with SI (1000-based) → 108.0 MB
  assert.strictEqual(formatBytes(108014692), '108.0 MB');
  assert.strictEqual(formatBytes(980), '980 B');
  pass('formatBytes: 1024→1.0 KB, 108014692→108.0 MB');
}

function assertNoElectronRequire() {
  const src = fs.readFileSync(path.join(__dirname, '..', 'lib', 'updater.js'), 'utf8');
  const codeLines = src.split('\n').filter((line) => {
    const t = line.trim();
    return t && !t.startsWith('//') && !t.startsWith('*') && !t.startsWith('/*');
  });
  for (const line of codeLines) {
    assert.ok(
      !/require\s*\(\s*['"]electron['"]\s*\)/.test(line),
      'updater.js must not require electron: ' + line.trim(),
    );
  }
  pass('updater.js has zero require("electron") occurrences');
}

function assertInstallLocation() {
  const { installLocationProblem, MOVE_TO_APPLICATIONS_MESSAGE } = require('../lib/updater');
  assert.strictEqual(installLocationProblem('/Applications/aanya.app'), null);
  assert.strictEqual(installLocationProblem('/Users/a/Applications/aanya.app'), null);
  assert.strictEqual(installLocationProblem('/Volumes/aanya 1.0.25/aanya.app'), 'dmg');
  assert.strictEqual(
    installLocationProblem('/private/var/folders/x/T/AppTranslocation/ABC-123/d/aanya.app'),
    'translocated',
  );
  assert.strictEqual(installLocationProblem(''), null);
  assert.ok(/Applications folder/.test(MOVE_TO_APPLICATIONS_MESSAGE));
  pass('installLocationProblem: disk image and translocated copies are refused with a plain fix');
}

async function main() {
  assertVersions();
  assertInstallLocation();
  assertIsUpgrade();
  assertManifest();
  assertBundlePath();
  await assertChecksum();
  assertFormatBytes();
  assertNoElectronRequire();
  assertHelperScriptSafety();
  console.log(`\n${passed} passed`);
}

main().catch((err) => {
  console.error('FAIL ', err && err.message ? err.message : err);
  if (err && err.stack) console.error(err.stack);
  process.exit(1);
});
