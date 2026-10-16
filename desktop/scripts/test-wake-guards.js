#!/usr/bin/env node
'use strict';

/**
 * Wake-scorer guards: one fire per utterance, time-separated confirmation,
 * refractory, adaptive energy floor.
 * Run: node desktop/scripts/test-wake-guards.js
 *
 * Models and sample WAVs are optional — absent fixtures SKIP, they do not fail.
 */

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const wake = require('../lib/wake-onnx');

const {
  SAMPLE_RATE,
  LEAD_IN_SAMPLES,
  SUSTAIN_THRESHOLD,
  loadSessions,
  modelsPresent,
  wakeModelsDir,
  createWakeScorer,
  peakEnergy,
  MIN_PEAK_RMS,
  CONSECUTIVE_HITS,
} = wake;

const REPO_ROOT = path.join(__dirname, '..', '..');
const POS = path.join(REPO_ROOT, 'orchestrator', 'voice', 'wakeword_training', 'positive_samples');
const NEG = path.join(
  REPO_ROOT, 'orchestrator', 'voice', 'wakeword_training', 'training_data', 'librispeech_negatives'
);

const BLOCK = 480; // 30 ms, same as the live capture path
const REFRACTORY_MS = wake.REFRACTORY_MS || 1500;

let passed = 0;
let skipped = 0;
let failed = 0;

function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function skip(label) {
  console.log(`SKIP  ${label}`);
  skipped += 1;
}

function fail(label, err) {
  failed += 1;
  const msg = err && err.message ? err.message : String(err);
  console.log(`FAIL  ${label}\n      ${msg}`);
}

async function check(label, fn) {
  try {
    await fn();
    pass(label);
  } catch (err) {
    fail(label, err);
  }
}

/** Minimal WAV reader → Int16 mono 16 kHz (same as test-wake-parity.js). */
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
    offset = start + size + (size % 2);
  }
  if (!fmt || !data) throw new Error(`incomplete WAV: ${filePath}`);
  if (fmt.audioFormat !== 1) throw new Error(`unsupported format ${fmt.audioFormat}`);
  if (fmt.bitsPerSample !== 16) throw new Error(`need 16-bit PCM, got ${fmt.bitsPerSample}`);

  const samples = new Int16Array(data.buffer, data.byteOffset, Math.floor(data.byteLength / 2));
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

function silence(samples) {
  return new Int16Array(samples);
}

function concat(parts) {
  let n = 0;
  for (const p of parts) n += p.length;
  const out = new Int16Array(n);
  let o = 0;
  for (const p of parts) {
    out.set(p, o);
    o += p.length;
  }
  return out;
}

function scaleToPeak(pcm, targetPeak) {
  const current = peakEnergy(pcm);
  if (!(current > 0)) throw new Error('clip has no energy to scale');
  const k = targetPeak / current;
  const out = new Int16Array(pcm.length);
  for (let i = 0; i < pcm.length; i++) {
    let v = Math.round(pcm[i] * k);
    if (v > 32767) v = 32767;
    if (v < -32768) v = -32768;
    out[i] = v;
  }
  return out;
}

/** Seeded Gaussian so the ambient-floor case is deterministic. */
function makeNoise(samples, rms, seed) {
  let a = seed >>> 0;
  function rnd() {
    a = (a + 0x6D2B79F5) >>> 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  }
  const out = new Int16Array(samples);
  for (let i = 0; i < samples; i++) {
    const u = rnd() || 1e-9;
    const v = rnd();
    const g = Math.sqrt(-2 * Math.log(u)) * Math.cos(2 * Math.PI * v);
    let x = Math.round(g * rms);
    if (x > 32767) x = 32767;
    if (x < -32768) x = -32768;
    out[i] = x;
  }
  return out;
}

function clock(start) {
  let t = start;
  return {
    now() { return t; },
    advance(ms) { t += ms; },
    get() { return t; },
  };
}

/**
 * Stream lead + pcm + trail through scorer in 480-sample blocks.
 * Records the buffer's peak at the instant of the first fire (before later
 * steps slide new audio in).
 */
