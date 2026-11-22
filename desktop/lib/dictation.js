'use strict';

/**
 * Dictation: speak instead of typing, in the chat composer.
 *
 * The renderer captures the microphone (16 kHz mono Int16) and streams it
 * here. This module turns it into text, local first:
 *
 *   macOS            Apple's on-device recogniser, through the aanya_dictate
 *                    helper (native/dictate), which prints live text.
 *   Windows / Linux  the Moonshine model on onnxruntime-node
 *                    (lib/stt-moonshine.js), re-run on the phrase being spoken
 *                    about once a second for live text.
 *
 * The whole recording is also kept in memory, so when the local engine is
 * missing, fails, or hears nothing in audio that clearly has a voice in it,
 * the SAME audio goes to the server's /transcribe: nobody has to say it twice.
 *
 * There is no automatic stop on a pause. A session ends when the person
 * presses the mic again or presses send; `stop()` resolves with the text.
 */

const fs = require('fs');
const os = require('os');
const path = require('path');

const SAMPLE_RATE = 16000;
const MAX_SECONDS = 10 * 60; // also keeps the fallback upload under the server's limit
const APPLE_FINAL_TIMEOUT_MS = 12000;
const ONNX_TICK_MS = 700;
// A phrase is closed (its text fixed, a new one started) at a pause once it is
// this long, and unconditionally at the hard cap: the model is at its best on
// clips well under half a minute.
const PHRASE_SOFT_S = 7;
const PHRASE_HARD_S = 22;
const PAUSE_MS = 450;
const BLOCK = 480; // 30 ms
// Int16 RMS. Below the floor a block is silence; a recording whose loudest
// 100 ms never clears SPEECH_RMS has no voice in it worth a server call.
const SILENCE_RMS = 180;
const SPEECH_RMS = 350;
const MODEL_IDLE_UNLOAD_MS = 10 * 60 * 1000;

function rmsInt16(view, start, end) {
  let sum = 0;
  const n = Math.max(1, end - start);
  for (let i = start; i < end; i++) sum += view[i] * view[i];
  return Math.sqrt(sum / n);
}

function toInt16(chunk) {
  if (chunk instanceof Int16Array) return chunk;
  if (Buffer.isBuffer(chunk) || chunk instanceof Uint8Array) {
    const even = chunk.byteLength - (chunk.byteLength % 2);
    const copy = Buffer.from(chunk.buffer, chunk.byteOffset, even);
    return new Int16Array(copy.buffer.slice(copy.byteOffset, copy.byteOffset + even));
  }
  if (chunk instanceof ArrayBuffer) return new Int16Array(chunk.slice(0, chunk.byteLength - (chunk.byteLength % 2)));
  return new Int16Array(0);
}

function wavFromInt16(chunks, total) {
  const data = Buffer.alloc(total * 2);
  let o = 0;
  for (const c of chunks) {
    Buffer.from(c.buffer, c.byteOffset, c.byteLength).copy(data, o);
    o += c.byteLength;
  }
  const h = Buffer.alloc(44);
  h.write('RIFF', 0); h.writeUInt32LE(36 + data.length, 4); h.write('WAVE', 8);
  h.write('fmt ', 12); h.writeUInt32LE(16, 16); h.writeUInt16LE(1, 20); h.writeUInt16LE(1, 22);
  h.writeUInt32LE(SAMPLE_RATE, 24); h.writeUInt32LE(SAMPLE_RATE * 2, 28); h.writeUInt16LE(2, 32);
  h.writeUInt16LE(16, 34); h.write('data', 36); h.writeUInt32LE(data.length, 40);
  return Buffer.concat([h, data]);
}

function joinText(a, b) {
  const x = (a || '').trim();
  const y = (b || '').trim();
  if (!x) return y;
  if (!y) return x;
  return `${x} ${y}`;
}

// ── Apple (macOS) ────────────────────────────────────────────────────────────

/**
 * Where the dictation helper is. Packaged: shipped in Resources. From source:
 * built once into ~/.aanya/bin (in the background; the first session that
 * finds no binary uses the server).
 */
