#!/usr/bin/env node
'use strict';

/**
 * Unit tests for voice-engine pure parts — no real mic.
 * Run: node desktop/scripts/test-voice-engine.js
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const {
  createVoiceEngine,
  encodeWav,
  stripWakeWord,
  SAMPLE_RATE,
} = require('../lib/voice-engine');
const { _setCacheForTest } = require('../lib/system-volume');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

function testWavHeader() {
  const pcm = Buffer.alloc(SAMPLE_RATE * 2); // 1s silence
  const wav = encodeWav(pcm, SAMPLE_RATE);
  assert.strictEqual(wav.toString('ascii', 0, 4), 'RIFF');
  assert.strictEqual(wav.toString('ascii', 8, 12), 'WAVE');
  assert.strictEqual(wav.readUInt16LE(20), 1); // PCM
  assert.strictEqual(wav.readUInt16LE(22), 1); // mono
  assert.strictEqual(wav.readUInt32LE(24), SAMPLE_RATE);
  assert.strictEqual(wav.readUInt16LE(34), 16);
  assert.strictEqual(wav.length, 44 + pcm.length);
  pass('encodeWav produces valid 16 kHz mono PCM16 header');
}

function testStripWake() {
  assert.strictEqual(stripWakeWord('aanya what time is it'), 'what time is it');
  assert.strictEqual(stripWakeWord('Anya'), '');
  assert.strictEqual(stripWakeWord('hello there'), null);
  pass('stripWakeWord variants');
}

async function testVolumeFields() {
  _setCacheForTest({ system_volume: 42, volume_muted: false });
  const events = [];
  const engine = createVoiceEngine({
    onEvent: (kind, data) => events.push({ kind, data }),
    createCapture: () => ({
      play() {},
      stopPlayback() {},
      startMic() {},
      stopMic() {},
      destroy() {},
    }),
    fetchImpl: async () => {
      throw new Error('no network in unit test');
    },
  });
  await engine.publish('state', { phase: 'listening' });
  await sleep(20);
  assert.ok(events.length >= 1);
  const d = events[0].data;
  assert.ok(Object.prototype.hasOwnProperty.call(d, 'system_volume'));
  assert.ok(Object.prototype.hasOwnProperty.call(d, 'volume_muted'));
  assert.strictEqual(d.system_volume, 42);
  assert.strictEqual(d.volume_muted, false);
  pass('every emitted payload carries system_volume + volume_muted');
  await engine.stop();
}

async function testNoToken() {
  const statuses = [];
  const engine = createVoiceEngine({
    onStatus: (s) => statuses.push({ ...s }),
    createCapture: () => ({
      play() {}, stopPlayback() {}, startMic() {}, stopMic() {}, destroy() {},
    }),
    fetchImpl: async () => new Response('{}'),
  });
  const st = await engine.start({ serverUrl: 'http://127.0.0.1:9', token: '' });
  assert.strictEqual(st.state, 'unavailable');
  assert.ok(/not signed in/i.test(st.detail || st.reason || ''), st.detail);
  pass('honest degradation: no token → unavailable');
  await engine.stop();
}

async function testStopCleans() {
  const destroyed = { cap: false };
  const engine = createVoiceEngine({
    createCapture: () => ({
      play() {},
      stopPlayback() {},
      startMic() {},
      stopMic() {},
      destroy() { destroyed.cap = true; },
    }),
    fetchImpl: async () => new Response('{}'),
  });
  // Force start past token check with a fake token; models must load.
  const st = await engine.start({
    serverUrl: 'http://127.0.0.1:9',
    token: 'test-token',
  });
  // May be connected or unavailable (if ort fails in weird env) — either way stop must clean.
  assert.ok(st);
  await engine.stop();
  assert.strictEqual(engine.status().running, false);
  assert.ok(destroyed.cap || st.state === 'unavailable', 'capture destroyed or never started');
  pass('stop() leaves nothing running');
}

async function testPhaseSequence() {
  _setCacheForTest({ system_volume: 50, volume_muted: false });
  const events = [];
  let pcmHandler = null;

  // Fake HTTP: transcribe → text, ask/stream → answer, speak → tiny wav
  const tinyPcm = Buffer.alloc(3200);
  const tinyWav = encodeWav(tinyPcm);

  const fetchImpl = async (url, init) => {
    const u = String(url);
    if (u.endsWith('/transcribe')) {
      return {
        ok: true,
        status: 200,
        async json() { return { text: 'aanya what is two plus two' }; },
        async text() { return ''; },
        async arrayBuffer() { return new ArrayBuffer(0); },
      };
    }
    if (u.includes('/ask/stream')) {
      const body = [
        'data: {"type":"activity","text":"thinking"}\n\n',
        'data: {"type":"answer","text":"Four."}\n\n',
        'data: {"type":"done"}\n\n',
      ].join('');
      return {
        ok: true,
        status: 200,
        body: {
          getReader() {
            let sent = false;
            return {
              async read() {
                if (sent) return { done: true, value: undefined };
                sent = true;
                return { done: false, value: Buffer.from(body) };
              },
            };
          },
        },
        async text() { return body; },
        async json() { return {}; },
        async arrayBuffer() { return new ArrayBuffer(0); },
      };
    }
    if (u.endsWith('/speak')) {
      return {
        ok: true,
        status: 200,
        async arrayBuffer() {
          return tinyWav.buffer.slice(tinyWav.byteOffset, tinyWav.byteOffset + tinyWav.byteLength);
        },
        async text() { return ''; },
        async json() { return {}; },
      };
    }
    if (u.endsWith('/conversations')) {
      return {
        ok: true,
        status: 200,
        async json() { return { id: 'conv-test-1' }; },
        async text() { return ''; },
      };
    }
    return { ok: false, status: 404, async text() { return 'nope'; }, async json() { return {}; } };
  };

  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-ve-'));
  const engine = createVoiceEngine({
    userDataPath: tmp,
    onEvent: (kind, data) => events.push({ kind, data }),
    fetchImpl,
    createCapture: (handlers) => {
      pcmHandler = handlers.onPcm;
      return {
        play() {
          setTimeout(() => handlers.onPlaybackEnded({ ok: true }), 30);
        },
        stopPlayback() {},
        startMic() {},
        stopMic() {},
        destroy() {},
      };
    },
  });

  const st = await engine.start({
    serverUrl: 'http://127.0.0.1:9',
    token: 'tok',
    userDataPath: tmp,
  });
  if (st.state !== 'connected') {
    // Models/runtime must load for this path — fail loudly.
    throw new Error(`expected connected, got ${JSON.stringify(st)}`);
  }

  // Drive a synthetic wake: feed enough energy + force processUtterance via
  // beginUtterance + processUtterance directly (pure path).
  const phases = () => events.filter((e) => e.kind === 'state').map((e) => e.data.phase);
  assert.ok(phases().includes('listening'), `phases=${JSON.stringify(phases())}`);

  // Scripted utterance path
  await engine.setPhase?.('capturing'); // may not exist — use publish
  await engine.publish('state', { phase: 'capturing' });
  const pcm = Buffer.alloc(SAMPLE_RATE * 2); // 1s
  // Put a quiet tone so it's not empty
  for (let i = 0; i < pcm.length; i += 2) pcm.writeInt16LE(1000, i);
  await engine.processUtterance(pcm);

  await sleep(100);
  const kinds = events.map((e) => e.kind);
  assert.ok(kinds.includes('transcript') || kinds.includes('answer') || kinds.includes('notice'),
    `expected transcript/answer, got ${JSON.stringify(kinds)}`);
  // Volume fields on all
  for (const e of events) {
    assert.ok(Object.prototype.hasOwnProperty.call(e.data, 'system_volume'), e.kind);
    assert.ok(Object.prototype.hasOwnProperty.call(e.data, 'volume_muted'), e.kind);
  }
  pass('scripted utterance emits phase events with volume fields');

  await engine.stop();
  assert.strictEqual(engine.status().running, false);
  void pcmHandler;
  try { fs.rmSync(tmp, { recursive: true, force: true }); } catch { /* ignore */ }
}

(async () => {
  try {
    testWavHeader();
    testStripWake();
    await testVolumeFields();
    await testNoToken();
    await testStopCleans();
    await testPhaseSequence();
    console.log(`\n${passed} passed`);
  } catch (err) {
    console.error('FAIL', err && err.stack ? err.stack : err);
    process.exit(1);
  }
})();
