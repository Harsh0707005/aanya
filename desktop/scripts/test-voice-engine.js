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
  findWakeWord,
  speechMentionsName,
  saveConversationId,
  SAMPLE_RATE,
} = require('../lib/voice-engine');
const { createScreenTurn } = require('../lib/screen-turn');
const Screen = require('../lib/screen-context');
const { _setCacheForTest } = require('../lib/system-volume');

function hermeticScreenTurn() {
  // Fixed cursor, no deictic in these tests' transcripts → the gate stays
  // shut and nothing enumerates. Keeps the suite off the real screen.
  const collector = Screen.createScreenContextCollector({
    now: () => 1_000_000,
    cursor: async () => ({ x: 1, y: 1, display_id: 1 }),
    listWindows: async () => [],
    displays: async () => [],
    ax: async () => [],
    capture: async () => null,
  });
  return createScreenTurn({
    collector,
    setInterval: () => ({ unref() {} }),
    clearInterval() {},
  });
}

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
    screenTurn: hermeticScreenTurn(),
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
    screenTurn: hermeticScreenTurn(),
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
    screenTurn: hermeticScreenTurn(),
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
    screenTurn: hermeticScreenTurn(),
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
  assert.ok(kinds.includes('answer'), `expected answer, got ${JSON.stringify(kinds)}`);
  assert.ok(!kinds.includes('tool'), `activity lines must not become tool events: ${JSON.stringify(kinds)}`);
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

function oneSecondPcm() {
  const pcm = Buffer.alloc(SAMPLE_RATE * 2);
  for (let i = 0; i < pcm.length; i += 2) pcm.writeInt16LE(1000, i);
  return pcm;
}

function tinySpeakWav() {
  return encodeWav(Buffer.alloc(3200));
}

/**
 * Boots a connected engine against a scripted brain. `plan.reads` is the
 * sequence of SSE chunks (string or a function returning a string/Promise).
 */
async function bootScripted(plan) {
  const events = [];
  const speaks = [];
  const tinyWav = tinySpeakWav();
  let reads = 0;
  const fetchImpl = async (url, init) => {
    const u = String(url);
    if (typeof plan.onRequest === 'function') {
      try { plan.onRequest(u, init); } catch { /* ignore */ }
    }
    if (u.endsWith('/transcribe')) {
      return {
        ok: true, status: 200,
        async json() { return { text: plan.transcript || 'aanya check the server' }; },
        async text() { return ''; },
      };
    }
    if (u.endsWith('/conversations')) {
      return {
        ok: true, status: 200,
        async json() { return { id: 'conv-test-1' }; },
        async text() { return ''; },
      };
    }
    if (u.includes('/ask/stream')) {
      return {
        ok: true, status: 200,
        body: {
          getReader() {
            return {
              async read() {
                if (reads >= plan.reads.length) return { done: true, value: undefined };
                const chunk = plan.reads[reads++];
                const text = typeof chunk === 'function' ? await chunk() : chunk;
                if (text == null) return { done: true, value: undefined };
                return { done: false, value: Buffer.from(text) };
              },
            };
          },
        },
        async text() { return ''; },
        async json() { return {}; },
      };
    }
    if (u.endsWith('/summarize')) {
      if (typeof plan.summarize === 'function') {
        const out = await plan.summarize(init);
        const status = out && out.status ? out.status : 200;
        const body = out && Object.prototype.hasOwnProperty.call(out, 'body') ? out.body : out;
        return {
          ok: status >= 200 && status < 300,
          status,
          async json() { return body || {}; },
          async text() { return JSON.stringify(body || {}); },
        };
      }
      return { ok: false, status: 404, async text() { return 'nope'; }, async json() { return {}; } };
    }
    if (u.endsWith('/speak')) {
      let text = '';
      try { text = JSON.parse(init.body).text; } catch { text = String(init.body || ''); }
      speaks.push({ at: Date.now(), text });
      return {
        ok: true, status: 200,
        async arrayBuffer() {
          return tinyWav.buffer.slice(tinyWav.byteOffset, tinyWav.byteOffset + tinyWav.byteLength);
        },
        async text() { return ''; },
        async json() { return {}; },
      };
    }
    return { ok: false, status: 404, async text() { return 'nope'; }, async json() { return {}; } };
  };

  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-ve-'));
  const engine = createVoiceEngine({
    screenTurn: hermeticScreenTurn(),
    userDataPath: tmp,
    onEvent: (kind, data) => events.push({ kind, data }),
    fetchImpl,
    createCapture: (handlers) => ({
      play() { setTimeout(() => handlers.onPlaybackEnded({ ok: true }), 20); },
      stopPlayback() {},
      startMic() {},
      stopMic() {},
      destroy() {},
    }),
  });
  const st = await engine.start({
    serverUrl: 'http://127.0.0.1:9',
    token: 'tok',
    userDataPath: tmp,
  });
  if (st.state !== 'connected') throw new Error(`expected connected, got ${JSON.stringify(st)}`);
  return {
    engine, events, speaks, tmp,
    async stop() {
      await engine.stop();
      try { fs.rmSync(tmp, { recursive: true, force: true }); } catch { /* ignore */ }
    },
  };
}

async function until(pred, ms, label) {
  const start = Date.now();
  while (Date.now() - start < ms) {
    if (pred()) return;
    await sleep(20);
  }
  throw new Error(`timed out waiting for ${label}`);
}

async function testAckBeforeStreamCloseAndResultSpoken() {
  let release;
  const hold = new Promise((r) => { release = r; });
  let releasedAt = 0;
  const answer = 'data: {"type":"activity","text":"using tool: cursor_agent(prompt=Inspect worker t7 title: check-the-server-internal-worker-title-that-clips-the-notch)"}\n\n'
    + 'data: {"type":"task","task_id":"t7","status":"started","title":"check the server","conversation_id":"conv-test-1"}\n\n'
    + 'data: {"type":"answer","answer":"On it, I am pulling the latest status."}\n\n';
  const tail = 'data: {"type":"task","task_id":"t7","status":"done","title":"check the server","result":"The server is healthy and serving traffic on port eighty ten.","conversation_id":"conv-test-1"}\n\n'
    + 'data: {"type":"done"}\n\n';
  const ctx = await bootScripted({
    reads: [
      answer,
      async () => { await hold; return tail; },
    ],
  });
  try {
    await ctx.engine.processUtterance(oneSecondPcm());
    await until(() => ctx.speaks.length >= 1, 3000, 'ack /speak');
    assert.ok(releasedAt === 0, 'ack must be spoken before the stream is released');
    assert.strictEqual(ctx.speaks[0].text, 'On it, I am pulling the latest status.');
    assert.ok(!ctx.events.some((e) => e.kind === 'tool'), 'no raw tool line published');
    releasedAt = Date.now();
    release();
    await until(() => ctx.speaks.length >= 2, 3000, 'result /speak');
    assert.ok(ctx.speaks[1].at >= releasedAt);
    assert.ok(ctx.speaks[1].text.includes('Your task, check the server, is done.'), ctx.speaks[1].text);
    assert.ok(ctx.speaks[1].text.includes('The server is healthy and serving traffic on port eighty ten.'), ctx.speaks[1].text);
    await sleep(150);
    assert.strictEqual(ctx.speaks.length, 2);
    pass('ack is spoken before stream close; the full result is spoken once');
  } finally {
    await ctx.stop();
  }
}