function createAppleHelperLocator({ resourcesPath, sourceDir, spawn, exists = fs.existsSync, home = os.homedir(), log = () => {} }) {
  const shipped = resourcesPath ? path.join(resourcesPath, 'dictate', 'aanya_dictate') : '';
  const built = path.join(home, '.aanya', 'bin', 'aanya_dictate');
  let building = false;
  let buildFailed = false;
  return function locate() {
    if (shipped && exists(shipped)) return shipped;
    if (exists(built)) return built;
    const script = sourceDir ? path.join(sourceDir, 'build.sh') : '';
    if (!building && !buildFailed && script && exists(script)) {
      building = true;
      try {
        const p = spawn('sh', [script, built], { stdio: 'ignore' });
        p.on('error', () => { building = false; buildFailed = true; });
        p.on('exit', (code) => { building = false; buildFailed = code !== 0; log(`[dictation] helper build exit ${code}`); });
      } catch {
        building = false;
        buildFailed = true;
      }
    }
    return null;
  };
}

function createAppleEngine({ helperPath, locale, spawn, onPartial }) {
  let failed = null;
  let last = '';
  let finalText = null;
  let exited = false;
  let pending = '';
  const waiters = [];
  const settle = () => { while (waiters.length) waiters.shift()(); };

  const args = locale ? ['--locale', locale] : [];
  let proc;
  try {
    proc = spawn(helperPath, args, { stdio: ['pipe', 'pipe', 'ignore'] });
  } catch (err) {
    failed = String((err && err.message) || err);
    exited = true;
  }
  if (proc) {
    proc.on('error', (err) => { failed = failed || String((err && err.message) || err); exited = true; settle(); });
    proc.on('exit', () => { exited = true; if (finalText === null && !failed) failed = 'the recogniser stopped early'; settle(); });
    proc.stdin.on('error', () => { /* the helper went away; exit handler reports it */ });
    proc.stdout.on('data', (buf) => {
      pending += buf.toString('utf8');
      let nl;
      while ((nl = pending.indexOf('\n')) >= 0) {
        const line = pending.slice(0, nl).trim();
        pending = pending.slice(nl + 1);
        if (!line) continue;
        let msg;
        try { msg = JSON.parse(line); } catch { continue; }
        if (typeof msg.partial === 'string') {
          last = msg.partial;
          try { onPartial(last); } catch { /* ignore */ }
        } else if (typeof msg.final === 'string') {
          finalText = msg.final;
          last = msg.final;
          settle();
        } else if (msg.error) {
          failed = String(msg.error);
          settle();
        }
      }
    });
  }

  return {
    name: 'apple',
    failed: () => failed,
    lastPartial: () => last,
    feed(int16) {
      if (failed || exited || !proc) return;
      try { proc.stdin.write(Buffer.from(int16.buffer, int16.byteOffset, int16.byteLength)); } catch { /* ignore */ }
    },
    async finish() {
      if (!proc) throw new Error(failed || 'the recogniser did not start');
      try { proc.stdin.end(); } catch { /* ignore */ }
      if (finalText === null && !failed && !exited) {
        await new Promise((resolve) => {
          const t = setTimeout(resolve, APPLE_FINAL_TIMEOUT_MS);
          waiters.push(() => { clearTimeout(t); resolve(); });
        });
      }
      if (finalText !== null) return finalText;
      try { proc.kill(); } catch { /* ignore */ }
      throw new Error(failed || 'the recogniser did not answer in time');
    },
    cancel() {
      try { if (proc) proc.kill(); } catch { /* ignore */ }
    },
  };
}

// ── ONNX (Windows / Linux) ───────────────────────────────────────────────────

/**
 * Live text from a model that transcribes whole clips: the phrase being spoken
 * is re-transcribed on a timer, and closed at a pause so its text stops
 * changing and the next phrase starts short again.
 */