async function stream(scorer, pcm, opts = {}) {
  const lead = opts.lead == null ? 1.0 : opts.lead;
  const trail = opts.trail == null ? 2.5 : opts.trail;
  const audio = concat([
    silence(Math.round(lead * SAMPLE_RATE)),
    pcm,
    silence(Math.round(trail * SAMPLE_RATE)),
  ]);
  const fires = [];
  let bufferPeakAtFire = null;
  let highReject = null;
  let skipped = 0; // passes left out because the window was under the floor
  for (let i = 0; i + BLOCK <= audio.length; i += BLOCK) {
    const r = await scorer.feed(audio.subarray(i, i + BLOCK));
    if (!r) continue;
    if (r.skipped) skipped += 1;
    if (r.fired) {
      fires.push(r);
      if (bufferPeakAtFire === null && scorer.buffer) {
        bufferPeakAtFire = peakEnergy(scorer.buffer);
      }
    } else if (
      r.score >= 0.8 && r.peak > 0 && highReject === null
      && typeof scorer.minPeak === 'number'
    ) {
      // peak > 0 distinguishes an energy-floor rejection from the
      // span-not-yet-met return, which reports peak 0.
      highReject = { score: r.score, peak: r.peak, floor: scorer.minPeak };
    }
  }
  return { fires, bufferPeakAtFire, highReject, skipped };
}

function posFile(name) {
  return path.join(POS, name);
}

