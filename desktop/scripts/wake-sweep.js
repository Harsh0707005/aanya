#!/usr/bin/env node
'use strict';
/**
 * Sweep the wake scorer's cadence/confirm rule against real recordings.
 * Positives: every clip in positive_samples at several sub-step alignments
 * (the same word lands at a different spot relative to the scoring grid each
 * time someone speaks). Negatives: LibriSpeech speech, which must never fire.
 * Run: node desktop/scripts/wake-sweep.js
 */
const fs = require('fs');
const path = require('path');
const wake = require('../lib/wake-onnx');

const REPO = path.join(__dirname, '..', '..');
const POS = path.join(REPO, 'orchestrator', 'voice', 'wakeword_training', 'positive_samples');
const NEG = path.join(REPO, 'orchestrator', 'voice', 'wakeword_training', 'training_data', 'librispeech_negatives');

function readWav(p) {
  const b = fs.readFileSync(p);
  let off = 12;
  while (off < b.length) {
    const id = b.toString('ascii', off, off + 4);
    const sz = b.readUInt32LE(off + 4);
    if (id === 'data') return new Int16Array(b.buffer.slice(b.byteOffset + off + 8, b.byteOffset + off + 8 + sz));
    off += 8 + sz;
  }
  return new Int16Array(0);
}

async function fires(sessions, cfg, pcm, leadS, weakOut) {
  let t = 0;
  const scorer = wake.createWakeScorer({ sessions, now: () => t, ...cfg });
  const lead = new Int16Array(Math.round(leadS * 16000));
  const trail = new Int16Array(16000 * 2.5);
  const all = new Int16Array(lead.length + pcm.length + trail.length);
  all.set(lead, 0); all.set(pcm, lead.length);
  let n = 0;
  for (let i = 0; i + 480 <= all.length; i += 480) {
    t += 30;
    const r = await scorer.feed(all.subarray(i, i + 480));
    if (r && r.fired) { n += 1; if (r.weak && weakOut) weakOut.n += 1; }
  }
  return n;
}

(async () => {
  const sessions = await wake.loadSessions();
  const pos = fs.readdirSync(POS).filter((f) => f.endsWith('.wav')).sort().map((f) => readWav(path.join(POS, f)));
  const negFiles = fs.existsSync(NEG) ? fs.readdirSync(NEG).filter((f) => f.endsWith('.wav')).sort().slice(0, Number(process.env.NEG_CLIPS || 120)) : [];
  const neg = negFiles.map((f) => readWav(path.join(NEG, f)));
  const configs = [
    { name: 'old: span 0.50 s, no weak', stepSeconds: 0.25, confirmSpanSeconds: 0.5, weakSingleFrame: false },
    { name: 'default: span 0.25 s', stepSeconds: 0.25, confirmSpanSeconds: 0.25, weakSingleFrame: false },
    { name: 'span 0.25 s + weak single frames', stepSeconds: 0.25, confirmSpanSeconds: 0.25, weakSingleFrame: true },
  ];
  const aligns = [1.0, 1.03, 1.06, 1.09, 1.12, 1.15, 1.18, 1.21];
  for (const cfg of configs) {
    let hit = 0; let total = 0; let doubles = 0;
    for (const pcm of pos) {
      for (const a of aligns) {
        const n = await fires(sessions, cfg, pcm, a);
        total += 1;
        if (n >= 1) hit += 1;
        if (n > 1) doubles += 1;
      }
    }
    let falseFires = 0;
    const weakNeg = { n: 0 };
    for (const pcm of neg) falseFires += await fires(sessions, cfg, pcm, 0.5, weakNeg);
    // Room noise too: random-ish broadband noise at a few levels.
    let noiseFires = 0;
    for (const amp of [200, 600, 1500]) {
      const nz = new Int16Array(16000 * 20);
      let seed = amp;
      for (let i = 0; i < nz.length; i++) { seed = (seed * 1103515245 + 12345) & 0x7fffffff; nz[i] = ((seed / 0x7fffffff) * 2 - 1) * amp; }
      noiseFires += await fires(sessions, cfg, nz, 0);
    }
    console.log(`${cfg.name.padEnd(34)} wake rate ${(100 * hit / total).toFixed(1)}% (${hit}/${total}), double fires ${doubles}, `
      + `false fires on ${neg.length} speech clips: ${falseFires} (weak, needs transcript confirmation: ${weakNeg.n}), on 60 s of noise: ${noiseFires}`);
  }
})();