async function testSyncAnswerIsSilentAfterward() {
  const ctx = await bootScripted({
    reads: [
      'data: {"type":"answer","answer":"Four."}\n\ndata: {"type":"done"}\n\n',
    ],
  });
  try {
    await ctx.engine.processUtterance(oneSecondPcm());
    await until(() => ctx.speaks.length >= 1, 3000, 'sync /speak');
    await sleep(200);
    assert.strictEqual(ctx.speaks.length, 1);
    assert.strictEqual(ctx.speaks[0].text, 'Four.');
    assert.ok(!ctx.speaks[0].text.includes('Your task'));
    pass('a synchronous answer is spoken once and has no completion');
  } finally {
    await ctx.stop();
  }
}

async function testTwoWorkersOneSummaryViaWs() {
  let release;
  const hold = new Promise((r) => { release = r; });
  const ctx = await bootScripted({
    reads: [
      'data: {"type":"answer","answer":"On it."}\n\n',
      async () => { await hold; return 'data: {"type":"done"}\n\n'; },
    ],
  });
  try {
    const pending = ctx.engine.processUtterance(oneSecondPcm());
    await until(() => ctx.speaks.length >= 1, 3000, 'ack');
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't1', status: 'started', title: 'alpha', conversation_id: 'conv-test-1',
    });
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't2', status: 'started', title: 'beta', conversation_id: 'conv-test-1',
    });
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't1', status: 'done', title: 'alpha', result: 'Alpha is ready.',
      conversation_id: 'conv-test-1',
    });
    await sleep(120);
    assert.strictEqual(ctx.speaks.length, 1, 'first worker finishing must not speak yet');
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't2', status: 'failed', title: 'beta', error: 'disk full',
      conversation_id: 'conv-test-1',
    });
    await until(() => ctx.speaks.length >= 2, 3000, 'consolidated /speak');
    assert.ok(ctx.speaks[1].text.includes('Alpha is ready.'), ctx.speaks[1].text);
    assert.ok(ctx.speaks[1].text.includes('disk full'), ctx.speaks[1].text);
    release();
    await pending;
    await sleep(150);
    assert.strictEqual(ctx.speaks.length, 2);
    pass('two workers produce one consolidated /speak from /ws');
  } finally {
    release();
    await ctx.stop();
  }
}

async function testDoesNotSpeakOverCapture() {
  let release;
  const hold = new Promise((r) => { release = r; });
  const ctx = await bootScripted({
    reads: [
      'data: {"type":"answer","answer":"On it."}\n\n',
      async () => { await hold; return 'data: {"type":"done"}\n\n'; },
    ],
  });
  try {
    const pending = ctx.engine.processUtterance(oneSecondPcm());
    await until(() => ctx.speaks.length >= 1, 3000, 'ack');
    ctx.engine.beginUtterance();
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't1', status: 'started', title: 'check server', conversation_id: 'conv-test-1',
    });
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't1', status: 'done', title: 'check server',
      result: 'The server is healthy.', conversation_id: 'conv-test-1',
    });
    await sleep(200);
    assert.strictEqual(ctx.speaks.length, 1, 'completion must wait while the mic is capturing');
    ctx.engine.finishUtterance();
    await until(() => ctx.speaks.length >= 2, 3000, 'completion after capture');
    assert.ok(ctx.speaks[1].text.includes('The server is healthy.'), ctx.speaks[1].text);
    release();
    await pending;
    pass('a completion does not speak over an active capture');
  } finally {
    release();
    await ctx.stop();
  }
}

async function testUnspeakableCompletionNotices() {
  let release;
  const hold = new Promise((r) => { release = r; });
  const ctx = await bootScripted({
    reads: [
      'data: {"type":"answer","answer":"On it."}\n\n',
      async () => { await hold; return 'data: {"type":"done"}\n\n'; },
    ],
  });
  try {
    const pending = ctx.engine.processUtterance(oneSecondPcm());
    await until(() => ctx.speaks.length >= 1, 3000, 'ack');
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't1', status: 'started', title: 'check server', conversation_id: 'conv-test-1',
    });
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't1', status: 'interrupted', title: 'check server', conversation_id: 'conv-test-1',
    });
    await until(
      () => ctx.events.some((e) => e.kind === 'notice' && /Could not speak the result/.test(e.data.text || '')),
      3000,
      'notice',
    );
    await sleep(120);
    assert.strictEqual(ctx.speaks.length, 1);
    release();
    await pending;
    pass('an unspeakable completion surfaces a notice');
  } finally {
    release();
    await ctx.stop();
  }
}

async function testSpokenPreferredAndFullAnswerPublished() {
  const full = 'The server is healthy and serving traffic on port eighty ten. Logs are attached in the desktop transcript for you to read.';
  const asks = [];
  const ctx = await bootScripted({
    onRequest(u, init) {
      if (String(u).includes('/ask/stream')) asks.push(JSON.parse(init.body));
    },
    reads: [
      `data: ${JSON.stringify({
        type: 'answer',
        answer: full,
        spoken: 'The server is healthy.',
      })}\n\ndata: {"type":"done"}\n\n`,
    ],
  });
  try {
    await ctx.engine.processUtterance(oneSecondPcm());
    await until(() => ctx.speaks.length >= 1, 3000, 'spoken /speak');
    await sleep(200);
    assert.strictEqual(ctx.speaks.length, 1);
    assert.strictEqual(ctx.speaks[0].text, 'The server is healthy.');
    const published = ctx.events.filter((e) => e.kind === 'answer').map((e) => e.data.text);
    assert.ok(published.includes(full), JSON.stringify(published));
    assert.strictEqual(asks.length, 1);
    assert.strictEqual(asks[0].voice, true);
    pass('spoken is what /speak gets; the published answer stays the full text; voice:true is sent');
  } finally {
    await ctx.stop();
  }
}