(async () => {
  const dir = wakeModelsDir();
  if (!modelsPresent(dir)) {
    skip(`models missing under ${dir}`);
    console.log(`\n${passed} passed, ${skipped} skipped`);
    return;
  }
  if (!fs.existsSync(POS) || !fs.existsSync(posFile('aanya_001.wav'))) {
    skip('positive wake samples absent');
    console.log(`\n${passed} passed, ${skipped} skipped`);
    return;
  }

  const overlap = (3.0 - 0.25) / 3.0;
  console.log(
    `two-frame overlap (3.0-0.25)/3.0 = ${overlap.toFixed(6)} (${(overlap * 100).toFixed(2)}%)`
  );
  console.log(
    `CONFIRM_SPAN_SECONDS=${wake.CONFIRM_SPAN_SECONDS} `
    + `REFRACTORY_SECONDS=${wake.REFRACTORY_SECONDS} `
    + `MIN_PEAK_RMS=${MIN_PEAK_RMS} CONSECUTIVE_HITS=${CONSECUTIVE_HITS}`
  );

  const sessions = await loadSessions({ modelsDir: dir });
  try {
    const pcm001 = readWavPcm16(posFile('aanya_001.wav'));

    // --- 1 + 2: one utterance, one fire, window cleared so it cannot re-score ---
    const ck1 = clock(1_000_000);
    const scorer1 = createWakeScorer({ sessions, now: ck1.now });
    const once = await stream(scorer1, pcm001);
    console.log(
      `  aanya_001 fires=${once.fires.length} `
      + `peak=${once.fires[0] ? Math.round(once.fires[0].peak) : 'n/a'} `
      + `bufferPeakAtFire=${once.bufferPeakAtFire == null ? 'n/a' : Math.round(once.bufferPeakAtFire)} `
      + `leadInBytes=${once.fires[0] && once.fires[0].leadIn ? once.fires[0].leadIn.length : 0}`
    );
    await check('one utterance fires exactly once', async () => {
      assert.strictEqual(once.fires.length, 1, `expected 1 fire, got ${once.fires.length}`);
      assert.ok(once.fires[0].leadIn, 'leadIn missing');
      assert.strictEqual(
        once.fires[0].leadIn.length,
        LEAD_IN_SAMPLES * 2,
        `leadIn should be the 2.0s tail (${LEAD_IN_SAMPLES * 2} bytes)`
      );
      // The copy must outlive the buffer clear.
      const snapshot = Buffer.from(once.fires[0].leadIn);
      scorer1.zeroBuffer();
      assert.ok(snapshot.equals(once.fires[0].leadIn), 'leadIn was aliased to the live buffer');
      let nonzero = false;
      for (let i = 0; i < snapshot.length; i += 2) {
        if (snapshot.readInt16LE(i) !== 0) { nonzero = true; break; }
      }
      assert.ok(nonzero, 'leadIn is all zeros — the tail was copied after the clear');
    });
    await check('same window cannot re-fire (buffer cleared at the fire)', async () => {
      assert.strictEqual(once.fires.length, 1, `second fire while the utterance was still in the stream (${once.fires.length})`);
      assert.strictEqual(
        once.bufferPeakAtFire,
        0,
        `wake window still in the buffer after fire (peak ${once.bufferPeakAtFire}) — the next step can score it again`
      );
    });

    // --- 3: refractory, injected clock ---
    await check('refractory blocks an immediate replay, then allows one', async () => {
      const ck = clock(5_000_000);
      const scorer = createWakeScorer({ sessions, now: ck.now });
      const first = await stream(scorer, pcm001);
      assert.strictEqual(first.fires.length, 1, `setup fire count ${first.fires.length}`);
      assert.strictEqual(typeof scorer.lastFireAt, 'number', 'lastFireAt not exposed');
      const firedAt = scorer.lastFireAt;
      const during = await stream(scorer, pcm001);
      console.log(`  during refractory fires=${during.fires.length} (clock +0)`);
      assert.strictEqual(during.fires.length, 0, `fired ${during.fires.length} times inside the refractory window`);
      assert.strictEqual(scorer.lastFireAt, firedAt, 'zeroing/streaming cleared lastFireAt');
      ck.advance(REFRACTORY_MS + 1);
      // Drop audio pushed during the suppressed replay. lastFireAt must survive.
      scorer.zeroBuffer();
      assert.strictEqual(scorer.lastFireAt, firedAt, 'zeroBuffer cleared the refractory stamp');
      const after = await stream(scorer, pcm001);
      console.log(`  after refractory fires=${after.fires.length} (clock +${REFRACTORY_MS + 1}ms)`);
      assert.strictEqual(after.fires.length, 1, `expected a fire once the refractory elapsed, got ${after.fires.length}`);
    });

    // --- 4: genuine wakes still fire (10 distinct clips) ---
    await check('genuine aanya at normal volume still fires (10/10)', async () => {
      const names = [];
      for (let i = 1; i <= 10; i++) names.push(`aanya_${String(i).padStart(3, '0')}.wav`);
      for (const n of names) {
        if (!fs.existsSync(posFile(n))) throw new Error(`missing ${n}`);
      }
      const ck = clock(0);
      const scorer = createWakeScorer({ sessions, now: ck.now });
      const counts = [];
      for (const n of names) {
        ck.advance(REFRACTORY_MS + 1);
        scorer.zeroBuffer();
        const r = await stream(scorer, readWavPcm16(posFile(n)));
        counts.push(r.fires.length);
      }
      console.log(`  fire counts ${names.map((n, i) => n.replace('aanya_', '').replace('.wav', '') + ':' + counts[i]).join(' ')}`);
      const missed = names.filter((_, i) => counts[i] < 1);
      assert.deepStrictEqual(missed, [], `did not fire: ${missed.join(', ')}`);
    });

    // --- 5: soft-but-deliberate, quiet room, peak ~600 (just above 500) ---
    await check('soft-but-deliberate voice still fires in a quiet room', async () => {
      const raw = readWavPcm16(posFile('aanya_025.wav'));
      const soft = scaleToPeak(raw, 600);
      const ck = clock(0);
      const scorer = createWakeScorer({ sessions, now: ck.now });
      assert.strictEqual(scorer.minPeak, MIN_PEAK_RMS, `cold floor ${scorer.minPeak}, expected the absolute ${MIN_PEAK_RMS}`);
      const r = await stream(scorer, soft);
      const peak = r.fires[0] ? Math.round(r.fires[0].peak) : 0;
      console.log(`  soft fires=${r.fires.length} peak=${peak} floor=${scorer.minPeak}`);
      assert.strictEqual(r.fires.length, 1, `soft clip fires=${r.fires.length}`);
      assert.ok(peak >= MIN_PEAK_RMS, `peak ${peak} below the absolute floor`);
      assert.ok(peak < 1000, `peak ${peak} is not the soft case`);
    });

    // --- 6: librispeech negatives ---
    await check('librispeech speech does not fire', async () => {
      if (!fs.existsSync(NEG)) {
        skip('librispeech negatives absent');
        return;
      }
      const want = ['ls_00001.wav', 'ls_00016.wav', 'ls_00033.wav', 'ls_00035.wav', 'ls_00036.wav', 'ls_00045.wav'];
      const files = want.filter((n) => fs.existsSync(path.join(NEG, n)));
      if (files.length < 4) {
        skip(`only ${files.length} negative clips present`);
        return;
      }
      const ck = clock(0);
      const scorer = createWakeScorer({ sessions, now: ck.now });
      let total = 0;
      for (const n of files) {
        ck.advance(REFRACTORY_MS + 1);
        scorer.zeroBuffer();
        const r = await stream(scorer, readWavPcm16(path.join(NEG, n)), { lead: 0.25, trail: 0.5 });
        total += r.fires.length;
        if (r.fires.length) console.log(`  NEG FIRE ${n} x${r.fires.length}`);
      }
      console.log(`  negatives ${files.length} clips, fires=${total}`);
      assert.strictEqual(total, 0, `${total} false fires`);
    });

    // --- 7: adaptive floor ---
    await check('adaptive floor rises, still passes a normal voice, rejects sub-floor, then falls', async () => {
      const ck = clock(0);
      const scorer = createWakeScorer({ sessions, now: ck.now });
      assert.strictEqual(scorer.minPeak, MIN_PEAK_RMS, `cold minPeak ${scorer.minPeak}`);
      assert.ok(Math.abs(scorer.ambient - MIN_PEAK_RMS / wake.AMBIENT_MULTIPLIER) < 1e-6, `cold ambient ${scorer.ambient}, expected ${MIN_PEAK_RMS / wake.AMBIENT_MULTIPLIER}`);

      // Long enough to outlast AMBIENT_LOUD_HOLD_STEPS and then climb to the cap.
      const noise = makeNoise(Math.round(3.0 * SAMPLE_RATE), 200, 0xA11A);
      const noisy = await stream(scorer, noise, { lead: 0, trail: 0 });
      console.log(
        `  after noise fires=${noisy.fires.length} ambient=${scorer.ambient.toFixed(1)} minPeak=${Math.round(scorer.minPeak)}`
      );
      assert.strictEqual(noisy.fires.length, 0, 'noise fired');
      assert.ok(scorer.minPeak >= wake.MAX_PEAK_FLOOR * 0.93, `floor only rose to ${scorer.minPeak}, expected near the ${wake.MAX_PEAK_FLOOR} cap`);

      const raw = readWavPcm16(posFile('aanya_030.wav'));
      const clipPeak = peakEnergy(raw);
      // Between the quiet-room floor (500) and the raised cap: rejected in noise, a wake in quiet.
      const under = scaleToPeak(raw, (MIN_PEAK_RMS + wake.MAX_PEAK_FLOOR) / 2);
      // Drop the noise out of the window without touching the floor. A long
      // leading silence would also decay the floor (fall alpha 0.3) below
      // this clip's peak before the confirming frame, so the lead is 0.
      scorer.zeroBuffer();
      const rejected = await stream(scorer, under, { lead: 0, trail: 1.0 });
      console.log(
        `  sub-floor (target peak ${(MIN_PEAK_RMS + wake.MAX_PEAK_FLOOR) / 2}, clipPeak ${Math.round(clipPeak)}) fires=${rejected.fires.length} `
        + `highReject=${rejected.highReject ? JSON.stringify({
          score: Number(rejected.highReject.score.toFixed(3)),
          peak: Math.round(rejected.highReject.peak),
          floor: Math.round(rejected.highReject.floor),
        }) : 'none'} minPeak=${Math.round(scorer.minPeak)}`
      );
      assert.strictEqual(rejected.fires.length, 0, 'sub-floor signal fired against the raised floor');
      // Blocked by the floor either way: scored high and rejected as too
      // quiet, or never scored because the window was under the floor.
      assert.ok(rejected.highReject || rejected.skipped > 0, 'the floor was not what blocked the attenuated wake');
      if (rejected.highReject) {
        assert.ok(
          rejected.highReject.peak < rejected.highReject.floor,
          `peak ${rejected.highReject.peak} was not under floor ${rejected.highReject.floor}`
        );
      }

      // Same attenuated clip in a quiet room (floor 500) must still be a real wake.
      const quietRoom = createWakeScorer({ sessions, now: clock(0).now });
      const accepted = await stream(quietRoom, under);
      console.log(
        `  same sub-floor clip in a quiet room fires=${accepted.fires.length} `
        + `peak=${accepted.fires[0] ? Math.round(accepted.fires[0].peak) : 'n/a'}`
      );
      assert.strictEqual(accepted.fires.length, 1, 'attenuated clip was not a detectable wake at floor 500');

      // Re-pin the floor (the attenuated clip's quiet tail may have lowered it)
      // then a full-level voice must still clear the cap.
      await stream(scorer, noise, { lead: 0, trail: 0 });
      scorer.zeroBuffer();
      console.log(`  floor re-pinned at ${Math.round(scorer.minPeak)}`);
      assert.ok(scorer.minPeak >= wake.MAX_PEAK_FLOOR * 0.93, `floor sagged to ${scorer.minPeak} before the normal-voice check`);
      const normal = await stream(scorer, raw, { lead: 0, trail: 1.0 });
      const np = normal.fires[0] ? Math.round(normal.fires[0].peak) : 0;
      console.log(`  normal voice fires=${normal.fires.length} peak=${np} floor=${Math.round(scorer.minPeak)}`);
      assert.strictEqual(normal.fires.length, 1, 'normal voice did not fire against the raised floor');
      assert.ok(np > wake.MAX_PEAK_FLOOR, `normal peak ${np} did not clear the ${wake.MAX_PEAK_FLOOR} cap`);

      ck.advance(REFRACTORY_MS + 1);
      const quiet = silence(Math.round(6 * SAMPLE_RATE));
      for (let i = 0; i + BLOCK <= quiet.length; i += BLOCK) {
        await scorer.feed(quiet.subarray(i, i + BLOCK));
      }
      console.log(`  after quiet ambient=${scorer.ambient.toFixed(2)} minPeak=${Math.round(scorer.minPeak)}`);
      assert.strictEqual(scorer.minPeak, MIN_PEAK_RMS, `floor decayed to ${scorer.minPeak}, expected ${MIN_PEAK_RMS}`);
    });

    // --- 8: setSpeaking ---
    await check('setSpeaking(true) cannot fire and clears the buffer', async () => {
      const ck = clock(0);
      const scorer = createWakeScorer({ sessions, now: ck.now });
      scorer.setSpeaking(true);
      assert.strictEqual(scorer.speaking, true);
      const blocked = await stream(scorer, pcm001);
      console.log(`  while speaking fires=${blocked.fires.length} bufferPeak=${Math.round(peakEnergy(scorer.buffer))}`);
      assert.strictEqual(blocked.fires.length, 0, 'fired while speaking');
      assert.strictEqual(peakEnergy(scorer.buffer), 0, 'buffer not cleared while speaking');
      scorer.setSpeaking(false);
      assert.strictEqual(scorer.speaking, false);
      ck.advance(REFRACTORY_MS + 1);
      const again = await stream(scorer, pcm001);
      console.log(`  after setSpeaking(false) fires=${again.fires.length}`);
      assert.strictEqual(again.fires.length, 1, 'scoring did not resume');
    });

    // Sustain constant still the one the run rule is built on (guards the
    // export the rest of the desktop already imports).
    await check('existing exports unchanged', async () => {
      assert.strictEqual(CONSECUTIVE_HITS, 2);
      assert.strictEqual(MIN_PEAK_RMS, 400); // lowered from 500 (2026-10-08), see wake-onnx.js
      assert.strictEqual(SUSTAIN_THRESHOLD, 0.4);
      assert.strictEqual(typeof createWakeScorer, 'function');
    });
  } finally {
    if (sessions.mel && sessions.mel.release) await sessions.mel.release();
    if (sessions.emb && sessions.emb.release) await sessions.emb.release();
    if (sessions.wake && sessions.wake.release) await sessions.wake.release();
  }

  console.log(`\n${passed} passed, ${skipped} skipped${failed ? `, ${failed} failed` : ''}`);
  if (failed) process.exitCode = 1;
})().catch((err) => {
  console.error('FAIL', err && err.stack ? err.stack : err);
  process.exitCode = 1;
});
