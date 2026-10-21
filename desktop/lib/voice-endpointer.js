'use strict';

/**
 * Faithful port of the original Python `_Endpointer` + `_looks_like_speech`
 * (orchestrator/voice/audio.py, since removed; scripts/fixtures/
 * endpointer-reference.json holds its decisions for the parity test).
 * Adaptive statistical logic — small numeric differences vs Python are OK;
 * do not simplify the gates away.
 */

const SAMPLE_RATE = 16000;

const SILENCE_RMS_THRESHOLD = 300;
const SILENCE_DURATION_S = 3.0;
const SILENCE_DURATION_COMPOSING_S = 5.0;
const COMPOSING_PAUSE_S = 0.7;
const NOISE_WINDOW_BLOCKS = 200;
const NOISE_MIN_BLOCKS = 25;
const NOISE_PERCENTILE = 75;
const NOISE_MULTIPLIER = 1.5;
const VOICE_BAND_HZ = [300.0, 3400.0];
const VOICE_BAND_MIN = 0.30;
const FLATNESS_MAX = 0.60;
const SPEAKER_DROP_RATIO = 0.45;
const SPEECH_LEVEL_WINDOW = 100;
const SPEECH_LEVEL_MIN = 8;
const SPEECH_LEVEL_PERCENTILE = 50;
const SEED_DROP_RATIO = 0.25;
const SEED_CEILING_RATIO = 0.55;
const SPEAKER_CEILING_RATIO = 0.75;
const START_TIMEOUT_S = 8.0;
const MAX_UTTERANCE_S = 180.0;
const MIN_UTTERANCE_S = 0.3;

const WAITING = 'waiting';
const KEEP = 'keep';
const STOP = 'stop';
const GAVE_UP = 'gave_up';

/** Rolling deque with maxlen. */
class Deque {
  constructor(maxlen) {
    this.maxlen = maxlen;
    this._a = [];
  }
  get length() { return this._a.length; }
  append(v) {
    this._a.push(v);
    if (this._a.length > this.maxlen) this._a.shift();
  }
  toArray() { return this._a.slice(); }
}

function rms(block) {
  if (!block || block.length === 0) return 0;
  let sum = 0;
  for (let i = 0; i < block.length; i++) {
    const v = Number(block[i]);
    sum += v * v;
  }
  return Math.sqrt(sum / block.length);
}

function percentile(arr, p) {
  if (!arr.length) return 0;
  const a = arr.slice().sort((x, y) => x - y);
  // numpy.percentile linear interpolation
  const n = a.length;
  if (n === 1) return a[0];
  const rank = (p / 100) * (n - 1);
  const lo = Math.floor(rank);
  const hi = Math.ceil(rank);
  if (lo === hi) return a[lo];
  const w = rank - lo;
  return a[lo] * (1 - w) + a[hi] * w;
}

// ---- real FFT matching numpy.fft.rfft on the exact block length ------------
// Block size is 480 (30 ms @ 16 kHz). Direct DFT of N/2+1 bins is cheap and
// matches Python's rfftfreq/rfft exactly (no power-of-2 padding drift).

const _spectralCache = new Map();

function spectralParts(size) {
  let parts = _spectralCache.get(size);
  if (parts) return parts;
  const window = new Float64Array(size);
  if (size === 1) {
    window[0] = 1;
  } else {
    for (let i = 0; i < size; i++) {
      // numpy.hanning(size) == 0.5 - 0.5*cos(2π i /(N-1))
      window[i] = 0.5 - 0.5 * Math.cos((2 * Math.PI * i) / (size - 1));
    }
  }
  const nBins = Math.floor(size / 2) + 1;
  const band = new Uint8Array(nBins);
  const [low, high] = VOICE_BAND_HZ;
  for (let k = 0; k < nBins; k++) {
    const freq = (k * SAMPLE_RATE) / size;
    band[k] = freq >= low && freq <= high ? 1 : 0;
  }
  parts = { window, band, nBins, size };
  _spectralCache.set(size, parts);
  return parts;
}

// cos/sin of 2πm/n for m = 0..n-1, per block size. The DFT below needs
// cos(2πkt/n) for every bin k and sample t; that is entry (k·t mod n) of this
// table. Computing it with Math.cos/sin inside the double loop cost ~8 million
// trig calls per 4000-sample step — over a full core with voice on.
const _twiddleCache = new Map();

function twiddles(n) {
  let tw = _twiddleCache.get(n);
  if (tw) return tw;
  const cos = new Float64Array(n);
  const sin = new Float64Array(n);
  for (let m = 0; m < n; m++) {
    const a = (-2 * Math.PI * m) / n;
    cos[m] = Math.cos(a);
    sin[m] = Math.sin(a);
  }
  tw = { cos, sin };
  _twiddleCache.set(n, tw);
  return tw;
}

/** |rfft(x)| magnitudes — same bins as numpy.fft.rfft. */
function rfftAbs(samples) {
  const n = samples.length;
  const nBins = Math.floor(n / 2) + 1;
  const out = new Float64Array(nBins);
  const { cos, sin } = twiddles(n);
  for (let k = 0; k < nBins; k++) {
    let re = 0;
    let im = 0;
    let idx = 0;
    for (let t = 0; t < n; t++) {
      const v = samples[t];
      re += v * cos[idx];
      im += v * sin[idx];
      idx += k;
      if (idx >= n) idx -= n;
    }
    out[k] = Math.hypot(re, im);
  }
  return out;
}

/**
 * Does this block look like a voice rather than room noise?
 * Mirrors audio.py `_looks_like_speech`: Hanning window → |rfft| → band energy
 * ratio + spectral flatness.
 */