function createOnnxEngine({ model, onPartial, tickMs = ONNX_TICK_MS, setTimer = setInterval, clearTimer = clearInterval }) {
  let failed = null;
  let committed = '';
  let phrase = new Int16Array(SAMPLE_RATE * 8);
  let phraseLen = 0;
  let transcribedLen = 0;
  let liveText = '';
  let busy = false;
  let finishing = false;

  function append(int16) {
    if (phraseLen + int16.length > phrase.length) {
      const grown = new Int16Array(Math.max(phrase.length * 2, phraseLen + int16.length));
      grown.set(phrase.subarray(0, phraseLen));
      phrase = grown;
    }
    phrase.set(int16, phraseLen);
    phraseLen += int16.length;
  }

  function hasVoice(len) {
    for (let i = 0; i + BLOCK <= len; i += BLOCK) {
      if (rmsInt16(phrase, i, i + BLOCK) >= SPEECH_RMS) return true;
    }
    return false;
  }

  function trailingPause(len) {
    const need = Math.round((PAUSE_MS / 1000) * SAMPLE_RATE);
    if (len < need) return false;
    return rmsInt16(phrase, len - need, len) < SILENCE_RMS;
  }

  /** Where to cut a phrase that reached the hard cap: the quietest 300 ms in its last 6 s. */
  function quietestCut(len) {
    const win = Math.round(0.3 * SAMPLE_RATE);
    const from = Math.max(win, len - 6 * SAMPLE_RATE);
    let best = len;
    let bestRms = Infinity;
    for (let end = from; end <= len; end += BLOCK) {
      const r = rmsInt16(phrase, end - win, end);
      if (r < bestRms) { bestRms = r; best = end; }
    }
    return best;
  }

  async function transcribe(len) {
    if (!hasVoice(len)) return '';
    const f = new Float32Array(len);
    for (let i = 0; i < len; i++) f[i] = phrase[i] / 32768;
    return model.transcribe(f);
  }

  let published = '';
  function publish() {
    const text = joinText(committed, liveText);
    if (text === published) return;
    published = text;
    try { onPartial(text); } catch { /* ignore */ }
  }

  async function step() {
    if (busy || failed || finishing) return;
    if (phraseLen === transcribedLen) return;
    busy = true;
    try {
      const seconds = phraseLen / SAMPLE_RATE;
      let cut = 0;
      if (seconds >= PHRASE_HARD_S) cut = quietestCut(phraseLen);
      else if (seconds >= PHRASE_SOFT_S && trailingPause(phraseLen)) cut = phraseLen;
      const len = cut || phraseLen;
      const text = await transcribe(len);
      if (cut) {
        committed = joinText(committed, text);
        const rest = phrase.subarray(cut, phraseLen).slice();
        phrase.set(rest, 0);
        phraseLen = rest.length;
        transcribedLen = 0;
        liveText = '';
      } else {
        liveText = text;
        transcribedLen = len;
      }
      publish();
    } catch (err) {
      failed = String((err && err.message) || err);
    } finally {
      busy = false;
    }
  }

  const timer = setTimer(() => { step(); }, tickMs);

  return {
    name: 'onnx',
    failed: () => failed,
    lastPartial: () => joinText(committed, liveText),
    feed(int16) {
      if (failed || finishing) return;
      append(int16);
    },
    step, // tests drive the clock themselves
    async finish() {
      finishing = true;
      clearTimer(timer);
      while (busy) await new Promise((r) => setTimeout(r, 20));
      if (failed) throw new Error(failed);
      const tail = phraseLen ? await transcribe(phraseLen) : '';
      return joinText(committed, tail);
    },
    cancel() {
      finishing = true;
      clearTimer(timer);
    },
  };
}

// ── The session ──────────────────────────────────────────────────────────────

/**
 * @param {{
 *   platform?: string,
 *   locateAppleHelper?: () => string|null,
 *   loadModel?: () => Promise<{transcribe: Function}|null>,
 *   transcribeServer: (wav: Buffer) => Promise<string>,
 *   locale?: string,
 *   spawn?: Function,
 *   log?: Function,
 * }} deps
 */
