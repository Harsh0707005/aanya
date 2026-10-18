#!/usr/bin/env node
'use strict';

/**
 * Learn mode controller + device-link wiring. Every seam is faked: no recorder
 * process, no network. Run: node desktop/scripts/test-learn-mode.js
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { EventEmitter } = require('events');
const { createLearnMode, fmtDuration, missingPermissions, settingsUrl } = require('../lib/learn-mode');
const { installLearnMode } = require('../lib/learn-window');
const { executeCall, createDeviceLink } = require('../lib/device-link');

let passed = 0;
function pass(label) { console.log(`PASS  ${label}`); passed += 1; }
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/** A fake recorder process speaking the stdout protocol. */
function fakeRecorder({ permissions = { event_tap: true, microphone: 'granted' }, failStart = null } = {}) {
  const procs = [];
  const spawn = (cmd, args) => {
    const p = new EventEmitter();
    p.cmd = cmd; p.args = args;
    p.stdout = new EventEmitter();
    p.stderr = new EventEmitter();
    p.writes = [];
    p.kill = () => { setImmediate(() => p.emit('close', 0)); };
    const out = (obj) => p.stdout.emit('data', Buffer.from(JSON.stringify(obj) + '\n'));
    p.stdin = {
      write: (s) => {
        p.writes.push(s);
        if (String(s).trim() === 'stop') {
          const dir = args[args.indexOf('--out') + 1];
          fs.writeFileSync(path.join(dir, 'events.jsonl'), '{"type":"start","t_ms":0}\n{"type":"click","t_ms":5}\n');
          fs.writeFileSync(path.join(dir, 'screen.mp4'), Buffer.alloc(16));
          setImmediate(() => { out({ event: 'stopped', duration_ms: 4200, events: 2 }); p.emit('close', 0); });
        }
      },
    };
    setImmediate(() => {
      if (failStart) out({ event: 'error', error: failStart, permissions });
      else { out({ event: 'capture_started' }); out({ event: 'ready', permissions }); }
    });
    procs.push(p);
    return p;
  };
  return { spawn, procs };
}

