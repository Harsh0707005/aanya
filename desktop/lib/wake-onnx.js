'use strict';

/**
 * Wake-word ONNX pipeline — bit-exact port of openwakeword's AudioFeatures
 * front-end + OpenWakeWordDetector from orchestrator/voice/wake.py.
 *
 * Pipeline (proved delta 0.00e+0 vs Python on 5 real clips):
 *   int16 window (48000) → float32 raw (NO scale)
 *   → melSession → [1,1,297,32] → squeeze → x/10+2
 *   → 28 windows of 76 frames (step 8)
 *   → embSession → [28,1,1,96]
 *   → wakeSession → sigmoid [1,1]
 */

const fs = require('fs');
const path = require('path');

const SAMPLE_RATE = 16000;
const WINDOW_SECONDS = 3.0;
const WINDOW_SAMPLES = Math.floor(WINDOW_SECONDS * SAMPLE_RATE); // 48000
const STEP_SECONDS = 0.25;
const STEP_SAMPLES = Math.floor(STEP_SECONDS * SAMPLE_RATE); // 4000
const THRESHOLD = 0.8;
const SUSTAIN_THRESHOLD = 0.4;
const CONSECUTIVE_HITS = 2;
const MIN_PEAK_RMS = 500.0;
const ENERGY_CHUNK_SECONDS = 0.2;
const LEAD_IN_SECONDS = 2.0;
const LEAD_IN_SAMPLES = Math.floor(LEAD_IN_SECONDS * SAMPLE_RATE); // 32000

// Two confirming frames 0.25s apart share (3.0-0.25)/3.0 = 91.7% of their
// samples, so "2 hits" is barely independent. Measured on all 30 real
// "aanya" clips (1s lead + clip + 2.5s trail, 30ms blocks): every clip that
// fires has a sustain run of EXACTLY 3 frames, span (3-1)*0.25 = 0.50s
// (scores stay ~0.97 then cliff to ~0.006). 0.50s is therefore the largest
// span that still fires on that third frame. 0.75s would need a 4th frame
// and would miss every genuine wake in the set. At 0.50s the confirming
// frames overlap by (3.0-0.5)/3.0 = 83.3%, down from 91.7%.
const CONFIRM_SPAN_SECONDS = 0.5;

// After a fire the same 3s window used to stay in `buffer` and keep sliding.
// On these clips the run is only 3 frames and resetRun() on the 2nd leaves a
// single leftover, so they do not actually double-fire — a 4th hot frame
// would. A refractory period is the backstop: suppress scoring entirely for
// 1.5s after a fire (the duplicate, if the run were longer, lands ~0.25-0.5s
// later). Wall-clock, not sample-clock, so a test can inject `opts.now`.
const REFRACTORY_SECONDS = 1.5;
const REFRACTORY_MS = REFRACTORY_SECONDS * 1000;

// Capture runs with noiseSuppression/autoGainControl OFF, so a loud room
// must raise the energy bar or a distant TV at a fixed 500 still gets in.
// 500 == 25 * the documented quiet-room ambient of ~20, so cold start matches
// today's floor exactly. The estimate rises slowly and falls quickly, and is
// capped at 1500 — under the measured normal-voice peak of 2672-3407 (and
// under the loudest real clips here, which fired at 2450 and 2609) so a
// normal voice still passes even if the estimate is wrong. It never drops
// below MIN_PEAK_RMS, so a quiet room is unchanged and a distant voice
// (measured ~267 at 10% volume) is still rejected. aanya_012 peaked at 494
// and is rejected by this absolute floor, same as before.
const AMBIENT_MULTIPLIER = 25.0;
const AMBIENT_RISE_ALPHA = 0.1;
const AMBIENT_FALL_ALPHA = 0.3;
const MAX_PEAK_FLOOR = 1500.0;
// A non-wake step is not automatically the room. The frames BEFORE the model
// crosses 0.4 are still the talker — the word hasn't reached the end of the
// window yet — and those steps are loud (measured step RMS 500–2300 on the
// real clips). One such step at alpha 0.1 is enough for ×25 to peg the floor
// at 1500, which then rejects every genuine wake that peaked under 1500
// (aanya_003/005/007/008/010, and a soft clip scaled to ~600). A wake's
// pre-alignment onset is only a few steps and then the score goes hot.
// Sustained noise (the case the floor exists for) stays loud and low-scoring
// for seconds. Hold a loud excursion this many steps (~1.5s) before it is
// allowed to move the estimate; quieter steps, near the current ambient,
// still use the EMA immediately so a quiet room falls straight back to 500.
const AMBIENT_LOUD_HOLD_STEPS = 6;