function looksLikeSpeech(block) {
  const size = block ? block.length : 0;
  if (size < 32) return false;
  const { window, band, nBins } = spectralParts(size);
  const windowed = new Float64Array(size);
  for (let i = 0; i < size; i++) {
    windowed[i] = Number(block[i]) * window[i];
  }
  const spectrum = rfftAbs(windowed);
  let total = 0;
  let bandSum = 0;
  let logSum = 0;
  let meanSum = 0;
  for (let k = 0; k < nBins; k++) {
    const s = spectrum[k] + 1e-9;
    const p = s * s;
    total += p;
    if (band[k]) bandSum += p;
    logSum += Math.log(s);
    meanSum += s;
  }
  if (total <= 0) return false;
  if (bandSum / total < VOICE_BAND_MIN) return false;
  const flatness = Math.exp(logSum / nBins) / (meanSum / nBins);
  return flatness < FLATNESS_MAX;
}

class Endpointer {
  /**
   * @param {number} [blockMs=30]
   * @param {number} [speakerLevel=0]
   */
  constructor(blockMs = 30, speakerLevel = 0) {
    const perSecond = 1000 / blockMs;
    this._silenceNeeded = Math.floor(SILENCE_DURATION_S * perSecond);
    this._composingSilenceNeeded = Math.floor(SILENCE_DURATION_COMPOSING_S * perSecond);
    this._composingPauseBlocks = Math.floor(COMPOSING_PAUSE_S * perSecond);
    this._composing = false;
    this._startLimit = Math.floor(START_TIMEOUT_S * perSecond);
    this._minBlocks = Math.floor(MIN_UTTERANCE_S * perSecond);
    this._recent = new Deque(NOISE_WINDOW_BLOCKS);
    this._started = false;
    this._silenceRun = 0;
    this._seen = 0;
    this._kept = 0;
    this._seedLevel = Math.max(0, Number(speakerLevel) || 0);
    this._speechLevels = new Deque(SPEECH_LEVEL_WINDOW);
  }

  _roomBar() {
    let floor = 0;
    if (this._recent.length >= NOISE_MIN_BLOCKS) {
      floor = percentile(this._recent.toArray(), NOISE_PERCENTILE);
    }
    return Math.max(SILENCE_RMS_THRESHOLD, floor * NOISE_MULTIPLIER);
  }

  speakerLevel() {
    if (this._speechLevels.length >= SPEECH_LEVEL_MIN) {
      return percentile(this._speechLevels.toArray(), SPEECH_LEVEL_PERCENTILE);
    }
    return 0;
  }

  _audibilityCeiling() {
    let ceiling = 0;
    if (this._seedLevel > 0) {
      ceiling = this._seedLevel * SEED_CEILING_RATIO;
    }
    const level = this.speakerLevel();
    if (level > 0) {
      ceiling = Math.max(ceiling, level * SPEAKER_CEILING_RATIO);
    }
    return ceiling;
  }

  threshold() {
    let bar = this._roomBar();
    if (this._seedLevel > 0) {
      bar = Math.max(bar, this._seedLevel * SEED_DROP_RATIO);
    }
    const level = this.speakerLevel();
    if (level > 0) {
      bar = Math.max(bar, level * SPEAKER_DROP_RATIO);
    }
    const ceiling = this._audibilityCeiling();
    if (ceiling > 0) {
      bar = Math.min(bar, ceiling);
    }
    return bar;
  }

  /**
   * @param {Int16Array|Array|TypedArray} block
   * @param {number} energy
   * @returns {'waiting'|'keep'|'stop'|'gave_up'}
   */
  feed(block, energy) {
    this._seen += 1;
    const hasSpeechShape = looksLikeSpeech(block);
    if (!hasSpeechShape) {
      this._recent.append(energy);
    } else if (energy >= this._roomBar()) {
      this._speechLevels.append(energy);
    }

    const isUser = energy >= this.threshold() && hasSpeechShape;

    if (!this._started) {
      if (isUser) {
        this._started = true;
        this._kept += 1;
        return KEEP;
      }
      return this._seen >= this._startLimit ? GAVE_UP : WAITING;
    }

    this._kept += 1;
    if (isUser) {
      if (this._silenceRun >= this._composingPauseBlocks) {
        this._composing = true;
      }
      this._silenceRun = 0;
      return KEEP;
    }

    this._silenceRun += 1;
    const needed = this._composing
      ? this._composingSilenceNeeded
      : this._silenceNeeded;
    if (this._silenceRun >= needed && this._kept >= this._minBlocks) {
      return STOP;
    }
    return KEEP;
  }
}

Endpointer.WAITING = WAITING;
Endpointer.KEEP = KEEP;
Endpointer.STOP = STOP;
Endpointer.GAVE_UP = GAVE_UP;

module.exports = {
  SAMPLE_RATE,
  SILENCE_RMS_THRESHOLD,
  SILENCE_DURATION_S,
  SILENCE_DURATION_COMPOSING_S,
  COMPOSING_PAUSE_S,
  NOISE_WINDOW_BLOCKS,
  NOISE_MIN_BLOCKS,
  NOISE_PERCENTILE,
  NOISE_MULTIPLIER,
  VOICE_BAND_HZ,
  VOICE_BAND_MIN,
  FLATNESS_MAX,
  SPEAKER_DROP_RATIO,
  SPEECH_LEVEL_WINDOW,
  SPEECH_LEVEL_MIN,
  SPEECH_LEVEL_PERCENTILE,
  SEED_DROP_RATIO,
  SEED_CEILING_RATIO,
  SPEAKER_CEILING_RATIO,
  START_TIMEOUT_S,
  MAX_UTTERANCE_S,
  MIN_UTTERANCE_S,
  WAITING,
  KEEP,
  STOP,
  GAVE_UP,
  rms,
  percentile,
  looksLikeSpeech,
  Endpointer,
};
