#!/usr/bin/env node
'use strict';

// Dictation session logic with stand-in engines: no microphone, model or
// helper needed. The real engines are exercised by
// scripts/verify-dictation-electron.js.

const assert = require('assert');
const { EventEmitter } = require('events');
const {
  createDictation, createOnnxEngine, createAppleEngine, createAppleHelperLocator, createModelLoader,
  wavFromInt16, toInt16, SAMPLE_RATE,
} = require('../lib/dictation');
const { buildDetokenizer, modelPresent } = require('../lib/stt-moonshine');

let passed = 0;
const tests = [];
const test = (name, fn) => tests.push([name, fn]);

function tone(seconds, amp = 6000) {
  const n = Math.round(seconds * SAMPLE_RATE);
  const a = new Int16Array(n);
  for (let i = 0; i < n; i++) a[i] = Math.round(amp * Math.sin((2 * Math.PI * 220 * i) / SAMPLE_RATE));
  return a;
}
const silence = (seconds) => new Int16Array(Math.round(seconds * SAMPLE_RATE));

/** A child process stand-in that speaks the helper's line protocol. */
function fakeHelper(script) {
  return function spawn() {
    const p = new EventEmitter();
    p.stdout = new EventEmitter();
    p.stdin = new EventEmitter();
    p.fed = 0;
    p.stdin.write = (buf) => { p.fed += buf.length; script.onAudio && script.onAudio(p, buf); return true; };
    p.stdin.end = () => { script.onEnd && script.onEnd(p); };
    p.kill = () => { p.killed = true; };
    p.say = (obj) => p.stdout.emit('data', Buffer.from(`${JSON.stringify(obj)}\n`));
    setImmediate(() => script.onStart && script.onStart(p));
    spawn.last = p;
    return p;
  };
}

test('apple: live partials, then the final text; no server call', async () => {
  let server = 0;
  const spawn = fakeHelper({
    onStart: (p) => p.say({ ready: true }),
    onAudio: (p) => p.say({ partial: `heard ${p.fed}` }),
    onEnd: (p) => { p.say({ final: 'book the flight for Friday' }); p.emit('exit', 0); },
  });
  const d = createDictation({ platform: 'darwin', locateAppleHelper: () => '/x/aanya_dictate', spawn, transcribeServer: async () => { server++; return 'S'; } });
  const partials = [];
  const info = await d.start({ onPartial: (t) => partials.push(t) });
  assert.strictEqual(info.engine, 'apple');
  d.feed(tone(1));
  d.feed(tone(1));
  const res = await d.stop();
  assert.deepStrictEqual([res.text, res.source, res.fellBack], ['book the flight for Friday', 'apple', false]);
  assert.ok(partials.length >= 2 && partials[0].startsWith('heard'));
  assert.strictEqual(server, 0);
  assert.strictEqual(spawn.last.fed, 2 * SAMPLE_RATE * 2, 'every sample reached the helper');
});

test('apple helper dies: the SAME recording goes to the server', async () => {
  let got = null;
  const spawn = fakeHelper({ onStart: (p) => p.emit('exit', 1) });
  const d = createDictation({ platform: 'darwin', locateAppleHelper: () => '/x/h', spawn, transcribeServer: async (wav) => { got = wav; return 'from the server'; } });
  await d.start();
  d.feed(tone(2));
  d.feed(tone(1));
  const res = await d.stop();
  assert.deepStrictEqual([res.text, res.source, res.fellBack], ['from the server', 'server', true]);
  assert.strictEqual(got.length, 44 + 3 * SAMPLE_RATE * 2, 'the whole recording, as one WAV');
  assert.strictEqual(got.toString('ascii', 0, 4), 'RIFF');
  assert.strictEqual(got.readUInt32LE(24), SAMPLE_RATE);
});

test('apple reports an error line mid-way: server fallback', async () => {
  const spawn = fakeHelper({ onStart: (p) => p.say({ error: 'needs macOS 26 or later' }) });
  const d = createDictation({ platform: 'darwin', locateAppleHelper: () => '/x/h', spawn, transcribeServer: async () => 'server text' });
  await d.start();
  await new Promise((r) => setImmediate(r));
  d.feed(tone(1));
  const res = await d.stop();
  assert.deepStrictEqual([res.text, res.source, res.fellBack], ['server text', 'server', true]);
});