function wakeModelsDir() {
  try {
    const electron = require('electron');
    const app = electron && electron.app;
    if (app && typeof app.isPackaged === 'boolean' && app.isPackaged) {
      return path.join(process.resourcesPath, 'wake');
    }
  } catch {
    /* plain node / tests */
  }
  return path.join(__dirname, '..', 'assets', 'wake');
}

function modelPaths(dir) {
  const root = dir || wakeModelsDir();
  return {
    dir: root,
    mel: path.join(root, 'melspectrogram.onnx'),
    emb: path.join(root, 'embedding_model.onnx'),
    wake: path.join(root, 'aanya.onnx'),
    wakeData: path.join(root, 'aanya.onnx.data'),
  };
}

function modelsPresent(dir) {
  const p = modelPaths(dir);
  return (
    fs.existsSync(p.mel)
    && fs.existsSync(p.emb)
    && fs.existsSync(p.wake)
    && fs.existsSync(p.wakeData)
  );
}

function _rms(samples) {
  if (!samples || samples.length === 0) return 0;
  let sum = 0;
  for (let i = 0; i < samples.length; i++) {
    const v = samples[i];
    sum += v * v;
  }
  return Math.sqrt(sum / samples.length);
}

function peakEnergy(window) {
  const chunk = Math.floor(ENERGY_CHUNK_SECONDS * SAMPLE_RATE);
  if (chunk <= 0 || window.length < chunk) return _rms(window);
  let best = 0;
  for (let i = 0; i + chunk <= window.length; i += chunk) {
    const e = _rms(window.subarray ? window.subarray(i, i + chunk) : window.slice(i, i + chunk));
    if (e > best) best = e;
  }
  return best;
}

/**
 * Score a single 3-second Int16 window. Returns a Promise<number>.
 * @param {object} sessions — { mel, emb, wake, Tensor }
 * @param {Int16Array|Array|TypedArray} window — exactly 48000 samples
 */