function fakeFetch({ status = 200, rowStatus = 'learned' } = {}) {
  const calls = [];
  const impl = async (url, init = {}) => {
    calls.push({ url, init });
    if (url.endsWith('/learn/sessions') && init.method === 'POST') {
      return { ok: status === 200, status, json: async () => (status === 200 ? { id: 42, status: 'processing' } : { detail: 'nope' }) };
    }
    if (/\/learn\/sessions\/\d+\/extend$/.test(url) && init.method === 'POST') {
      return { ok: true, status: 200, json: async () => ({ id: 7, child_id: 99, status: 'processing' }) };
    }
    if (/\/learn\/sessions\/\d+$/.test(url)) {
      return { ok: true, status: 200, json: async () => ({ id: 42, status: rowStatus, title: 'Portal attendance', summary: 'Learned it.', error: 'boom' }) };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  };
  return { impl, calls };
}

function tmpDir() { return fs.mkdtempSync(path.join(os.tmpdir(), 'learn-test-')); }

function controller(extra = {}) {
  const bin = path.join(tmpDir(), 'aanya_learn_rec');
  fs.writeFileSync(bin, '');
  const states = [];
  const rec = extra.rec || fakeRecorder();
  const ft = extra.fetch || fakeFetch();
  const lm = createLearnMode({
    repoRoot: null, binPath: bin, dataDir: tmpDir(), spawn: rec.spawn, fetchImpl: ft.impl,
    getAuth: () => ({ baseUrl: 'http://brain.test/', token: 'tok' }), onChange: (s) => states.push(s.phase),
    pollMs: 5, keepLocal: false, log: () => {}, ...extra.opts,
  });
  return { lm, rec, ft, states };
}

async function testStartStopUploadLearned() {
  const { lm, rec, ft, states } = controller();
  const started = await lm.start({ topic: '  college   portal ' });
  assert.ok(started.ok && /Recording started "college portal"/.test(started.text), started.text);
  assert.strictEqual(lm.status().phase, 'recording');
  const args = rec.procs[0].args;
  assert.deepStrictEqual(args.slice(2, 6), ['--fps', '2', '--max-edge', '1440']);
  const again = await lm.start({ topic: 'x' });
  assert.ok(/Already recording/.test(again.text) && rec.procs.length === 1, 'one recording at a time');

  const stopped = await lm.stop();
  assert.ok(stopped.ok && /Stopped after 0:04/.test(stopped.text), stopped.text);
  assert.deepStrictEqual(rec.procs[0].writes, ['stop\n']);
  for (let i = 0; i < 50 && lm.status().phase !== 'learned'; i += 1) await sleep(10);
  assert.strictEqual(lm.status().phase, 'learned');
  assert.strictEqual(lm.status().title, 'Portal attendance');
  const up = ft.calls.find((c) => c.init.method === 'POST');
  assert.strictEqual(up.url, 'http://brain.test/learn/sessions');
  assert.strictEqual(up.init.headers.Authorization, 'Bearer tok');
  const form = up.init.body;
  assert.ok(form.get('events') && form.get('video'), 'events + video uploaded');
  const meta = JSON.parse(form.get('meta'));
  assert.strictEqual(meta.topic, 'college portal');
  assert.strictEqual(meta.duration_ms, 4200);
  assert.strictEqual(meta.event_count, 2);
  assert.ok(!fs.existsSync(lm.status().dir), 'local bundle removed after a successful upload');
  assert.deepStrictEqual(states.filter((s, i) => s !== states[i - 1]).slice(0, 6),
    ['starting', 'recording', 'stopping', 'uploading', 'processing', 'learned']);
  pass('start → recording → stop → upload with meta → poll → learned; one recording at a time');
}

async function testPermissionWarnings() {
  const { lm } = controller({ rec: fakeRecorder({ permissions: { event_tap: false, microphone: 'denied' } }) });
  const r = await lm.start({});
  assert.strictEqual(lm.status().warnings.length, 2);
  assert.ok(/Accessibility/.test(r.text) && /microphone/.test(r.text), r.text);
  pass('missing Accessibility / microphone permission is reported, not silent');
}

async function testStartFailure() {
  const { lm } = controller({ rec: fakeRecorder({ failStart: 'Screen Recording permission is not granted' }) });
  const r = await lm.start({});
  assert.strictEqual(r.ok, false);
  assert.strictEqual(lm.status().phase, 'failed');
  assert.ok(/Screen Recording/.test(lm.status().error));
  assert.deepStrictEqual(lm.status().missing, ['screen_recording'], 'the missing permission is named');
  assert.ok(/not granted/.test(lm.status().errorDetail), 'the raw reason is kept for Developer mode');
  assert.ok(!/recorder/.test(lm.status().error), 'the shown error has no jargon');
  const none = createLearnMode({ repoRoot: null, binPath: path.join(tmpDir(), 'missing'), getAuth: () => ({}), log: () => {} });
  const r2 = await none.start({});
  assert.ok(!r2.ok && /not installed/.test(r2.error));
  pass('a recorder that cannot start, or is missing, fails with a clear reason');
}

async function testUploadFailureKeepsBundle() {
  const { lm } = controller({ fetch: fakeFetch({ status: 500 }) });
  await lm.start({});
  await lm.stop();
  for (let i = 0; i < 50 && lm.status().phase !== 'failed'; i += 1) await sleep(10);
  assert.strictEqual(lm.status().phase, 'failed');
  assert.ok(fs.existsSync(path.join(lm.status().dir, 'events.jsonl')), 'bundle kept when the upload fails');
  pass('a failed upload keeps the recording on the Mac');
}

async function testWireCallAndStatus() {
  const { lm } = controller();
  const a = await lm.handleWireCall({ action: 'status' });
  assert.deepStrictEqual(a, { ok: true, payload: { text: 'Not recording.' } });
  const b = await lm.handleWireCall({ action: 'start', topic: 'grades' });
  assert.ok(b.ok && /grades/.test(b.payload.text));
  const c = await lm.handleWireCall({ action: 'nope' });
  assert.ok(!c.ok);
  await lm.stop();
  pass('device-link wire tool: start / status / unknown action');
}

async function testDeviceLinkRouting() {
  const learnImpl = { handleWireCall: async (args) => ({ ok: true, payload: { text: `did ${args.action}` } }) };
  const frame = { type: 'call', id: 'c1', tool: 'learn_mode', args: { action: 'start' }, timeout_s: 60 };
  const ok = await executeCall(frame, { capabilities: ['learn_mode'], learnImpl });
  assert.deepStrictEqual(ok, { type: 'result', id: 'c1', ok: true, payload: { text: 'did start' } });
  const notAdvertised = await executeCall(frame, { capabilities: ['run_shell'], learnImpl });
  assert.strictEqual(notAdvertised.ok, false);
  const noImpl = await executeCall(frame, { capabilities: ['learn_mode'] });
  assert.ok(!noImpl.ok && /not available/.test(noImpl.error));

  const withLearn = createDeviceLink({ learnImpl, getServerUrl: () => '', getToken: () => '', isSignedIn: () => false });
  const without = createDeviceLink({ getServerUrl: () => '', getToken: () => '', isSignedIn: () => false });
  const viaLink = await withLearn._internals.executeCall(frame);
  assert.strictEqual(viaLink.ok, true, 'a link built with learnImpl advertises and serves learn_mode');
  const viaPlain = await without._internals.executeCall(frame);
  assert.strictEqual(viaPlain.ok, false, 'a link without learnImpl does not');
  pass('device link: learn_mode is advertised only with a controller and dispatched to it');
}

function testMissingPermissions() {
  assert.deepStrictEqual(missingPermissions({ event_tap: true, microphone: 'granted' }), []);
  assert.deepStrictEqual(missingPermissions({ event_tap: false, accessibility: false, input_monitoring: true }),
    ['accessibility']);
  assert.deepStrictEqual(missingPermissions({ event_tap: false, accessibility: true, input_monitoring: false }),
    ['input_monitoring']);
  assert.deepStrictEqual(missingPermissions({ event_tap: false, microphone: 'denied' }),
    ['accessibility', 'input_monitoring', 'microphone'], 'unknown which one → both');
  assert.deepStrictEqual(missingPermissions({ screen_recording: false }, { failed: true }), ['screen_recording']);
  assert.deepStrictEqual(missingPermissions({}, { failed: true, errorText: 'exited (1)' }), []);
  assert.strictEqual(settingsUrl('screen_recording'),
    'x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture');
  assert.strictEqual(settingsUrl('microphone'),
    'x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone');
  assert.strictEqual(settingsUrl('nope'), null);
  pass('missing permissions are named, each with its System Settings pane');
}

async function testShortcutScopedAndSettingsPane() {
  const registered = new Set();
  const globalShortcut = {
    register: (k) => { registered.add(k); return true; },
    unregister: (k) => { registered.delete(k); },
  };
  let focused = null;
  const BrowserWindow = { getFocusedWindow: () => focused };
  const handlers = {};
  const ipcMain = { handle: (ch, fn) => { handlers[ch] = fn; } };
  const appEm = new EventEmitter();
  const opened = [];
  const shell = { openExternal: async (u) => { opened.push(u); } };
  const lw = installLearnMode({
    ipcMain, BrowserWindow, globalShortcut, screen: {}, getAuth: () => ({}), sendToRenderer: () => {},
    desktopDir: __dirname, appVersion: 't', electronApp: appEm, shell,
  });
  const key = lw.SHORTCUT;
  assert.ok(!registered.has(key), 'not registered while no aanya window is focused');
  focused = { isDestroyed: () => false };
  appEm.emit('browser-window-focus');
  await sleep(5);
  assert.ok(registered.has(key), 'registered while an aanya window is focused');
  focused = null;
  appEm.emit('browser-window-blur');
  await sleep(5);
  assert.ok(!registered.has(key), 'released when another app is in front');

  const r = await handlers['learn:start']({}, { openSettings: 'accessibility' });
  assert.ok(r.ok);
  assert.deepStrictEqual(opened, ['x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility']);
  const bad = await handlers['learn:open-settings']({}, { key: 'x' });
  assert.strictEqual(bad.ok, false);
  assert.strictEqual(opened.length, 1, 'only known panes open');
  lw.dispose();
  pass('⌘⇧L is held only while aanya is focused; permission buttons open the right pane');
}

async function testExtendUploadsToExtendEndpoint() {
  const { lm, ft } = controller();
  await lm.start({ topic: 'portal', extend: 7 });
  assert.strictEqual(lm.status().phase, 'recording');
  await lm.stop();
  for (let i = 0; i < 50 && lm.status().phase === 'uploading'; i += 1) await sleep(10);
  const up = ft.calls.find((c) => c.init.method === 'POST');
  // A re-teach uploads to the parent's /extend route, NOT a fresh session.
  assert.strictEqual(up.url, 'http://brain.test/learn/sessions/7/extend', up.url);
  assert.ok(up.init.body.get('events'), 'the extend recording is uploaded');
  pass('re-teach uploads to /learn/sessions/<id>/extend to be merged');
}

function testFmt() {
  assert.strictEqual(fmtDuration(0), '0:00');
  assert.strictEqual(fmtDuration(65000), '1:05');
  pass('duration formatting');
}

(async () => {
  try {
    testFmt();
    testMissingPermissions();
    await testShortcutScopedAndSettingsPane();
    await testStartStopUploadLearned();
    await testExtendUploadsToExtendEndpoint();
    await testPermissionWarnings();
    await testStartFailure();
    await testUploadFailureKeepsBundle();
    await testWireCallAndStatus();
    await testDeviceLinkRouting();
    console.log(`\n${passed} passed`);
  } catch (err) {
    console.error('FAIL', err && err.stack ? err.stack : err);
    process.exit(1);
  }
})();
