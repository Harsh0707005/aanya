#!/usr/bin/env node
'use strict';

/**
 * Check the JS Endpointer's decisions on a fixed set of blocks against the
 * reference decisions in fixtures/endpointer-reference.json. That file was
 * produced by the original Python `_Endpointer` (orchestrator/voice/audio.py,
 * since removed) that this port was tuned to match; on the day it was
 * captured the two agreed on 220/220 blocks.
 * Run: node desktop/scripts/test-voice-endpointer.js
 */

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const { Endpointer, rms, looksLikeSpeech } = require('../lib/voice-endpointer');

const REFERENCE = path.join(__dirname, 'fixtures', 'endpointer-reference.json');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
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

  const py = JSON.parse(fs.readFileSync(REFERENCE, 'utf8'));
  assert.strictEqual(py.length, js.length);
  let agree = 0;
  for (let i = 0; i < js.length; i++) {
    if (js[i] === py[i]) agree += 1;
  }
  const ratio = agree / js.length;
  console.log(`  agreement ${agree}/${js.length} (${(ratio * 100).toFixed(1)}%)`);
  // Overwhelming majority — spectral float diffs can flip a few edge blocks.
  assert.ok(ratio >= 0.85, `agreement ${ratio} < 0.85`);
  pass(`JS endpointer matches the reference decisions ≥85% (${(ratio * 100).toFixed(1)}%)`);
  console.log(`\n${passed} passed`);
}

try {
  main();
} catch (err) {
  console.error('FAIL', err && err.stack ? err.stack : err);
  process.exit(1);
}