async function scoreWindow(sessions, window) {
  const { InferenceSession: _unused, Tensor, mel, emb, wake } = sessions;
  void _unused;
  if (!window || window.length !== WINDOW_SAMPLES) {
    throw new Error(`wake window must be ${WINDOW_SAMPLES} samples, got ${window ? window.length : 0}`);
  }

  // 1. float32 of the RAW int16 values, NO scaling
  const f32 = new Float32Array(WINDOW_SAMPLES);
  for (let i = 0; i < WINDOW_SAMPLES; i++) f32[i] = window[i];

  // 2. mel → dims [1,1,297,32]
  const melOut = await mel.run({ input: new Tensor('float32', f32, [1, WINDOW_SAMPLES]) });
  const melKey = Object.keys(melOut)[0];
  const melTensor = melOut[melKey];
  const melData = melTensor.data;
  // squeeze to [297][32]
  const frames = 297;
  const nMels = 32;
  if (melData.length < frames * nMels) {
    throw new Error(`unexpected mel output length ${melData.length}`);
  }

  // 3. transform each value: x/10 + 2
  const transformed = new Float32Array(frames * nMels);
  for (let i = 0; i < frames * nMels; i++) {
    transformed[i] = melData[i] / 10 + 2;
  }

  // 4. windows: step 8, length 76 → 28 windows
  const winLen = 76;
  const winStep = 8;
  const nWindows = [];
  for (let i = 0; i < frames; i += winStep) {
    if (i + winLen <= frames) nWindows.push(i);
  }
  // expected 28
  const flat = new Float32Array(nWindows.length * winLen * nMels);
  let off = 0;
  for (const start of nWindows) {
    for (let r = 0; r < winLen; r++) {
      const src = (start + r) * nMels;
      for (let c = 0; c < nMels; c++) flat[off++] = transformed[src + c];
    }
  }

  // 5. emb → [28,1,1,96]  (input_1, shape [28,76,32,1])
  const embIn = new Tensor('float32', flat, [nWindows.length, winLen, nMels, 1]);
  const embOut = await emb.run({ input_1: embIn });
  const embKey = Object.keys(embOut)[0];
  const embData = embOut[embKey].data; // length 28*96
  const embDim = 96;
  if (embData.length < nWindows.length * embDim) {
    throw new Error(`unexpected emb output length ${embData.length}`);
  }

  // 6. wake → sigmoid [1,1], input [1,28,96]
  const wakeFlat = new Float32Array(nWindows.length * embDim);
  for (let i = 0; i < nWindows.length * embDim; i++) wakeFlat[i] = embData[i];
  const wakeIn = new Tensor('float32', wakeFlat, [1, nWindows.length, embDim]);
  const wakeOut = await wake.run({ input: wakeIn });
  // prefer 'sigmoid' if present
  const sig = wakeOut.sigmoid || wakeOut[Object.keys(wakeOut)[0]];
  return Number(sig.data[0]);
}

/**
 * Load the three ONNX sessions. Throws a clear error if runtime/models missing.
 */
async function loadSessions(opts = {}) {
  let ort;
  try {
    ort = require('onnxruntime-node');
  } catch (err) {
    const e = new Error(
      `wake-word runtime unavailable: ${err && err.message ? err.message : err}`
    );
    e.code = 'RUNTIME_MISSING';
    throw e;
  }
  const dir = opts.modelsDir || wakeModelsDir();
  const p = modelPaths(dir);
  if (!modelsPresent(dir)) {
    const e = new Error(`wake-word models missing under ${dir}`);
    e.code = 'MODELS_MISSING';
    throw e;
  }
  const mel = await ort.InferenceSession.create(p.mel);
  const emb = await ort.InferenceSession.create(p.emb);
  const wake = await ort.InferenceSession.create(p.wake);
  return {
    mel,
    emb,
    wake,
    Tensor: ort.Tensor,
    InferenceSession: ort.InferenceSession,
    modelsDir: dir,
  };
}

/**
 * Rolling-buffer wake scorer mirroring OpenWakeWordDetector / WakeScorer.
 * Scoring is async; overlapping ticks are skipped.
 */
