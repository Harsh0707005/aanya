#!/usr/bin/env node
'use strict';

/**
 * Compare JS Endpointer decisions against Python `_Endpointer` on the same blocks.
 * Run: node desktop/scripts/test-voice-endpointer.js
 * Skips cleanly when .venv is missing.
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawnSync } = require('child_process');
const { Endpointer, rms, looksLikeSpeech } = require('../lib/voice-endpointer');

const REPO_ROOT = path.join(__dirname, '..', '..');
const VENV_PY = path.join(REPO_ROOT, '.venv', 'bin', 'python');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function skip(label) {
  console.log(`SKIP  ${label}`);
}

/** Synthetic speech-ish + silence blocks (deterministic). */
function makeBlocks() {
  const blocks = [];
  // 40 blocks of low noise
  for (let i = 0; i < 40; i++) {
    const b = new Int16Array(480);
    for (let j = 0; j < 480; j++) b[j] = ((j * 17 + i * 3) % 40) - 20;
    blocks.push(b);
  }
  // 60 blocks of louder harmonic-ish content (approx voice band)
  for (let i = 0; i < 60; i++) {
    const b = new Int16Array(480);
    for (let j = 0; j < 480; j++) {
      const t = j / 16000;
      b[j] = Math.round(
        4000 * Math.sin(2 * Math.PI * 220 * t)
        + 2500 * Math.sin(2 * Math.PI * 440 * t)
        + 800 * Math.sin(2 * Math.PI * 880 * t)
      );
    }
    blocks.push(b);
  }
  // 120 blocks of silence → should STOP
  for (let i = 0; i < 120; i++) {
    const b = new Int16Array(480);
    for (let j = 0; j < 480; j++) b[j] = ((j + i) % 5) - 2;
    blocks.push(b);
  }
  return blocks;
}

function runJs(blocks, speakerLevel) {
  const ep = new Endpointer(30, speakerLevel);
  const decisions = [];
  for (const b of blocks) {
    decisions.push(ep.feed(b, rms(b)));
  }
  return decisions;
}

function runPython(blocks, speakerLevel) {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-ep-'));
  const binPath = path.join(tmp, 'blocks.bin');
  const metaPath = path.join(tmp, 'meta.json');
  const outPath = path.join(tmp, 'out.json');
  // Concatenate Int16 blocks
  const all = Buffer.alloc(blocks.length * 480 * 2);
  for (let i = 0; i < blocks.length; i++) {
    Buffer.from(blocks[i].buffer, blocks[i].byteOffset, blocks[i].byteLength)
      .copy(all, i * 480 * 2);
  }
  fs.writeFileSync(binPath, all);
  fs.writeFileSync(metaPath, JSON.stringify({
    n_blocks: blocks.length,
    block_samples: 480,
    speaker_level: speakerLevel,
  }));

  const script = `
import json, sys, numpy as np
from pathlib import Path
sys.path.insert(0, ${JSON.stringify(REPO_ROOT)})
from orchestrator.voice.audio import _Endpointer, _rms

meta = json.loads(Path(${JSON.stringify(metaPath)}).read_text())
raw = np.fromfile(${JSON.stringify(binPath)}, dtype=np.int16)
n = meta["n_blocks"]
bs = meta["block_samples"]
ep = _Endpointer(30, speaker_level=float(meta["speaker_level"]))
out = []
for i in range(n):
    block = raw[i*bs:(i+1)*bs]
    out.append(ep.feed(block, _rms(block)))
Path(${JSON.stringify(outPath)}).write_text(json.dumps(out))
`;
  const r = spawnSync(VENV_PY, ['-c', script], {
    encoding: 'utf8',
    timeout: 60000,
    env: { ...process.env, PYTHONPATH: REPO_ROOT },
  });
  if (r.status !== 0) {
    throw new Error(`python endpointer failed: ${r.stderr || r.stdout}`);
  }
  return JSON.parse(fs.readFileSync(outPath, 'utf8'));
}

function main() {
  // Unit: looksLikeSpeech rejects silence / accepts harmonic
  const silence = new Int16Array(480);
  assert.strictEqual(looksLikeSpeech(silence), false);
  const harmonic = new Int16Array(480);
  for (let j = 0; j < 480; j++) {
    const t = j / 16000;
    harmonic[j] = Math.round(5000 * Math.sin(2 * Math.PI * 300 * t));
  }
  // May or may not pass flatness depending on purity — just ensure it runs.
  const _ = looksLikeSpeech(harmonic);
  void _;
  pass('looksLikeSpeech runs on silence + harmonic');

  const blocks = makeBlocks();
  const js = runJs(blocks, 2000);
  assert.ok(js.includes('keep') || js.includes('stop') || js.includes('waiting'));
  pass(`JS endpointer produced ${js.length} decisions`);

  if (!fs.existsSync(VENV_PY)) {
    skip('.venv missing — Python parity not run');
    console.log(`\n${passed} passed`);
    return;
  }

  const py = runPython(blocks, 2000);
  assert.strictEqual(py.length, js.length);
  let agree = 0;
  for (let i = 0; i < js.length; i++) {
    if (js[i] === py[i]) agree += 1;
  }
  const ratio = agree / js.length;
  console.log(`  agreement ${agree}/${js.length} (${(ratio * 100).toFixed(1)}%)`);
  // Overwhelming majority — spectral float diffs can flip a few edge blocks.
  assert.ok(ratio >= 0.85, `agreement ${ratio} < 0.85`);
  pass(`JS↔Python endpointer agreement ≥85% (${(ratio * 100).toFixed(1)}%)`);
  console.log(`\n${passed} passed`);
}

try {
  main();
} catch (err) {
  console.error('FAIL', err && err.stack ? err.stack : err);
  process.exit(1);
}