function createDictation(deps) {
  const platform = deps.platform || process.platform;
  const log = deps.log || (() => {});
  let session = null;

  async function pickEngine(onPartial) {
    if (platform === 'darwin' && deps.locateAppleHelper) {
      const helper = deps.locateAppleHelper();
      if (helper) return createAppleEngine({ helperPath: helper, locale: deps.locale, spawn: deps.spawn, onPartial });
    }
    if (deps.loadModel) {
      try {
        const model = await deps.loadModel();
        if (model) return createOnnxEngine({ model, onPartial });
      } catch (err) {
        log(`[dictation] local model unavailable: ${err && err.message ? err.message : err}`);
      }
    }
    return null;
  }

  return {
    active: () => !!session,

    /** Begin a session. Audio may be fed straight away; it is buffered while
     *  the engine comes up. Resolves with which engine is listening. */
    async start({ onPartial = () => {}, onLimit = () => {} } = {}) {
      if (session) this.cancel();
      const s = { chunks: [], total: 0, engine: null, queue: [], ready: false, ended: false, onLimit, loudest: 0, limitHit: false };
      session = s;
      const engine = await pickEngine((text) => { if (session === s && !s.ended) onPartial(text); });
      if (session !== s) { if (engine) engine.cancel(); return { engine: 'none' }; }
      s.engine = engine;
      s.ready = true;
      if (engine) for (const c of s.queue) engine.feed(c);
      s.queue = [];
      return { engine: engine ? engine.name : 'server' };
    },

    feed(chunk) {
      const s = session;
      if (!s || s.ended) return;
      const int16 = toInt16(chunk);
      if (!int16.length) return;
      if (s.total + int16.length > MAX_SECONDS * SAMPLE_RATE) {
        if (!s.limitHit) { s.limitHit = true; try { s.onLimit(); } catch { /* ignore */ } }
        return;
      }
      s.chunks.push(int16);
      s.total += int16.length;
      for (let i = 0; i + 1600 <= int16.length; i += 1600) {
        const r = rmsInt16(int16, i, i + 1600);
        if (r > s.loudest) s.loudest = r;
      }
      if (int16.length < 1600) {
        const r = rmsInt16(int16, 0, int16.length);
        if (r > s.loudest) s.loudest = r;
      }
      if (!s.ready) s.queue.push(int16);
      else if (s.engine && !s.engine.failed()) s.engine.feed(int16);
    },

    /**
     * End the session and return the text.
     * `source` is the engine that produced it ('apple' | 'onnx' | 'server' |
     * 'none'); `fellBack` is true when the server had to be used after a local
     * engine was tried; `error` is set when nothing could transcribe.
     */
    async stop() {
      const s = session;
      if (!s) return { text: '', source: 'none', fellBack: false };
      s.ended = true;
      session = null;
      const seconds = s.total / SAMPLE_RATE;
      const voiced = seconds >= 0.3 && s.loudest >= SPEECH_RMS;
      let local = '';
      let localError = null;
      const engineName = s.engine ? s.engine.name : null;
      if (s.engine) {
        try {
          local = (await s.engine.finish() || '').trim();
        } catch (err) {
          localError = String((err && err.message) || err);
          log(`[dictation] ${engineName} failed: ${localError}`);
        }
      }
      if (local) return { text: local, source: engineName, fellBack: false, seconds };
      if (!voiced) return { text: '', source: engineName || 'none', fellBack: false, seconds };
      // Local produced nothing for audio that has a voice in it (or there is no
      // local engine): the same recording goes to the server.
      try {
        const text = (await deps.transcribeServer(wavFromInt16(s.chunks, s.total)) || '').trim();
        return { text, source: 'server', fellBack: !!engineName, seconds };
      } catch (err) {
        const salvage = s.engine ? (s.engine.lastPartial() || '').trim() : '';
        return {
          text: salvage,
          source: salvage ? engineName : 'none',
          fellBack: !!engineName,
          seconds,
          error: String((err && err.message) || err),
        };
      }
    },

    cancel() {
      const s = session;
      session = null;
      if (s) {
        s.ended = true;
        if (s.engine) s.engine.cancel();
      }
    },
  };
}

/** Loads the ONNX model on first use and lets it go after a while unused. */
function createModelLoader({ modelDir, create, idleMs = MODEL_IDLE_UNLOAD_MS, present }) {
  let model = null;
  let loading = null;
  let timer = null;
  const touch = () => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => {
      const m = model;
      model = null;
      loading = null;
      if (m && m.dispose) m.dispose().catch(() => {});
    }, idleMs);
    if (timer.unref) timer.unref();
  };
  return async function loadModel() {
    const dir = typeof modelDir === 'function' ? modelDir() : modelDir;
    if (!present(dir)) return null;
    if (!loading) loading = create({ modelDir: dir }).then((m) => { model = m; return m; }, (err) => { loading = null; throw err; });
    const m = await loading;
    touch();
    return m;
  };
}

module.exports = {
  createDictation,
  createOnnxEngine,
  createAppleEngine,
  createAppleHelperLocator,
  createModelLoader,
  wavFromInt16,
  toInt16,
  SAMPLE_RATE,
  MAX_SECONDS,
  SPEECH_RMS,
};