function createWakeScorer(opts = {}) {
  let sessions = opts.sessions || null;
  let loading = null;
  let scoring = false;
  let destroyed = false;

  const buffer = new Int16Array(WINDOW_SAMPLES); // zero-filled
  let pending = new Int16Array(0); // accumulates 30ms blocks until a step
  let run = 0;
  let runBest = 0;
  let lastWakePeak = 0;
  let speaking = false;
  // -Infinity so the first wake is never inside the refractory window.
  // Not cleared by zeroBuffer: speaking/destroy must not re-arm a wake
  // that just fired (her own voice, or a torn-down scorer, could otherwise
  // immediately re-trigger on audio still in the pipeline).
  let lastFireAt = -Infinity;
  // Quiet-room ambient (~20). effective floor = max(500, ambient * 25).
  let ambient = MIN_PEAK_RMS / AMBIENT_MULTIPLIER;
  let loudHold = 0;
  const now = typeof opts.now === 'function' ? opts.now : Date.now;

  function minPeak() {
    return Math.min(MAX_PEAK_FLOOR, Math.max(MIN_PEAK_RMS, ambient * AMBIENT_MULTIPLIER));
  }

  async function ensureSessions() {
    if (sessions) return sessions;
    if (!loading) {
      loading = loadSessions({ modelsDir: opts.modelsDir }).then((s) => {
        sessions = s;
        loading = null;
        return s;
      }).catch((err) => {
        loading = null;
        throw err;
      });
    }
    return loading;
  }

  function resetRun() {
    run = 0;
    runBest = 0;
  }

  function zeroBuffer() {
    buffer.fill(0);
    pending = new Int16Array(0);
    resetRun();
    loudHold = 0;
  }

  function noteAmbient(stepRms) {
    // Louder than the room we've already accepted: could be the wake word
    // arriving. Don't fold it in until it has held long enough to be the
    // new room rather than one utterance.
    const loud = stepRms > Math.max(ambient * 3, 40);
    if (loud) {
      loudHold += 1;
      if (loudHold < AMBIENT_LOUD_HOLD_STEPS) return;
    } else {
      loudHold = 0;
    }
    const alpha = stepRms > ambient ? AMBIENT_RISE_ALPHA : AMBIENT_FALL_ALPHA;
    ambient += alpha * (stepRms - ambient);
  }

  function setSpeaking(on) {
    speaking = !!on;
    if (speaking) zeroBuffer();
  }

  function pushSamples(src) {
    // Slide: drop len(src) from the front, append src at the end.
    const n = src.length;
    if (n >= WINDOW_SAMPLES) {
      buffer.set(src.subarray ? src.subarray(src.length - WINDOW_SAMPLES) : src.slice(src.length - WINDOW_SAMPLES));
      return;
    }
    buffer.copyWithin(0, n);
    buffer.set(src, WINDOW_SAMPLES - n);
  }

  /**
   * Feed a PCM16 Int16 block (typically 480 samples = 30ms).
   * @returns {Promise<{fired:boolean, leadIn:Buffer|null, peak:number, score:number}|null>}
   *   null when the tick was skipped (speaking / already scoring / not enough samples).
   */
  async function feed(block) {
    if (destroyed) return null;
    if (speaking) {
      // Drain and keep buffer clean — never score while she is speaking.
      zeroBuffer();
      return null;
    }
    if (!block || block.length === 0) return null;

    // Accumulate into pending until we have a full STEP.
    const incoming = block instanceof Int16Array ? block : Int16Array.from(block);
    const merged = new Int16Array(pending.length + incoming.length);
    merged.set(pending);
    merged.set(incoming, pending.length);
    pending = merged;

    if (pending.length < STEP_SAMPLES) return null;
    if (scoring) {
      // Never let two scorings overlap — drop this step's advance? Spec says
      // skip the tick if previous still running. Keep pending growth capped.
      if (pending.length > STEP_SAMPLES * 4) {
        pending = pending.subarray(pending.length - STEP_SAMPLES);
      }
      return null;
    }

    // Take one step worth.
    const step = pending.subarray(0, STEP_SAMPLES);
    pending = pending.subarray(STEP_SAMPLES);
    pushSamples(step);

    // Refractory: the buffer has already slid (audio continuity), but do not
    // spend a model pass — and do not fire — until the window has elapsed.
    if (now() - lastFireAt < REFRACTORY_MS) {
      return { fired: false, leadIn: null, peak: 0, score: 0 };
    }

    scoring = true;
    try {
      const s = await ensureSessions();
      if (destroyed || speaking) return null;
      const score = await scoreWindow(s, buffer);
      if (destroyed || speaking) return null;

      if (score < SUSTAIN_THRESHOLD) {
        // Noise floor tracks steps that are NOT the wake word. Updating
        // before the return means a rejected frame still teaches the room.
        noteAmbient(_rms(step));
        resetRun();
        return { fired: false, leadIn: null, peak: 0, score };
      }
      loudHold = 0;
      run += 1;
      runBest = Math.max(runBest, score);
      // Span is the time from the first sustain frame of this run to now.
      // run >= CONSECUTIVE_HITS is kept (a 1-frame spike still cannot fire);
      // the span is what makes the two hits actually separated in time.
      const span = (run - 1) * STEP_SECONDS;
      if (run < CONSECUTIVE_HITS || runBest < THRESHOLD || span < CONFIRM_SPAN_SECONDS) {
        return { fired: false, leadIn: null, peak: 0, score };
      }

      const peak = peakEnergy(buffer);
      const floor = minPeak();
      if (peak < floor) {
        resetRun();
        return { fired: false, leadIn: null, peak, floor, score, reason: 'too quiet' };
      }
      lastWakePeak = peak;
      // Same 2.0s tail voice-engine hands to beginUtterance. Copy BEFORE
      // zeroBuffer — the view shares the Int16Array's memory, and clearing
      // the buffer would zero the lead-in.
      const leadIn = Buffer.from(Buffer.from(
        buffer.buffer,
        buffer.byteOffset + (WINDOW_SAMPLES - LEAD_IN_SAMPLES) * 2,
        LEAD_IN_SAMPLES * 2
      ));
      // Drop the window that just fired. resetRun() alone left those samples
      // in place, so the next 0.25s step re-scored the same word (measured
      // decay 0.975 → 0.948 → 0.516; on this set the run is 3 frames and the
      // leftover is a single frame, but a longer run double-fires).
      zeroBuffer();
      lastFireAt = now();
      return {
        fired: true,
        leadIn,
        peak,
        floor,
        score,
      };
    } catch (err) {
      // Never let a scoring error kill the loop.
      if (opts.onError) {
        try { opts.onError(err); } catch { /* ignore */ }
      }
      return null;
    } finally {
      scoring = false;
    }
  }

  /**
   * Score an already-assembled 3s window (for tests / parity).
   */
  async function scoreOnly(window) {
    const s = await ensureSessions();
    return scoreWindow(s, window instanceof Int16Array ? window : Int16Array.from(window));
  }

  function destroy() {
    destroyed = true;
    sessions = null;
    zeroBuffer();
  }

  return {
    feed,
    scoreOnly,
    setSpeaking,
    zeroBuffer,
    destroy,
    ensureSessions,
    get lastWakePeak() { return lastWakePeak; },
    get lastFireAt() { return lastFireAt; },
    get ambient() { return ambient; },
    get minPeak() { return minPeak(); },
    get speaking() { return speaking; },
    get buffer() { return buffer; },
    constants: {
      SAMPLE_RATE,
      WINDOW_SAMPLES,
      STEP_SAMPLES,
      THRESHOLD,
      SUSTAIN_THRESHOLD,
      CONSECUTIVE_HITS,
      MIN_PEAK_RMS,
      LEAD_IN_SECONDS,
      LEAD_IN_SAMPLES,
      CONFIRM_SPAN_SECONDS,
      REFRACTORY_SECONDS,
      REFRACTORY_MS,
      AMBIENT_MULTIPLIER,
      AMBIENT_RISE_ALPHA,
      AMBIENT_FALL_ALPHA,
      MAX_PEAK_FLOOR,
      AMBIENT_LOUD_HOLD_STEPS,
    },
  };
}

module.exports = {
  SAMPLE_RATE,
  WINDOW_SAMPLES,
  STEP_SAMPLES,
  THRESHOLD,
  SUSTAIN_THRESHOLD,
  CONSECUTIVE_HITS,
  MIN_PEAK_RMS,
  LEAD_IN_SECONDS,
  LEAD_IN_SAMPLES,
  CONFIRM_SPAN_SECONDS,
  REFRACTORY_SECONDS,
  REFRACTORY_MS,
  AMBIENT_MULTIPLIER,
  AMBIENT_RISE_ALPHA,
  AMBIENT_FALL_ALPHA,
  MAX_PEAK_FLOOR,
  AMBIENT_LOUD_HOLD_STEPS,
  wakeModelsDir,
  modelPaths,
  modelsPresent,
  peakEnergy,
  scoreWindow,
  loadSessions,
  createWakeScorer,
};