async function testSpokenNullFallsBackToFullAnswer() {
  const full = 'Four.';
  const ctx = await bootScripted({
    reads: [
      `data: ${JSON.stringify({ type: 'answer', answer: full, spoken: null })}\n\ndata: {"type":"done"}\n\n`,
    ],
  });
  try {
    await ctx.engine.processUtterance(oneSecondPcm());
    await until(() => ctx.speaks.length >= 1, 3000, 'fallback /speak');
    await sleep(150);
    assert.strictEqual(ctx.speaks.length, 1);
    assert.strictEqual(ctx.speaks[0].text, full);
    const published = ctx.events.filter((e) => e.kind === 'answer').map((e) => e.data.text);
    assert.ok(published.includes(full));
    pass('a null spoken field falls back to the full answer, still spoken once');
  } finally {
    await ctx.stop();
  }
}

async function testSummarizeSuccessSpeaksOutcome() {
  const outcome = 'Both checks finished. One is ready, and the other ran out of disk.';
  const bodies = [];
  let release;
  const hold = new Promise((r) => { release = r; });
  let workingAtSummarize = false;
  const ctx = await bootScripted({
    reads: [
      'data: {"type":"answer","answer":"On it."}\n\n',
      async () => { await hold; return 'data: {"type":"done"}\n\n'; },
    ],
    summarize: async (init) => {
      bodies.push(JSON.parse(init.body));
      workingAtSummarize = ctx.engine.phase === 'working' && ctx.speaks.length === 1;
      await sleep(120);
      workingAtSummarize = workingAtSummarize && ctx.engine.phase === 'working' && ctx.speaks.length === 1;
      return { spoken: outcome };
    },
  });
  try {
    const pending = ctx.engine.processUtterance(oneSecondPcm());
    await until(() => ctx.speaks.length >= 1, 3000, 'ack');
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't1', status: 'started', title: 'alpha-worker-title',
      conversation_id: 'conv-test-1',
    });
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't2', status: 'started', title: 'beta-worker-title',
      conversation_id: 'conv-test-1',
    });
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't1', status: 'done', title: 'alpha-worker-title',
      result: 'Alpha is ready.', conversation_id: 'conv-test-1',
    });
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't2', status: 'failed', title: 'beta-worker-title',
      error: 'disk full', conversation_id: 'conv-test-1',
    });
    await until(() => ctx.speaks.length >= 2, 3000, 'outcome /speak');
    await sleep(150);
    assert.strictEqual(ctx.speaks.length, 2);
    assert.strictEqual(ctx.speaks[1].text, outcome);
    assert.ok(!/t1|t2|alpha-worker-title|beta-worker-title|working —/.test(ctx.speaks[1].text));
    assert.strictEqual(bodies.length, 1);
    assert.strictEqual(bodies[0].kind, 'completion');
    assert.ok(bodies[0].text.includes('Alpha is ready.'), bodies[0].text);
    assert.ok(bodies[0].text.includes('disk full'), bodies[0].text);
    assert.ok(workingAtSummarize, `notch working state must cover /summarize, phase=${ctx.engine.phase}`);
    const shown = ctx.events.filter((e) => e.kind === 'answer').map((e) => e.data.text);
    assert.ok(shown.some((t) => t && t.includes('Alpha is ready.') && t.includes('disk full')), JSON.stringify(shown));
    assert.ok(!shown.includes(outcome));
    release();
    await pending;
    pass('completion /speak is the outcome; the published text stays the full result; dots cover /summarize');
  } finally {
    release();
    await ctx.stop();
  }
}

async function testSummarizeFailureFallsBack() {
  let release;
  const hold = new Promise((r) => { release = r; });
  const ctx = await bootScripted({
    reads: [
      'data: {"type":"answer","answer":"On it."}\n\n',
      async () => { await hold; return 'data: {"type":"done"}\n\n'; },
    ],
    summarize: async () => ({ status: 500, body: { error: 'down' } }),
  });
  try {
    const pending = ctx.engine.processUtterance(oneSecondPcm());
    await until(() => ctx.speaks.length >= 1, 3000, 'ack');
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't1', status: 'started', title: 'check the server',
      conversation_id: 'conv-test-1',
    });
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't1', status: 'done', title: 'check the server',
      result: 'The server is healthy.', conversation_id: 'conv-test-1',
    });
    await until(() => ctx.speaks.length >= 2, 3000, 'fallback completion');
    await sleep(100);
    assert.strictEqual(ctx.speaks.length, 2);
    assert.ok(ctx.speaks[1].text.includes('Your task, check the server, is done.'), ctx.speaks[1].text);
    assert.ok(ctx.speaks[1].text.includes('The server is healthy.'), ctx.speaks[1].text);
    assert.ok(ctx.speaks[1].text.length > 0);
    release();
    await pending;
    pass('/summarize failure speaks the deterministic announcement, not silence');
  } finally {
    release();
    await ctx.stop();
  }
}

async function testSummarizeNullFallsBack() {
  let release;
  const hold = new Promise((r) => { release = r; });
  const ctx = await bootScripted({
    reads: [
      'data: {"type":"answer","answer":"On it."}\n\n',
      async () => { await hold; return 'data: {"type":"done"}\n\n'; },
    ],
    summarize: async () => ({ spoken: null }),
  });
  try {
    const pending = ctx.engine.processUtterance(oneSecondPcm());
    await until(() => ctx.speaks.length >= 1, 3000, 'ack');
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't9', status: 'started', title: 'check mail',
      conversation_id: 'conv-test-1',
    });
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't9', status: 'done', title: 'check mail',
      result: 'Three unread.', conversation_id: 'conv-test-1',
    });
    await until(() => ctx.speaks.length >= 2, 3000, 'null fallback');
    assert.ok(ctx.speaks[1].text.includes('Your task, check mail, is done.'), ctx.speaks[1].text);
    assert.ok(ctx.speaks[1].text.includes('Three unread.'), ctx.speaks[1].text);
    release();
    await pending;
    pass('a null spoken summary falls back to the deterministic announcement');
  } finally {
    release();
    await ctx.stop();
  }
}

function idleStateEvents(ctx) {
  return ctx.events.filter((e) => e.kind === 'state' && e.data && e.data.phase === 'idle');
}

async function testRestingListeningAfterImmediateAnswer() {
  const ctx = await bootScripted({
    reads: [
      'data: {"type":"answer","answer":"Four."}\n\ndata: {"type":"done"}\n\n',
    ],
  });
  try {
    await ctx.engine.processUtterance(oneSecondPcm());
    await until(() => ctx.speaks.length >= 1, 3000, 'answer spoken');
    assert.strictEqual(ctx.engine.phase, 'listening', 'resting state is listening');
    await sleep(1200);
    assert.strictEqual(ctx.engine.phase, 'listening', 'still listening well after the old 900ms linger');
    assert.strictEqual(idleStateEvents(ctx).length, 0, 'a running engine never publishes idle');
    pass('an immediate answer rests on listening and stays there');
  } finally {
    await ctx.stop();
  }
}