test('no local engine at all: straight to the server, not counted as a fallback', async () => {
  const d = createDictation({ platform: 'win32', loadModel: async () => null, transcribeServer: async () => 'cloud' });
  const info = await d.start();
  assert.strictEqual(info.engine, 'server');
  d.feed(tone(1));
  const res = await d.stop();
  assert.deepStrictEqual([res.text, res.source, res.fellBack], ['cloud', 'server', false]);
});

test('a model that fails to load falls through to the server', async () => {
  const d = createDictation({ platform: 'win32', loadModel: async () => { throw new Error('bad dll'); }, transcribeServer: async () => 'cloud' });
  assert.strictEqual((await d.start()).engine, 'server');
  d.feed(tone(1));
  assert.strictEqual((await d.stop()).text, 'cloud');
});

test('silence never reaches the server', async () => {
  let server = 0;
  const d = createDictation({ platform: 'win32', loadModel: async () => ({ transcribe: async () => '' }), transcribeServer: async () => { server++; return 'x'; } });
  await d.start();
  d.feed(silence(3));
  const res = await d.stop();
  assert.strictEqual(res.text, '');
  assert.strictEqual(server, 0);
});

test('local hears nothing in audio that has a voice: server gets it', async () => {
  const d = createDictation({ platform: 'win32', loadModel: async () => ({ transcribe: async () => '' }), transcribeServer: async () => 'the server heard it' });
  await d.start();
  d.feed(tone(2));
  const res = await d.stop();
  assert.deepStrictEqual([res.text, res.source, res.fellBack], ['the server heard it', 'server', true]);
});

test('both fail: what was already heard is kept, with the error', async () => {
  let n = 0;
  const model = { transcribe: async () => { n++; if (n > 1) throw new Error('ort blew up'); return 'first words'; } };
  const d = createDictation({ platform: 'win32', loadModel: async () => model, transcribeServer: async () => { throw new Error('offline'); } });
  await d.start();
  // Reach in the way the timer would.
  d.feed(tone(1));
  await new Promise((r) => setTimeout(r, 900));
  d.feed(tone(1));
  await new Promise((r) => setTimeout(r, 900));
  const res = await d.stop();
  assert.strictEqual(res.text, 'first words');
  assert.ok(/offline/.test(res.error));
});

test('audio fed before the engine is ready is not lost', async () => {
  let release;
  const gate = new Promise((r) => { release = r; });
  let heard = 0;
  const model = { transcribe: async (f) => { heard = f.length; return 'ok'; } };
  const d = createDictation({ platform: 'win32', loadModel: async () => { await gate; return model; }, transcribeServer: async () => '' });
  const starting = d.start();
  d.feed(tone(1));
  d.feed(tone(1));
  release();
  await starting;
  const res = await d.stop();
  assert.strictEqual(res.text, 'ok');
  assert.strictEqual(heard, 2 * SAMPLE_RATE);
});

test('the recording stops growing at its limit and says so once', async () => {
  let limits = 0;
  const d = createDictation({ platform: 'win32', loadModel: async () => null, transcribeServer: async (wav) => `${wav.length}` });
  await d.start({ onLimit: () => limits++ });
  const minute = tone(60, 4000);
  for (let i = 0; i < 12; i++) d.feed(minute);
  assert.strictEqual(limits, 1);
  const res = await d.stop();
  assert.strictEqual(Number(res.text), 44 + 10 * 60 * SAMPLE_RATE * 2);
});

test('onnx: a phrase is closed at a pause and its text stops changing', async () => {
  const calls = [];
  const model = { transcribe: async (f) => { calls.push(f.length); return `p${calls.length}(${(f.length / SAMPLE_RATE).toFixed(0)}s)`; } };
  const partials = [];
  const e = createOnnxEngine({ model, onPartial: (t) => partials.push(t), setTimer: () => 0, clearTimer: () => {} });
  e.feed(tone(3));
  await e.step();
  assert.strictEqual(partials[partials.length - 1], 'p1(3s)');
  await e.step();
  assert.strictEqual(calls.length, 1, 'nothing new: no second transcription');
  e.feed(tone(5));
  e.feed(silence(0.6)); // 8.6 s with a trailing pause: close the phrase
  await e.step();
  assert.strictEqual(partials[partials.length - 1], 'p2(9s)');
  e.feed(tone(2));
  await e.step();
  assert.strictEqual(partials[partials.length - 1], 'p2(9s) p3(2s)', 'the closed phrase is kept, the new one starts short');
  assert.strictEqual(await e.finish(), 'p2(9s) p4(2s)');
});

