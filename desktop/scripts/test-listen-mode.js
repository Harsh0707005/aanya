'use strict';

/**
 * Listening controller (lib/listen-mode.js) with a stand-in recorder and
 * server: pieces are spooled and uploaded, a dropped connection loses
 * nothing, stop finishes the conversation, silence stops it by itself, and
 * aanya's start/stop over the device link reach it.
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { createListenMode, trackNotes, fmtDuration } = require('../lib/listen-mode');
const { systemModeFor } = require('../lib/listen-recorder');
const { executeCall } = require('../lib/device-link');
const { createMediaHandler } = require('../lib/media-protocol');

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function fakeRecorder(result = { ok: true, mic: true, system: true }) {
  const r = { handlers: null, stopped: 0 };
  r.start = async (h) => { r.handlers = h; return result; };
  r.stop = async () => { r.stopped += 1; return { duration_ms: 1000 }; };
  r.dispose = () => {};
  return r;
}

function fakeServer() {
  const s = { calls: [], pieces: [], down: false, status: 'processing', finished: [] };
  s.fetch = async (url, init = {}) => {
    const route = url.replace('http://srv', '');
    s.calls.push(`${init.method} ${route}`);
    if (s.down) throw new Error('network down');
    const json = (obj, status = 200) => ({ ok: status < 400, status, json: async () => obj });
    assert.strictEqual(init.headers.Authorization, 'Bearer tok');
    if (init.method === 'POST' && route === '/listen/sessions') return json({ id: 7 });
    if (init.method === 'POST' && /\/segments$/.test(route)) {
      s.pieces.push({ source: init.body.get('source'), seq: init.body.get('seq'), silent: init.body.get('silent'),
        bytes: (await init.body.get('audio').arrayBuffer()).byteLength });
      return json({ id: s.pieces.length });
    }
    if (init.method === 'POST' && /\/finish$/.test(route)) { s.finished.push(route); return json({ status: 'processing' }); }
    if (init.method === 'GET') return json({ status: s.status, title: 'Design sync', summary: 'Talked about the launch.' });
    if (init.method === 'DELETE') return json({ deleted: true });
    return json({ detail: 'nope' }, 404);
  };
  return s;
}

function make(extra = {}) {
  const spoolDir = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-listen-test-'));
  const rec = extra.recorder || fakeRecorder();
  const srv = extra.server || fakeServer();
  const states = [];
  const ctl = createListenMode({
    recorder: rec, fetchImpl: srv.fetch, getAuth: () => ({ baseUrl: 'http://srv/', token: 'tok' }), spoolDir,
    onChange: (s) => states.push(s.phase), retryMs: [20], drainMs: extra.drainMs || 2000, finishPollMs: 20,
    resumeAfterMs: 3600000, platform: 'darwin', ...(extra.opts || {}),
  });
  return { ctl, rec, srv, states, spoolDir };
}

async function testHappyPath() {
  const { ctl, rec, srv, states, spoolDir } = make();
  const started = await ctl.start({ title: '  Design   sync ' });
  assert.ok(started.ok && started.id === 7, JSON.stringify(started));
  assert.match(started.text, /microphone and this computer/);
  assert.strictEqual(ctl.status().phase, 'listening');
  rec.handlers.onPiece({ source: 'mic', seq: 0, start_ms: 0, duration_ms: 60000, silent: false }, Buffer.from('abc'));
  rec.handlers.onPiece({ source: 'system', seq: 0, start_ms: 0, duration_ms: 60000, silent: true }, Buffer.from('defg'));
  await sleep(60);
  assert.deepStrictEqual(srv.pieces.map((p) => [p.source, p.silent, p.bytes]), [['mic', 'false', 3], ['system', 'true', 4]]);
  assert.strictEqual(fs.readdirSync(path.join(spoolDir, '7')).length, 0, 'sent pieces leave the spool');
  srv.status = 'ready';
  const stopped = await ctl.stop();
  assert.ok(stopped.ok, JSON.stringify(stopped));
  assert.strictEqual(rec.stopped, 1);
  assert.deepStrictEqual(srv.finished, ['/listen/sessions/7/finish']);
  await sleep(120);
  assert.strictEqual(ctl.status().phase, 'ready');
  assert.strictEqual(ctl.status().resultTitle, 'Design sync');
  assert.deepStrictEqual([...new Set(states)], ['starting', 'listening', 'stopping', 'finishing', 'ready']);
  assert.ok(!fs.existsSync(path.join(spoolDir, '7')));
  assert.strictEqual((await ctl.start({})).ok, true, 'can listen again afterwards');
  ctl.dispose();
}

async function testConnectionDropKeepsEverything() {
  const { ctl, rec, srv, spoolDir } = make({ drainMs: 150 });
  await ctl.start({});
  srv.down = true;
  rec.handlers.onPiece({ source: 'mic', seq: 0, start_ms: 0, duration_ms: 1000, silent: false }, Buffer.from('one'));
  rec.handlers.onPiece({ source: 'mic', seq: 1, start_ms: 1000, duration_ms: 1000, silent: false }, Buffer.from('two!'));
  await sleep(80);
  assert.strictEqual(srv.pieces.length, 0);
  // back online while still listening: the retry sends both, in order
  srv.down = false;
  await sleep(120);
  assert.deepStrictEqual(srv.pieces.map((p) => p.seq), ['0', '1']);

  // offline at stop: reported plainly, kept on disk, sent later
  srv.down = true;
  rec.handlers.onPiece({ source: 'mic', seq: 2, start_ms: 2000, duration_ms: 1000, silent: false }, Buffer.from('three'));
  const stopped = await ctl.stop();
  assert.strictEqual(stopped.ok, false);
  assert.match(stopped.error, /kept on this computer/);
  assert.ok(fs.existsSync(path.join(spoolDir, '7', 'mic-00002.webm')));
  srv.down = false;
  assert.strictEqual(await ctl.resumeSpool(), 1);
  assert.deepStrictEqual(srv.pieces.map((p) => p.seq), ['0', '1', '2']);
  assert.deepStrictEqual(srv.finished, ['/listen/sessions/7/finish']);
  assert.ok(!fs.existsSync(path.join(spoolDir, '7')));
  ctl.dispose();
}

async function testStartFailures() {
  // the microphone is refused: nothing is left on the server
  let t = make({ recorder: fakeRecorder({ ok: false, micError: 'NotAllowedError' }) });
  let r = await t.ctl.start({});
  assert.strictEqual(r.ok, false);
  assert.match(r.error, /microphone/);
  assert.ok(t.srv.calls.includes('DELETE /listen/sessions/7'));
  assert.strictEqual(t.ctl.status().phase, 'failed');
  t.ctl.dispose();
  // the server cannot be reached: the recorder is never started
  const srv = fakeServer(); srv.down = true;
  t = make({ server: srv });
  r = await t.ctl.start({});
  assert.strictEqual(r.ok, false);
  assert.strictEqual(t.rec.handlers, null);
  t.ctl.dispose();
}

async function testStopsItselfWhenQuiet() {
  let clock = 1000;
  const ticks = [];
  const timers = { setTimeout, clearTimeout, setInterval: (fn) => { ticks.push(fn); return ticks.length; }, clearInterval: () => {} };
  const { ctl, rec, srv } = make({ opts: { now: () => clock, timers, idleStopMs: 60000 } });
  await ctl.start({});
  clock += 30000; rec.handlers.onLevel({ mic: 0.05, system: 0 });   // someone speaks
  clock += 50000; ticks[0]();
  assert.strictEqual(ctl.status().phase, 'listening', 'sound 50 s ago is not silence yet');
  clock += 20000; ticks[0]();
  assert.strictEqual(ctl.status().stopReason, 'quiet');
  assert.strictEqual(rec.stopped, 1);
  await sleep(20);
  void srv;
  ctl.dispose();
}

async function testWireCallsAndNotes() {
  const { ctl } = make({ recorder: fakeRecorder({ ok: true, mic: true, system: false, systemError: 'permission' }) });
  const frame = async (args) => executeCall({ id: 'c1', tool: 'listen', args }, { capabilities: ['listen'], listenImpl: ctl });
  let res = await frame({ action: 'start', title: 'Call' });
  assert.ok(res.ok, JSON.stringify(res));
  assert.match(res.payload.text, /microphone only/);
  assert.strictEqual(ctl.status().notes[0].key, 'screen_recording');
  res = await frame({ action: 'status' });
  assert.match(res.payload.text, /Listening \(conversation #7\)/);
  res = await frame({ action: 'start' });
  assert.strictEqual(res.ok, false);
  res = await frame({ action: 'stop' });
  assert.ok(res.ok && /notes for conversation #7/.test(res.payload.text));
  const none = await executeCall({ id: 'c2', tool: 'listen', args: { action: 'start' } }, { capabilities: [] });
  assert.strictEqual(none.ok, false);
  ctl.dispose();
}

async function testSmallPieces() {
  assert.deepStrictEqual(systemModeFor('darwin', 'granted'), { mode: 'loopback', reason: '' });
  assert.deepStrictEqual(systemModeFor('darwin', 'denied'), { mode: 'off', reason: 'permission' });
  assert.strictEqual(systemModeFor('win32').mode, 'loopback');
  assert.strictEqual(systemModeFor('linux').mode, 'monitor');
  assert.strictEqual(trackNotes({ mic: true, system: true }, 'darwin').length, 0);
  assert.match(trackNotes({ mic: false, system: true, micError: 'NotAllowedError' }, 'win32')[0].text, /Allow the microphone/);
  assert.strictEqual(fmtDuration(3723000), '1 h 2 min');
  // the kept recording plays through the app's own media scheme
  const seen = [];
  const handle = createMediaHandler({
    baseUrl: () => 'http://srv', token: () => 'tok',
    fetchImpl: async (url, init) => { seen.push([url, init.headers.Range]); return new Response('x', { status: 206, headers: { 'content-type': 'audio/webm' } }); },
  });
  const res = await handle(new Request('aanya-media://listen/42', { headers: { range: 'bytes=0-9' } }));
  assert.strictEqual(res.status, 206);
  assert.deepStrictEqual(seen, [['http://srv/listen/sessions/42/audio', 'bytes=0-9']]);
  assert.strictEqual((await handle(new Request('aanya-media://listen/42x'))).status, 404);
}

(async () => {
  const tests = [testHappyPath, testConnectionDropKeepsEverything, testStartFailures, testStopsItselfWhenQuiet,
    testWireCallsAndNotes, testSmallPieces];
  for (const t of tests) { await t(); console.log(`ok  ${t.name}`); }
  console.log(`\n${tests.length} listen-mode tests passed`);
})().catch((err) => { console.error(err); process.exit(1); });