async function testRestingListeningAfterCompletion() {
  let release;
  const hold = new Promise((r) => { release = r; });
  const ctx = await bootScripted({
    reads: [
      'data: {"type":"answer","answer":"On it."}\n\n',
      async () => { await hold; return 'data: {"type":"done"}\n\n'; },
    ],
    summarize: async () => ({ spoken: 'Done.', display: 'Done' }),
  });
  try {
    const pending = ctx.engine.processUtterance(oneSecondPcm());
    await until(() => ctx.speaks.length >= 1, 3000, 'ack');
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't1', status: 'started', title: 'check the server',
      conversation_id: 'conv-test-1',
    });
    ctx.engine.ingestWsEvent({
      type: 'task', task_id: 't1', status: 'done', title: 'check the server',
      result: 'The server is healthy.', conversation_id: 'conv-test-1',
    });
    await until(() => ctx.speaks.length >= 2, 3000, 'completion spoken');
    await until(() => ctx.engine.phase === 'listening', 2000, 'rest on listening');
    await sleep(1200);
    assert.strictEqual(ctx.engine.phase, 'listening', 'still listening well after the old 900ms linger');
    assert.strictEqual(idleStateEvents(ctx).length, 0, 'a running engine never publishes idle');
    release();
    await pending;
    pass('a worker completion rests on listening and stays there');
  } finally {
    release();
    await ctx.stop();
  }
}

async function testNewPhaseDuringLingerWins() {
  const ctx = await bootScripted({
    reads: [
      'data: {"type":"answer","answer":"Four."}\n\ndata: {"type":"done"}\n\n',
    ],
  });
  try {
    await ctx.engine.processUtterance(oneSecondPcm());
    await until(() => ctx.speaks.length >= 1, 3000, 'answer spoken');
    // A new capture begins during what used to be the idle-settle linger.
    await sleep(50);
    await ctx.engine.setPhase('capturing');
    await sleep(1200);
    assert.strictEqual(
      ctx.engine.phase, 'capturing',
      'a new capture during the old linger still wins',
    );
    assert.strictEqual(idleStateEvents(ctx).length, 0, 'nothing later collapses the engine to idle');
    pass('a new capture/phase during the linger still wins');
  } finally {
    await ctx.stop();
  }
}

async function testDisplayPublishedAlongsideFullAnswer() {
  const full = 'The server is healthy and serving traffic on port eighty ten.';
  const ctx = await bootScripted({
    reads: [
      `data: ${JSON.stringify({
        type: 'answer',
        answer: full,
        spoken: 'The server is healthy.',
        display: 'Server healthy',
      })}\n\ndata: {"type":"done"}\n\n`,
    ],
  });
  try {
    await ctx.engine.processUtterance(oneSecondPcm());
    await until(() => ctx.speaks.length >= 1, 3000, 'spoken /speak');
    const answers = ctx.events.filter((e) => e.kind === 'answer');
    assert.ok(answers.length >= 1, 'an answer event was published');
    const last = answers[answers.length - 1];
    assert.strictEqual(last.data.text, full, 'the published text stays the full answer');
    assert.strictEqual(last.data.display, 'Server healthy');
    pass('a display field is published on the answer event while text stays the full answer');
  } finally {
    await ctx.stop();
  }
}