test('onnx: a long unbroken phrase is cut at its quietest point', async () => {
  const lens = [];
  const model = { transcribe: async (f) => { lens.push(f.length); return 'x'; } };
  const e = createOnnxEngine({ model, onPartial: () => {}, setTimer: () => 0, clearTimer: () => {} });
  e.feed(tone(19));
  e.feed(silence(0.3));
  e.feed(tone(3)); // 22.3 s, no pause at the end
  await e.step();
  assert.ok(Math.abs(lens[0] / SAMPLE_RATE - 19.3) < 0.2, `cut near the quiet spot, got ${lens[0] / SAMPLE_RATE}`);
  e.feed(tone(1));
  await e.step();
  assert.ok(lens[1] / SAMPLE_RATE < 5, 'the remainder carries on as a new, short phrase');
});

test('helper locator: shipped binary, else the built one, else a background build', () => {
  const spawned = [];
  const spawn = (cmd, args) => { spawned.push([cmd, ...args]); return new EventEmitter(); };
  const has = (set) => (p) => set.has(p);
  let locate = createAppleHelperLocator({ resourcesPath: '/R', sourceDir: '/src', spawn, home: '/h', exists: has(new Set(['/R/dictate/aanya_dictate'])) });
  assert.strictEqual(locate(), '/R/dictate/aanya_dictate');
  locate = createAppleHelperLocator({ resourcesPath: '/R', sourceDir: '/src', spawn, home: '/h', exists: has(new Set(['/h/.aanya/bin/aanya_dictate'])) });
  assert.strictEqual(locate(), '/h/.aanya/bin/aanya_dictate');
  locate = createAppleHelperLocator({ resourcesPath: '', sourceDir: '/src', spawn, home: '/h', exists: has(new Set(['/src/build.sh'])) });
  assert.strictEqual(locate(), null);
  assert.strictEqual(locate(), null);
  assert.deepStrictEqual(spawned, [['sh', '/src/build.sh', '/h/.aanya/bin/aanya_dictate']], 'one build, in the background');
  assert.strictEqual(spawned.length, 1);
});

test('model loader: absent model is null, a present one is created once', async () => {
  let made = 0;
  const load = createModelLoader({ modelDir: '/m', present: (d) => d === '/m', create: async () => { made++; return { transcribe: async () => '' }; } });
  const a = await load();
  const b = await load();
  assert.strictEqual(a, b);
  assert.strictEqual(made, 1);
  assert.strictEqual(await createModelLoader({ modelDir: '/none', present: () => false, create: async () => ({}) })(), null);
  assert.strictEqual(modelPresent('/definitely/not/here'), false);
});

test('pcm helpers: odd byte counts, ArrayBuffers and WAV framing', () => {
  assert.strictEqual(toInt16(Buffer.from([1, 0, 2, 0, 9])).length, 2);
  assert.strictEqual(toInt16(new Int16Array([1, 2, 3]).buffer).length, 3);
  const wav = wavFromInt16([new Int16Array([1, -1]), new Int16Array([5])], 3);
  assert.strictEqual(wav.length, 44 + 6);
  assert.strictEqual(wav.readInt16LE(44 + 2), -1);
  assert.strictEqual(wav.readUInt32LE(40), 6);
});

test('detokenizer: word pieces, raw bytes and specials', () => {
  const detok = buildDetokenizer({
    model: { vocab: { '<unk>': 0, '<s>': 1, '</s>': 2, '▁Hey': 3, ',': 4, '▁caf': 5, '<0xC3>': 6, '<0xA9>': 7, '▁there': 8 } },
    added_tokens: [{ id: 1, content: '<s>', special: true }, { id: 2, content: '</s>', special: true }],
  });
  assert.strictEqual(detok([1, 3, 4, 5, 6, 7, 8, 2]), 'Hey, café there');
});

(async () => {
  for (const [name, fn] of tests) {
    try {
      await fn();
      passed++;
      console.log(`PASS  ${name}`);
    } catch (err) {
      console.log(`FAIL  ${name}\n      ${err && err.stack ? err.stack.split('\n').slice(0, 4).join('\n      ') : err}`);
      process.exitCode = 1;
    }
  }
  console.log(`\n${passed}/${tests.length} passed`);
})();
