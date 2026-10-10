'use strict';

/**
 * Integration test for the REAL apply/swap path: createUpdater().install()
 * writes the helper script and spawns it detached. Everything happens inside a
 * throwaway temp dir — no real app install is ever touched.
 *
 * This is the test that catches the class of bug where install() self-rejects
 * (it flips phase to 'installing' before the swap prep ran).
 *
 * Run: npm run test:updater-swap   (from desktop/)
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');

const { createUpdater } = require('../lib/updater');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function makeApp(dir, version) {
  fs.mkdirSync(path.join(dir, 'Contents', 'MacOS'), { recursive: true });
  fs.writeFileSync(path.join(dir, 'Contents', 'MacOS', 'aanya'), '#!/bin/sh\n');
  fs.writeFileSync(path.join(dir, 'Contents', 'Info.plist'), `version=${version}\n`);
  fs.writeFileSync(path.join(dir, 'VERSION'), version + '\n');
  return dir;
}

function waitFor(fn, { timeoutMs = 15000, everyMs = 200 } = {}) {
  const deadline = Date.now() + timeoutMs;
  return new Promise((resolve, reject) => {
    const tick = () => {
      let v = false;
      try { v = fn(); } catch { v = false; }
      if (v) return resolve(v);
      if (Date.now() > deadline) return reject(new Error('timeout waiting for condition'));
      setTimeout(tick, everyMs);
    };
    tick();
  });
}

function makeUpdater({ root, currentVersion }) {
  const appsDir = path.join(root, 'Applications');
  const bundle = path.join(appsDir, 'aanya.app');
  const userDataDir = path.join(root, 'userData');
  const updater = createUpdater({
    isPackaged: true,
    currentVersion,
    exePath: path.join(bundle, 'Contents', 'MacOS', 'aanya'),
    userDataDir,
    feedUrl: 'https://example.invalid/desktop/latest.json',
  });
  return { updater, appsDir, bundle, userDataDir };
}

async function assertSuccessfulSwap() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-swap-ok-'));
  try {
    const { updater, appsDir, bundle, userDataDir } = makeUpdater({ root, currentVersion: '1.0.8' });
    makeApp(bundle, '1.0.8');

    const stagingRoot = path.join(appsDir, '.aanya-update-999');
    const stagedApp = makeApp(path.join(stagingRoot, 'aanya.app'), '1.0.9');
    const backupDir = path.join(stagingRoot, 'backup');

    updater._internal.forceReady({
      manifest: { version: '1.0.9' },
      stagedAppPath: stagedApp,
      stagingRoot,
      backupDir,
      bundlePath: bundle,
      pid: 'none', // no live process to wait for
    });
    assert.strictEqual(updater.getState().phase, 'ready', 'precondition: phase ready');

    const res = updater.install({ relaunch: false });
    assert.strictEqual(res.ok, true, 'install() must accept a staged update (regression guard)');

    await waitFor(() => fs.readFileSync(path.join(bundle, 'VERSION'), 'utf8') === '1.0.9\n');
    pass('install(): staged 1.0.9 actually replaces the 1.0.8 bundle on disk');

    await waitFor(() => !fs.existsSync(backupDir) && !fs.existsSync(stagingRoot), { timeoutMs: 15000 });
    pass('swap cleanup: backup dir + staging root removed after a good swap');

    const log = fs.readFileSync(path.join(userDataDir, 'updates', 'apply.log'), 'utf8');
    assert.ok(/swap complete/.test(log), 'helper log records the swap');
    assert.ok(/cleared quarantine attributes/.test(log), 'helper log records quarantine strip');
    assert.ok(!/relaunched/.test(log), 'relaunch=0 must not relaunch');
    pass('swap cleanup + apply.log evidence (swap complete, quarantine cleared, no relaunch)');

    const helperScripts = fs.readdirSync(path.join(userDataDir, 'updates')).filter((f) => /^apply-.*\.sh$/.test(f));
    assert.ok(helperScripts.length >= 1, 'helper script written for audit');
    pass('helper script written outside the staging root (survives its own cleanup)');

    const again = updater.install({ relaunch: false });
    assert.strictEqual(again.ok, false, 'a second install with nothing staged must be refused, not throw');
    pass('install(): refuses cleanly when nothing is staged');
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
}

async function assertMissingStagedIsRefused() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-swap-missing-'));
  try {
    const { updater, appsDir, bundle } = makeUpdater({ root, currentVersion: '1.0.8' });
    makeApp(bundle, '1.0.8');
    updater._internal.forceReady({
      manifest: { version: '1.0.9' },
      stagedAppPath: path.join(appsDir, '.aanya-update-x', 'aanya.app'),
      stagingRoot: path.join(appsDir, '.aanya-update-x'),
      backupDir: path.join(appsDir, '.aanya-update-x', 'backup'),
      bundlePath: bundle,
      pid: 'none',
    });
    const res = updater.install({ relaunch: false });
    assert.strictEqual(res.ok, false, 'missing staged app must be refused');
    assert.strictEqual(res.reason, 'not_ready');
    assert.strictEqual(fs.readFileSync(path.join(bundle, 'VERSION'), 'utf8'), '1.0.8\n');
    pass('install(): refuses when the staged app is missing, install untouched');
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
}

async function assertFailedSwapKeepsOldInstall() {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-swap-fail-'));
  let mode = null;
  try {
    const { updater, appsDir, bundle } = makeUpdater({ root, currentVersion: '1.0.8' });
    makeApp(bundle, '1.0.8');
    const stagingRoot = path.join(appsDir, '.aanya-update-locked');
    const stagedApp = makeApp(path.join(stagingRoot, 'aanya.app'), '1.0.9');

    updater._internal.forceReady({
      manifest: { version: '1.0.9' },
      stagedAppPath: stagedApp,
      stagingRoot,
      backupDir: path.join(stagingRoot, 'backup'),
      bundlePath: bundle,
      pid: 'none',
    });

    // Make the swap impossible: the parent dir is read-only, so both the
    // backup move and mkdir of the backup dir must fail.
    mode = fs.statSync(appsDir).mode;
    fs.chmodSync(appsDir, 0o500);

    // relaunch:true — the helper must put the EXISTING app back up when the
    // swap fails. `open` is swapped for a recorder so no real app launches.
    const opened = path.join(root, 'opened.txt');
    const recorder = path.join(root, 'rec.sh');
    fs.writeFileSync(recorder, `#!/bin/sh\necho "$1" > "${opened}"\n`, { mode: 0o755 });
    process.env.AANYA_UPDATE_OPEN_CMD = recorder;

    const res = updater.install({ relaunch: true });
    assert.strictEqual(res.ok, true, 'prep is still ok — the helper is what fails');
    await waitFor(() => fs.existsSync(path.join(appsDir, '.aanya-update-locked', 'backup')) || true, { timeoutMs: 4000 });
    // give the helper time to bail out
    await new Promise((r) => setTimeout(r, 3000));

    const log = fs.readFileSync(path.join(root, 'userData', 'updates', 'apply.log'), 'utf8');
    assert.ok(/error:/.test(log), 'helper logged an error rather than pretending success');
    assert.ok(!/swap complete/.test(log), 'no swap was completed');

    fs.chmodSync(appsDir, mode);
    mode = null;
    assert.strictEqual(fs.readFileSync(path.join(bundle, 'VERSION'), 'utf8'), '1.0.8\n', 'old install survived');
    assert.ok(fs.existsSync(stagedApp), 'staged app left behind for a retry');
    assert.ok(/relaunched existing version after failed update/.test(log), 'helper relaunched the old app');
    assert.strictEqual(fs.readFileSync(opened, 'utf8').trim(), bundle, 'the existing install was opened');
    pass('failed swap: old install survives untouched, is relaunched, helper logs the failure');
  } finally {
    delete process.env.AANYA_UPDATE_OPEN_CMD;
    if (mode !== null) { try { fs.chmodSync(path.join(root, 'Applications'), mode); } catch { /* ignore */ } }
    fs.rmSync(root, { recursive: true, force: true });
  }
}

async function main() {
  await assertSuccessfulSwap();
  await assertMissingStagedIsRefused();
  await assertFailedSwapKeepsOldInstall();
  console.log(`\n${passed} passed`);
}

main().catch((err) => {
  console.error('FAIL ', err && err.message ? err.message : err);
  if (err && err.stack) console.error(err.stack);
  process.exit(1);
});