function oneChunkSse(obj) {
  const body = `data: ${JSON.stringify(obj)}\n\n`;
  let sent = false;
  return {
    ok: true,
    status: 200,
    body: {
      getReader() {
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
  };
}

/**
 * Drive one processUtterance against a scripted brain. `mode` is 'sse' or
 * 'json' (the /ask fallback). `responses` is the sequence of answer payloads.
 */
async function driveScreenTurn({ mode, responses, transcript, card, onRelease, snipMode }) {
  const bodies = [];
  const discards = { n: 0 };
  let releases = 0;
  let responseIndex = 0;
  const screenTurn = createScreenTurn({
    collector: {
      startPreWake() {},
      samplePointer() { return Promise.resolve(null); },
      onWake() {},
      async onUtteranceEnd() { return { card }; },
      peek() { return card; },
      async release(ids) {
        releases += 1;
        if (onRelease) onRelease(ids);
        return {
          ...card,
          frames: (ids || []).map((id) => ({
            window_id: id, bytes: 4, kind: 'window', data: 'aaaa',
          })),
        };
      },
      discard() { discards.n += 1; },
      ...(snipMode ? {
        trailEnd() {},
        snipInputs: () => ({ gate: { screen_related: true }, pointer: {}, samples: [{ x: 5, y: 6, t_ms: 0 }] }),
      } : {}),
    },
    ...(snipMode ? {
      env: {},
      snipProbe: async () => ({
        results: [{}, { app: 'Notes' }, snipMode === 'fail'
          ? { error: 'no permission' }
          : { image_b64: 'QUJD', mime: 'image/jpeg', cropped: false, display: { id: 1 } }],
      }),
    } : {}),
    setInterval: () => ({ unref() {} }),
    clearInterval() {},
  });
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-ve-screen-'));
  saveConversationId(tmp, 'conv-baseline');
  const speaks = [];
  const tinyWav = tinySpeakWav();
  const fetchImpl = async (url, init) => {
    const u = String(url);
    if (u.endsWith('/transcribe')) {
      return {
        ok: true, status: 200,
        async json() { return { text: transcript }; },
        async text() { return ''; },
      };
    }
    if (u.endsWith('/speak')) {
      let text = '';
      try { text = JSON.parse(init.body).text; } catch { text = ''; }
      speaks.push(text);
      return {
        ok: true, status: 200,
        async arrayBuffer() {
          return tinyWav.buffer.slice(tinyWav.byteOffset, tinyWav.byteOffset + tinyWav.byteLength);
        },
        async text() { return ''; },
        async json() { return {}; },
      };
    }
    const isStream = u.includes('/ask/stream');
    const isAsk = u.endsWith('/ask');
    if (mode === 'json' && isStream) {
      return { ok: false, status: 404, async text() { return 'no stream'; }, async json() { return {}; } };
    }
    if ((mode === 'sse' && isStream) || (mode === 'json' && isAsk)) {
      bodies.push(String(init.body));
      const payload = responses[Math.min(responseIndex, responses.length - 1)];
      responseIndex += 1;
      if (mode === 'json') {
        return {
          ok: true, status: 200,
          async json() { return payload; },
          async text() { return JSON.stringify(payload); },
        };
      }
      return oneChunkSse({ type: 'answer', ...payload });
    }
    return { ok: false, status: 404, async text() { return 'nope'; }, async json() { return {}; } };
  };
  const engine = createVoiceEngine({
    screenTurn,
    userDataPath: tmp,
    fetchImpl,
    onEvent() {},
    createCapture: (handlers) => ({
      play() { setTimeout(() => handlers.onPlaybackEnded({ ok: true }), 15); },
      stopPlayback() {},
      startMic() {},
      stopMic() {},
      destroy() {},
    }),
  });
  const st = await engine.start({
    serverUrl: 'http://127.0.0.1:9',
    token: 'tok',
    userDataPath: tmp,
  });
  if (st.state !== 'connected') throw new Error(`expected connected, got ${JSON.stringify(st)}`);
  await engine.processUtterance(oneSecondPcm());
  await until(() => speaks.length >= 1, 3000, 'spoken answer');
  await sleep(40);
  const turns = engine._turnCount;
  await engine.stop();
  try { fs.rmSync(tmp, { recursive: true, force: true }); } catch { /* ignore */ }
  return { bodies, speaks, turns, releases, discards: discards.n };
}

const PEEK_CARD = {
  v: 1,
  kind: 'screen_context',
  screen_related: true,
  windows: [{ window_id: 7, app: 'Notes', title: 'Hi', pixels_needed: true }],
  frames: [{ window_id: 7, bytes: 4, kind: 'window' }],
};

async function testSnipOnWire() {
  const transcript = 'aanya what does this say';
  const ok = await driveScreenTurn({
    mode: 'sse', transcript, card: PEEK_CARD, snipMode: 'ok',
    responses: [{ answer: 'It says hi.', spoken: 'It says hi.', screen_context_signal: 'snip_answered' }],
  });
  assert.strictEqual(ok.bodies.length, 1);
  const body = JSON.parse(ok.bodies[0]);
  assert.strictEqual(body.screen_snip.kind, 'screen_snip');
  assert.strictEqual(body.screen_snip.app, 'Notes');
  assert.strictEqual(Object.prototype.hasOwnProperty.call(body, 'screen_context'), false, 'snip instead of card');
  assert.strictEqual(ok.speaks[0], 'It says hi.');
  assert.strictEqual(ok.releases, 0);

  const failed = await driveScreenTurn({
    mode: 'sse', transcript, card: PEEK_CARD, snipMode: 'fail',
    responses: [{ answer: 'Card path answer.', spoken: 'Card path answer.' }],
  });
  const fb = JSON.parse(failed.bodies[0]);
  assert.strictEqual(Object.prototype.hasOwnProperty.call(fb, 'screen_snip'), false);
  assert.strictEqual(fb.screen_context.kind, 'screen_context', 'snip failure falls back to the card');
  pass('voice ask sends screen_snip instead of the card, and falls back to the card when the snip fails');
}

async function testScreenSignals() {
  const transcript = 'aanya what does this say';
  const notRelated = await driveScreenTurn({
    mode: 'sse',
    transcript,
    card: PEEK_CARD,
    responses: [{
      answer: 'Four.',
      spoken: 'Four.',
      screen_context_signal: 'not_screen_related',
    }],
  });
  assert.strictEqual(notRelated.bodies.length, 1);
  assert.strictEqual(notRelated.speaks[0], 'Four.');
  assert.ok(!notRelated.bodies[0].includes('"data"'), 'not_screen_related sends no image bytes');
  assert.ok(notRelated.discards >= 1);
  assert.strictEqual(notRelated.releases, 0);

  const resolved = await driveScreenTurn({
    mode: 'sse',
    transcript,
    card: PEEK_CARD,
    responses: [{
      answer: 'It says hello.',
      spoken: 'It says hello.',
      screen_context_signal: 'resolved',
    }],
  });
  assert.strictEqual(resolved.bodies.length, 1);
  assert.strictEqual(resolved.speaks.length, 1);
  assert.strictEqual(resolved.speaks[0], 'It says hello.');
  assert.strictEqual(resolved.releases, 0);
  const resolvedBody = JSON.parse(resolved.bodies[0]);
  assert.strictEqual(resolvedBody.frames ? resolvedBody.frames.length : resolvedBody.screen_context.frames.length, 1);
  assert.strictEqual(resolvedBody.screen_context.frames[0].data, undefined);

  const ambiguous = await driveScreenTurn({
    mode: 'sse',
    transcript,
    card: PEEK_CARD,
    responses: [{
      answer: 'Which window — Notes or Safari?',
      spoken: 'Which window, Notes or Safari?',
      screen_context_signal: 'ambiguous',
      screen_context_candidates: [
        { window_id: 7, app: 'Notes', title: 'Hi' },
        { window_id: 8, app: 'Safari', title: 'Inbox' },
      ],
    }],
  });
  assert.strictEqual(ambiguous.bodies.length, 1);
  assert.strictEqual(ambiguous.speaks[0], 'Which window, Notes or Safari?');
  assert.strictEqual(ambiguous.releases, 0);
  assert.ok(ambiguous.discards >= 1);

  let releasedIds = null;
  const frames = await driveScreenTurn({
    mode: 'sse',
    transcript,
    card: PEEK_CARD,
    onRelease(ids) { releasedIds = ids; },
    responses: [
      {
        answer: 'I need a closer look.',
        spoken: 'I need a closer look.',
        screen_context_signal: 'need_frames',
        screen_context_candidates: [{ window_id: 7, app: 'Notes', title: 'Hi' }],
      },
      {
        answer: 'The note says hello.',
        spoken: 'The note says hello.',
        screen_context_signal: 'resolved',
      },
    ],
  });
  assert.strictEqual(frames.bodies.length, 2, 'need_frames resubmits exactly once');
  assert.strictEqual(frames.turns, 1, 'the resubmit reuses the same turn');
  assert.deepStrictEqual(releasedIds, [7]);
  assert.strictEqual(frames.releases, 1);
  assert.strictEqual(frames.speaks.length, 1);
  assert.strictEqual(frames.speaks[0], 'The note says hello.');
  const first = JSON.parse(frames.bodies[0]);
  const second = JSON.parse(frames.bodies[1]);
  assert.strictEqual(first.text, second.text);
  assert.strictEqual(first.screen_context.frames[0].data, undefined);
  assert.strictEqual(second.screen_context.frames[0].data, 'aaaa');
  assert.strictEqual(second.screen_context.frames[0].window_id, 7);

  const viaJson = await driveScreenTurn({
    mode: 'json',
    transcript,
    card: PEEK_CARD,
    responses: [
      {
        answer: 'I need a closer look.',
        spoken: 'I need a closer look.',
        screen_context_signal: 'need_frames',
        screen_context_candidates: [{ window_id: 7, app: 'Notes', title: 'Hi' }],
      },
      {
        answer: 'The note says hello.',
        spoken: 'The note says hello.',
        screen_context_signal: 'resolved',
      },
    ],
  });
  assert.strictEqual(viaJson.bodies.length, 2);
  assert.strictEqual(viaJson.turns, 1);
  assert.strictEqual(viaJson.speaks[0], 'The note says hello.');
  assert.strictEqual(JSON.parse(viaJson.bodies[1]).screen_context.frames[0].data, 'aaaa');
  pass('voice ask handles all four screen signals on SSE and the /ask fallback, one retry, one turn');
}

async function testWakeWordAloneKeepsListening() {
  const texts = ['Anya', 'what time is it', 'Anya', 'Anya'];
  let t = 0;
  const asks = [];
  const phases = [];
  const tinyWav = tinySpeakWav();
  const fetchImpl = async (url, init) => {
    const u = String(url);
    if (u.endsWith('/transcribe')) {
      const text = texts[Math.min(t, texts.length - 1)]; t += 1;
      return { ok: true, status: 200, async json() { return { text }; }, async text() { return ''; } };
    }
    if (u.endsWith('/speak')) {
      return { ok: true, status: 200, async arrayBuffer() { return tinyWav.buffer.slice(tinyWav.byteOffset, tinyWav.byteOffset + tinyWav.byteLength); }, async text() { return ''; }, async json() { return {}; } };
    }
    if (u.includes('/ask/stream')) { asks.push(JSON.parse(init.body).text); return oneChunkSse({ type: 'answer', answer: 'It is noon.', text: 'It is noon.' }); }
    return { ok: false, status: 404, async text() { return 'nope'; }, async json() { return {}; } };
  };
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-ve-follow-'));
  const engine = createVoiceEngine({
    screenTurn: hermeticScreenTurn(), userDataPath: tmp, fetchImpl,
    onEvent: (kind, data) => { if (kind === 'state') phases.push(data && data.phase); },
    createCapture: (handlers) => ({ play() { setTimeout(() => handlers.onPlaybackEnded({ ok: true }), 15); }, stopPlayback() {}, startMic() {}, stopMic() {}, destroy() {} }),
  });
  await engine.start({ serverUrl: 'http://127.0.0.1:9', token: 'tok', userDataPath: tmp });
  // 1) only the wake word: the engine must reopen capture, not drop the turn.
  await engine.processUtterance(oneSecondPcm());
  assert.strictEqual(phases[phases.length - 1], 'capturing', 'still listening for the command');
  assert.strictEqual(asks.length, 0);
  // 2) the command arrives in the follow-up capture.
  engine.finishUtterance(); // the endpointer closes the follow-up capture before it is processed
  await engine.processUtterance(oneSecondPcm());
  await until(() => asks.length >= 1, 3000, 'the command is sent');
  assert.strictEqual(asks[0], 'what time is it');
  await sleep(60);
  // 3) wake word alone twice in a row gives up after ONE follow-up (no endless loop).
  phases.length = 0;
  await engine.processUtterance(oneSecondPcm());
  assert.strictEqual(phases[phases.length - 1], 'capturing');
  engine.finishUtterance();
  await engine.processUtterance(oneSecondPcm());
  assert.notStrictEqual(phases[phases.length - 1], 'capturing', 'second empty attempt ends the turn');
  await engine.stop();
  try { fs.rmSync(tmp, { recursive: true, force: true }); } catch { /* ignore */ }
  pass('saying only the wake word keeps listening once for the command, then gives up');
}

function testFindWakeWord() {
  assert.deepStrictEqual(findWakeWord('Anya, what time is it'), { command: 'what time is it' });
  assert.deepStrictEqual(findWakeWord('okay so Anya what time is it'), { command: 'what time is it' });
  assert.deepStrictEqual(findWakeWord('on ya stop that'), { command: 'stop that' });
  assert.strictEqual(findWakeWord('what time is it'), null);
  assert.ok(speechMentionsName('Hi, I am Aanya.') && !speechMentionsName('The total is six hours.'));
  pass('wake word is found anywhere in the first words; her own name in a reply is detected');
}

/** A scripted brain for the interruption tests. */
function scriptedBrain({ transcripts, holdFirstAsk = false, unconsumed = null, injectQueued = true }) {
  const log = { asks: [], injects: [], speaks: [], stopPlayback: 0 };
  let release = null;
  const gate = holdFirstAsk ? new Promise((r) => { release = r; }) : null;
  let t = 0;
  const tinyWav = tinySpeakWav();
  const fetchImpl = async (url, init) => {
    const u = String(url);
    if (u.endsWith('/transcribe')) {
      const text = transcripts[Math.min(t, transcripts.length - 1)]; t += 1;
      return { ok: true, status: 200, async json() { return { text }; }, async text() { return ''; } };
    }
    if (u.endsWith('/conversations')) {
      return { ok: true, status: 200, async json() { return { id: 'conv-int' }; }, async text() { return ''; } };
    }
    if (u.endsWith('/ask/inject')) {
      log.injects.push(JSON.parse(init.body).text);
      return { ok: true, status: 200, async json() { return { queued: injectQueued }; }, async text() { return ''; } };
    }
    if (u.endsWith('/speak')) {
      try { log.speaks.push(JSON.parse(init.body).text); } catch { /* ignore */ }
      return { ok: true, status: 200, async arrayBuffer() { return tinyWav.buffer.slice(tinyWav.byteOffset, tinyWav.byteOffset + tinyWav.byteLength); }, async text() { return ''; }, async json() { return {}; } };
    }
    if (u.includes('/ask/stream')) {
      const q = JSON.parse(init.body).text;
      log.asks.push(q);
      if (gate && log.asks.length === 1) await gate;
      const ev = { type: 'answer', answer: `answer to ${q}` };
      if (unconsumed && log.asks.length === 1) ev.unconsumed = unconsumed;
      return oneChunkSse(ev);
    }
    return { ok: false, status: 404, async text() { return 'nope'; }, async json() { return {}; } };
  };
  return { log, fetchImpl, release: () => release && release() };
}

async function startScripted(brain, extra = {}) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-ve-int-'));
  const engine = createVoiceEngine({
    screenTurn: hermeticScreenTurn(), userDataPath: tmp, fetchImpl: brain.fetchImpl,
    micWatchdog: false,
    createCapture: (handlers) => ({
      play() { setTimeout(() => handlers.onPlaybackEnded({ ok: true }), 15); },
      stopPlayback() { brain.log.stopPlayback += 1; },
      startMic() {}, stopMic() {}, destroy() {},
    }),
    ...extra,
  });
  await engine.start({ serverUrl: 'http://127.0.0.1:9', token: 'tok', userDataPath: tmp });
  return { engine, tmp };
}

async function testFalseWakeIsDropped() {
  const brain = scriptedBrain({ transcripts: ['what time is it'] });
  const { engine, tmp } = await startScripted(brain);
  await engine.processUtterance(oneSecondPcm(), { score: 0.85, during: 'idle' });
  assert.strictEqual(brain.log.asks.length, 0, 'an unsure wake with no "aanya" in the transcript must not start a turn');
  await engine.processUtterance(oneSecondPcm(), { score: 0.97, during: 'speaking' });
  assert.strictEqual(brain.log.asks.length, 0, 'a wake during her reply needs the word in the transcript');
  await engine.processUtterance(oneSecondPcm(), { score: 0.99, during: 'idle', weak: true });
  assert.strictEqual(brain.log.asks.length, 0, 'a weak single-frame wake always needs the word in the transcript');
  await engine.processUtterance(oneSecondPcm(), { score: 0.98, during: 'idle' });
  assert.strictEqual(brain.log.asks.length, 0, 'no score is trusted without the word in the transcript');
  await engine.processUtterance(oneSecondPcm(), {});
  await until(() => brain.log.asks.length === 1, 3000, 'a direct (unscored) call still proceeds');
  await engine.stop();
  fs.rmSync(tmp, { recursive: true, force: true });
  pass('two-stage wake: a wake without "aanya" in what was said is always dropped');
}

async function testMicLoopDoesNotWaitForTheTurn() {
  const brain = scriptedBrain({ transcripts: ['Anya what is two plus two'], holdFirstAsk: true });
  const { engine, tmp } = await startScripted(brain, { maxUtteranceMs: 50 });
  const voiced = new Int16Array(480);
  for (let j = 0; j < 480; j++) {
    const tt = j / 16000;
    voiced[j] = Math.round(4000 * Math.sin(2 * Math.PI * 220 * tt) + 2500 * Math.sin(2 * Math.PI * 440 * tt)
      + 800 * Math.sin(2 * Math.PI * 880 * tt));
  }
  engine.beginUtterance(null, 0, { score: 0.99, during: 'idle' });
  for (let i = 0; i < 10; i++) await engine.handlePcm(voiced, Date.now()); // speech starts
  await sleep(80); // past the (test) utterance cap
  await engine.handlePcm(voiced, Date.now()); // closes the utterance and starts the turn
  await until(() => brain.log.asks.length === 1, 3000, 'turn asked the brain');
  assert.strictEqual(engine.activeAsks, 1, 'the brain request is still in flight');
  // The brain request is held open until release(): if the mic loop waited on
  // the turn, these calls would never return.
  for (let i = 0; i < 20; i++) await engine.handlePcm(new Int16Array(480), Date.now());
  assert.strictEqual(engine.activeAsks, 1, 'mic blocks were handled while the request was still in flight');
  brain.release();
  await until(() => brain.log.speaks.length >= 1, 3000, 'answer spoken after release');
  await engine.stop();
  fs.rmSync(tmp, { recursive: true, force: true });
  pass('the mic loop keeps handling audio live while a turn is still waiting on the brain');
}

async function testInterjectionJoinsTheRunningTurn() {
  const brain = scriptedBrain({ transcripts: ['Anya check my email', 'Anya and also the calendar'], holdFirstAsk: true });
  const { engine, tmp } = await startScripted(brain);
  const first = engine.processUtterance(oneSecondPcm(), { score: 0.99, during: 'idle' });
  await until(() => brain.log.asks.length === 1, 3000, 'first ask');
  await engine.processUtterance(oneSecondPcm(), { score: 0.99, during: 'processing' });
  assert.deepStrictEqual(brain.log.injects, ['and also the calendar'], 'the interjection went to the running turn');
  assert.strictEqual(brain.log.asks.length, 1, 'no competing second turn');
  brain.release();
  await first;
  await engine.stop();
  fs.rmSync(tmp, { recursive: true, force: true });
  pass('speaking again while she works adds to the running request instead of starting another');
}

async function testInterjectionFallsBackToNewTurn() {
  const brain = scriptedBrain({ transcripts: ['Anya check my email', 'Anya and also the calendar'], holdFirstAsk: true, injectQueued: false });
  const { engine, tmp } = await startScripted(brain);
  const first = engine.processUtterance(oneSecondPcm(), { score: 0.99, during: 'idle' });
  await until(() => brain.log.asks.length === 1, 3000, 'first ask');
  const second = engine.processUtterance(oneSecondPcm(), { score: 0.99, during: 'processing' });
  await until(() => brain.log.asks.length === 2, 3000, 'second ask when nothing could take the interjection');
  assert.strictEqual(brain.log.asks[1], 'and also the calendar');
  brain.release();
  await Promise.all([first, second]);
  await engine.stop();
  fs.rmSync(tmp, { recursive: true, force: true });
  pass('an interjection the brain could not take becomes the next turn');
}

async function testLeftoversBecomeTheNextTurn() {
  const brain = scriptedBrain({ transcripts: ['Anya check my email'], unconsumed: ['and the calendar'] });
  const { engine, tmp } = await startScripted(brain);
  await engine.processUtterance(oneSecondPcm(), { score: 0.99, during: 'idle' });
  await until(() => brain.log.asks.length === 2, 3000, 'leftover sent as the next turn');
  assert.strictEqual(brain.log.asks[1], 'and the calendar');
  await engine.stop();
  fs.rmSync(tmp, { recursive: true, force: true });
  pass('text added too late for the running turn is sent right after it, not lost');
}

async function testInterruptReleasesTheReplyImmediately() {
  const brain = scriptedBrain({ transcripts: ['Anya tell me a long story'] });
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-ve-int2-'));
  const engine = createVoiceEngine({
    screenTurn: hermeticScreenTurn(), userDataPath: tmp, fetchImpl: brain.fetchImpl, micWatchdog: false,
    // A clip that never reports "ended" by itself: only the interruption can end it.
    createCapture: () => ({ play() {}, stopPlayback() { brain.log.stopPlayback += 1; }, startMic() {}, stopMic() {}, destroy() {} }),
  });
  await engine.start({ serverUrl: 'http://127.0.0.1:9', token: 'tok', userDataPath: tmp });
  const turn = engine.processUtterance(oneSecondPcm(), { score: 0.99, during: 'idle' });
  await until(() => engine.speakingNow, 3000, 'reply playing');
  const t0 = Date.now();
  engine.interruptSpeech();
  await turn;
  assert.ok(Date.now() - t0 < 1000, `turn waited ${Date.now() - t0} ms after the interruption`);
  assert.strictEqual(brain.log.stopPlayback, 1);
  await engine.stop();
  fs.rmSync(tmp, { recursive: true, force: true });
  pass('cutting her off releases the reply at once instead of waiting out the clip');
}

async function testInterruptStopsSpeech() {
  const brain = scriptedBrain({ transcripts: ['x'] });
  const { engine, tmp } = await startScripted(brain);
  engine._setSpeaking(true);
  engine.interruptSpeech();
  assert.strictEqual(brain.log.stopPlayback, 1, 'playback was cut');
  assert.strictEqual(engine.speakingNow, false);
  await engine.stop();
  fs.rmSync(tmp, { recursive: true, force: true });
  pass('saying her name mid-reply cuts the reply');
}

async function testStopDuringStartKeepsMicClosed() {
  let captures = 0;
  const engine = createVoiceEngine({
    screenTurn: hermeticScreenTurn(),
    micWatchdog: false,
    createCapture: () => { captures += 1; return { play() {}, stopPlayback() {}, startMic() {}, stopMic() {}, destroy() {} }; },
    fetchImpl: async () => new Response('{}'),
  });
  // stop() lands while start() is still loading the wake model.
  const starting = engine.start({ serverUrl: 'http://127.0.0.1:9', token: 'tok' });
  await engine.stop();
  await starting;
  assert.strictEqual(captures, 0, 'the mic was never opened');
  assert.strictEqual(engine.status().running, false);
  pass('stop() during start(): the overtaken start never opens the mic');
}

async function testMicErrorsAreHandledPlainly() {
  let handlers = null;
  const statuses = [];
  const notices = [];
  const engine = createVoiceEngine({
    screenTurn: hermeticScreenTurn(),
    micWatchdog: false,
    onStatus: (st) => statuses.push({ ...st }),
    onEvent: (kind, data) => { if (kind === 'notice') notices.push(data.text); },
    createCapture: (h) => { handlers = h; return { play() {}, stopPlayback() {}, startMic() {}, stopMic() {}, destroy() {} }; },
    fetchImpl: async () => new Response('{}'),
  });
  const st = await engine.start({ serverUrl: 'http://127.0.0.1:9', token: 'tok' });
  if (st.state !== 'connected') throw new Error(`expected connected, got ${JSON.stringify(st)}`);

  // A playback failure (autoplay NotAllowedError) is NOT a microphone denial.
  await handlers.onError({ code: 'PLAYBACK', message: 'play() failed' });
  assert.strictEqual(engine.status().state, 'connected');
  assert.strictEqual(notices.length, 0);

  await handlers.onError({ code: 'NotAllowedError', message: 'Permission denied' });
  assert.strictEqual(engine.status().state, 'unavailable');
  const denied = statuses[statuses.length - 1];
  assert.strictEqual(denied.micDenied, true, 'the controller is told it is a permission denial');
  assert.strictEqual(notices[notices.length - 1], 'Microphone is off for aanya');

  // The capture window opens the mic again (access granted): connected.
  handlers.onReady();
  assert.strictEqual(engine.status().state, 'connected');
  await engine.stop();
  pass('mic errors: playback ≠ denial; denial is flagged; ready restores connected');
}

async function testFailureNoticesArePlain() {
  const notices = [];
  const fetchImpl = async (url) => {
    const u = String(url);
    if (u.endsWith('/transcribe')) {
      return { ok: false, status: 500, async text() { return 'Traceback (most recent call last): KeyError'; }, async json() { return {}; } };
    }
    return { ok: false, status: 404, async text() { return 'nope'; }, async json() { return {}; } };
  };
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-ve-plain-'));
  const engine = createVoiceEngine({
    screenTurn: hermeticScreenTurn(), userDataPath: tmp, fetchImpl, micWatchdog: false,
    onEvent: (kind, data) => { if (kind === 'notice') notices.push(data.text); },
    createCapture: () => ({ play() {}, stopPlayback() {}, startMic() {}, stopMic() {}, destroy() {} }),
  });
  await engine.start({ serverUrl: 'http://127.0.0.1:9', token: 'tok', userDataPath: tmp });
  await engine.processUtterance(oneSecondPcm());
  assert.ok(notices.length >= 1, 'a notice was shown');
  for (const n of notices) {
    assert.ok(!/transcribe|Traceback|\b5\d\d\b|Error/i.test(n), `plain notice: "${n}"`);
  }
  await engine.stop();
  try { fs.rmSync(tmp, { recursive: true, force: true }); } catch { /* ignore */ }
  pass('a failed transcription shows a short plain notice, details stay in the log');
}

async function testSystemVolumeIsThrottled() {
  const vol = require('../lib/system-volume');
  let runs = 0;
  vol._setRunnerForTest(async () => { runs += 1; return { system_volume: 40 + runs, volume_muted: false }; });
  try {
    // Level events fire many times a second; only the first call runs osascript.
    const first = await vol.getSystemVolume();
    for (let i = 0; i < 50; i += 1) await vol.getSystemVolume();
    assert.strictEqual(runs, 1, 'one osascript for a burst of reads');
    assert.strictEqual(first.system_volume, 41);
    // Older than the cache window: the caller gets the last reading at once,
    // one refresh runs in the background.
    vol._ageCacheForTest(vol.CACHE_MS + 1);
    const stale = await vol.getSystemVolume();
    assert.strictEqual(stale.system_volume, 41, 'stale reading returned without waiting');
    await sleep(5);
    assert.strictEqual(runs, 2, 'exactly one background refresh');
    assert.strictEqual((await vol.getSystemVolume()).system_volume, 42);
    assert.ok(vol.CACHE_MS >= 10_000, 'at most one osascript every ~10s');
  } finally {
    vol._setRunnerForTest(null);
  }
  pass('system volume: one osascript per ~10s while voice is on, never blocks an event');
}

(async () => {
  try {
    testWavHeader();
    await testStopDuringStartKeepsMicClosed();
    await testMicErrorsAreHandledPlainly();
    await testFailureNoticesArePlain();
    testStripWake();
    await testVolumeFields();
    await testNoToken();
    await testStopCleans();
    await testPhaseSequence();
    await testAckBeforeStreamCloseAndResultSpoken();
    await testSyncAnswerIsSilentAfterward();
    await testTwoWorkersOneSummaryViaWs();
    await testDoesNotSpeakOverCapture();
    await testUnspeakableCompletionNotices();
    await testSpokenPreferredAndFullAnswerPublished();
    await testSpokenNullFallsBackToFullAnswer();
    await testSummarizeSuccessSpeaksOutcome();
    await testSummarizeFailureFallsBack();
    await testSummarizeNullFallsBack();
    await testRestingListeningAfterImmediateAnswer();
    await testRestingListeningAfterCompletion();
    await testNewPhaseDuringLingerWins();
    await testDisplayPublishedAlongsideFullAnswer();
    await testScreenSignals();
    await testSnipOnWire();
    await testWakeWordAloneKeepsListening();
    testFindWakeWord();
    await testFalseWakeIsDropped();
    await testMicLoopDoesNotWaitForTheTurn();
    await testInterjectionJoinsTheRunningTurn();
    await testInterjectionFallsBackToNewTurn();
    await testLeftoversBecomeTheNextTurn();
    await testInterruptStopsSpeech();
    await testInterruptReleasesTheReplyImmediately();
    await testSystemVolumeIsThrottled();
    console.log(`\n${passed} passed`);
  } catch (err) {
    console.error('FAIL', err && err.stack ? err.stack : err);
    process.exit(1);
  }
})();
