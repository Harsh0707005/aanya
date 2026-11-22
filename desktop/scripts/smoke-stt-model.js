#!/usr/bin/env node
'use strict';

/**
 * Release smoke check: the packaged speech model loads in onnxruntime-node on
 * THIS platform and transcribes a known clip. Run against the model folder a
 * build produced, e.g. dist/win-unpacked/resources/stt.
 *
 *   node scripts/smoke-stt-model.js <modelDir>
 */

const fs = require('fs');
const path = require('path');
const { createMoonshine } = require('../lib/stt-moonshine');

const dir = path.resolve(process.argv[2] || path.join(__dirname, '..', 'resources', 'stt'));
const wav = fs.readFileSync(path.join(__dirname, 'fixtures', 'dictation-sample.wav'));
const start = wav.indexOf('data', 12) + 8;
const n = (wav.length - start) >> 1;
const audio = new Float32Array(n);
for (let i = 0; i < n; i++) audio[i] = wav.readInt16LE(start + 2 * i) / 32768;

(async () => {
  const model = await createMoonshine({ modelDir: dir });
  const t0 = Date.now();
  const text = await model.transcribe(audio);
  await model.dispose();
  console.log(`speech model ok on ${process.platform}/${process.arch}: "${text}" (${Date.now() - t0} ms)`);
  if (!/dentist/i.test(text)) {
    console.error('unexpected transcript: the clip says "Remind me to call the dentist tomorrow at nine."');
    process.exit(1);
  }
})().catch((err) => {
  console.error(`speech model FAILED: ${err && err.stack ? err.stack : err}`);
  process.exit(1);
});
