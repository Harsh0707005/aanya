#!/usr/bin/env node
'use strict';

/**
 * Bit-exact wake-score parity vs the Python OpenWakeWordDetector pipeline.
 * Run: node desktop/scripts/test-wake-parity.js
 *
 * Reference scores recorded from the Python implementation (tolerance 1e-5).
 * Sample WAVs live under orchestrator/voice/wakeword_training/ — when absent
 * (packaged / thin checkout) those cases are skipped, but model loading always runs.
 */

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const {
  loadSessions,
  scoreWindow,
  WINDOW_SAMPLES,
  SAMPLE_RATE,
  modelsPresent,
  wakeModelsDir,
} = require('../lib/wake-onnx');

const REPO_ROOT = path.join(__dirname, '..', '..');
const POS = path.join(REPO_ROOT, 'orchestrator', 'voice', 'wakeword_training', 'positive_samples');
const NEG = path.join(
  REPO_ROOT, 'orchestrator', 'voice', 'wakeword_training', 'training_data', 'librispeech_negatives'
);

const CASES = [
  { file: path.join(POS, 'aanya_001.wav'), expect: 0.974833 },
  { file: path.join(POS, 'aanya_005.wav'), expect: 0.973422 },
  { file: path.join(POS, 'aanya_017.wav'), expect: 0.969827 },
  { file: path.join(NEG, 'ls_00031.wav'), expect: 0.006192 },
  { file: path.join(NEG, 'ls_00743.wav'), expect: 0.005955 },
];

const TOL = 1e-5;
let passed = 0;
let skipped = 0;

function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function skip(label) {
  console.log(`SKIP  ${label}`);
  skipped += 1;
}

/** Minimal WAV reader → Int16 mono samples (any rate; we resample). */
function readWavPcm16(filePath) {
  const buf = fs.readFileSync(filePath);
  if (buf.toString('ascii', 0, 4) !== 'RIFF' || buf.toString('ascii', 8, 12) !== 'WAVE') {
    throw new Error(`not a WAV: ${filePath}`);
  }
  let offset = 12;
  let fmt = null;
  let data = null;
  while (offset + 8 <= buf.length) {
    const id = buf.toString('ascii', offset, offset + 4);
    const size = buf.readUInt32LE(offset + 4);
    const start = offset + 8;
    if (id === 'fmt ') {
      fmt = {
        audioFormat: buf.readUInt16LE(start),
        channels: buf.readUInt16LE(start + 2),
        sampleRate: buf.readUInt32LE(start + 4),
        bitsPerSample: buf.readUInt16LE(start + 14),
      };
    } else if (id === 'data') {
      data = buf.subarray(start, start + size);
    }
    offset = start + size + (size % 2); // word-align
  }
  if (!fmt || !data) throw new Error(`incomplete WAV: ${filePath}`);
  if (fmt.audioFormat !== 1) throw new Error(`unsupported format ${fmt.audioFormat}`);
  if (fmt.bitsPerSample !== 16) throw new Error(`need 16-bit PCM, got ${fmt.bitsPerSample}`);

  const samples = new Int16Array(data.buffer, data.byteOffset, Math.floor(data.byteLength / 2));
  // Downmix if stereo
  let mono;
  if (fmt.channels === 1) {
    mono = samples;
  } else {
    const frames = Math.floor(samples.length / fmt.channels);
    mono = new Int16Array(frames);
    for (let i = 0; i < frames; i++) {
      let sum = 0;
      for (let c = 0; c < fmt.channels; c++) sum += samples[i * fmt.channels + c];
      mono[i] = Math.round(sum / fmt.channels);
    }
  }
  // Resample to 16 kHz if needed (linear)
  if (fmt.sampleRate === SAMPLE_RATE) return mono;
  const ratio = fmt.sampleRate / SAMPLE_RATE;
  const outLen = Math.floor(mono.length / ratio);
  const out = new Int16Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const src = i * ratio;
    const i0 = Math.floor(src);
    const i1 = Math.min(i0 + 1, mono.length - 1);
    const t = src - i0;
    out[i] = Math.round(mono[i0] * (1 - t) + mono[i1] * t);
  }
  return out;
}

/** Left-pad with silence so audio sits at the END of the 3s window. */
function leftPadWindow(samples) {
  const window = new Int16Array(WINDOW_SAMPLES);
  if (samples.length >= WINDOW_SAMPLES) {
    window.set(samples.subarray(samples.length - WINDOW_SAMPLES));
  } else {
    window.set(samples, WINDOW_SAMPLES - samples.length);
  }
  return window;
}

(async () => {
  try {
    const dir = wakeModelsDir();
    assert.ok(modelsPresent(dir), `models missing under ${dir}`);
    pass(`models present under ${dir}`);

    const sessions = await loadSessions({ modelsDir: dir });
    pass('onnx sessions loaded (mel + emb + wake)');

    let anyCase = false;
    for (const c of CASES) {
      if (!fs.existsSync(c.file)) {
        skip(`${path.basename(c.file)} (sample absent)`);
        continue;
      }
      anyCase = true;
      const pcm = readWavPcm16(c.file);
      const window = leftPadWindow(pcm);
      const score = await scoreWindow(sessions, window);
      const delta = Math.abs(score - c.expect);
      console.log(
        `  ${path.basename(c.file)}  expect=${c.expect.toFixed(6)}  got=${score.toFixed(6)}  delta=${delta.toExponential(2)}`
      );
      assert.ok(
        delta <= TOL,
        `${path.basename(c.file)}: delta ${delta} > ${TOL} (got ${score}, expect ${c.expect})`
      );
      pass(`${path.basename(c.file)} Δ≤${TOL}`);
    }

    if (!anyCase) {
      skip('no wakeword_training samples in this checkout — model load still verified');
    }

    console.log(`\n${passed} passed, ${skipped} skipped`);
  } catch (err) {
    console.error('FAIL', err && err.stack ? err.stack : err);
    process.exit(1);
  }
})();
