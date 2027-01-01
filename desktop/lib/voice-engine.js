'use strict';

/**
 * Built-in Electron voice engine: mic + wake + endpointing in main,
 * STT / brain / TTS via the remote aanya-server.
 *
 * See docs/voice-in-dmg.md. One echo-cancelled mic (AGC off). The wake scorer
 * reads that same stream and stays muted while she speaks — that is the
 * primary self-trigger guard. The stream stays open during playback so a
 * real interruption can barge in on the residual Chromium did not cancel.
 */

const fs = require('fs');
const path = require('path');
const { EventEmitter } = require('events');
const { createWakeScorer, modelsPresent, wakeModelsDir, SAMPLE_RATE } = require('./wake-onnx');
const {
  Endpointer, rms, looksLikeSpeech, percentile, MAX_UTTERANCE_S, MIN_UTTERANCE_S,
} = require('./voice-endpointer');
const { getSystemVolume, lastKnown } = require('./system-volume');
const settingsLib = require('./settings');
const {
  createTurnBook,
  allTerminal: turnAllTerminal,
  speechForAnswer,
} = require('./voice-announcements');
const { createScreenTurn } = require('./screen-turn');
const { friendlyError } = require('./notch-copy');

/**
 * Packaged builds go to people who never read a log: transcripts of what they
 * said are kept out of the console there. AANYA_VOICE_DEBUG=1 brings them back.
 */
function shouldLogTranscripts() {
  if (/^(1|true|yes|on)$/i.test(String(process.env.AANYA_VOICE_DEBUG || '').trim())) return true;
  try {
    const { app } = require('electron');
    if (app && typeof app === 'object' && app.isPackaged) return false;
  } catch { /* plain node */ }
  return true;
}

const BLOCK_SAMPLES = 480; // 30 ms @ 16 kHz
// ~2.0s of processed audio. 2000/30 = 66.67, so 67 blocks.
const PRE_ROLL_BLOCKS = 67;
// Ignore the start of playback: the echo canceller is still settling,
// and that transient is not the user.
const BARGE_ARM_MS = 150;
// Absolute floor so a quiet room cannot barge on a whisper of residual noise.
// Measured AEC residual on this stream is ~100 int16, under this floor; a
// deliberate near-end voice sits well above it. AGC is off, so the residual
// is not re-amplified.
const BARGE_MIN_RMS = 350;
const BARGE_RESIDUAL_WINDOW = 100; // ~3s of processed blocks
const BARGE_RESIDUAL_PERCENTILE = 75;
const BARGE_RESIDUAL_MULT = 1.6;
// Two 30ms blocks (~60ms). One spike is a transient; two is a voice onset.
const BARGE_MIN_BLOCKS = 2;
const ASK_TIMEOUT_MS = 15 * 60 * 1000;
const TRANSCRIBE_TIMEOUT_MS = 60 * 1000;
const SPEAK_TIMEOUT_MS = 120 * 1000;
const SUMMARIZE_TIMEOUT_MS = 20 * 1000;
const INJECT_TIMEOUT_MS = 8 * 1000;
// Audio older than this when it reaches the scorer is not "live" any more (the
// pipeline fell behind). Scoring it would wake on the past — including her own
// voice from a reply that already finished — so it only feeds the pre-roll.
const STALE_BLOCK_MS = 600;
// A wake whose own transcript has no "aanya" in it is treated as a false wake
// and dropped silently. Measured (scripts/wake-sweep.js): the detector fires on
// ~3% of ordinary speech clips, often at scores above 0.95, so no score is
// trusted on its own any more. Set AANYA_WAKE_TRUST_SCORE (e.g. 0.97) to let a
// very confident wake through when the transcript misses the word.
const TRUSTED_WAKE_SCORE = Number(process.env.AANYA_WAKE_TRUST_SCORE) || 1.01;
// While she is talking, her own echo is in the mic. A wake then has to score
// at least this and be louder than her echo by ECHO_WAKE_MULT.
const SPEAKING_WAKE_MIN_SCORE = 0.9;
const ECHO_WAKE_MULT = 2.5;
// No mic audio for this long while running: restart the mic; after
// MIC_RESTART_LIMIT restarts in a row, rebuild the capture window.
const MIC_SILENT_MS = 4000;
const MIC_RESTART_LIMIT = 3;
// Level meter updates for the notch: every Nth 30ms block is plenty.
const LEVEL_EVERY_N_BLOCKS = 2;

const WAKE_VARIANTS = new Set([
  'aanya', 'anya', 'ania', 'onya', 'arnia', 'anaya', 'aniya', 'anja', 'enya', 'ahnya', 'aniyah', 'anyah', 'ann-ya',
]);

const DESKTOP_DIR = path.join(__dirname, '..');
const VOICE_CONV_FILE = 'voice_conversation_id.json';

/** Encode mono PCM16 → WAV Buffer. */
function encodeWav(pcmBuf, sampleRate = SAMPLE_RATE) {
  const dataSize = pcmBuf.length;
  const buf = Buffer.alloc(44 + dataSize);
  buf.write('RIFF', 0);
  buf.writeUInt32LE(36 + dataSize, 4);
  buf.write('WAVE', 8);
  buf.write('fmt ', 12);
  buf.writeUInt32LE(16, 16); // PCM chunk size
  buf.writeUInt16LE(1, 20); // audio format = PCM
  buf.writeUInt16LE(1, 22); // channels
  buf.writeUInt32LE(sampleRate, 24);
  buf.writeUInt32LE(sampleRate * 2, 28); // byte rate
  buf.writeUInt16LE(2, 32); // block align
  buf.writeUInt16LE(16, 34); // bits per sample
  buf.write('data', 36);
  buf.writeUInt32LE(dataSize, 40);
  pcmBuf.copy(buf, 44);
  return buf;
}

function stripWakeWord(transcript) {
  const text = String(transcript || '').trim();
  if (!text) return null;
  const variants = ['aanya', 'anya', 'ania', 'onya', 'arnia', 'anaya'];
  const lowered = text.toLowerCase();
  const parts = lowered.split(/\s+/);
  const head = (parts[0] || '').replace(/[,.!?]+$/g, '');
  const rest = parts.slice(1).join(' ').trim();
  if (variants.includes(head)) return rest;
  if (variants.includes(lowered.replace(/[,.!?]+$/g, '').trim())) return '';
  // fuzzy ≥ 0.7 via simple ratio
  function ratio(a, b) {
    if (!a && !b) return 1;
    if (!a || !b) return 0;
    const longer = a.length >= b.length ? a : b;
    const shorter = a.length >= b.length ? b : a;
    let matches = 0;
    for (let i = 0; i < shorter.length; i++) {
      if (longer.includes(shorter[i])) matches += 1;
    }
    // SequenceMatcher-ish: use LCS length / max
    const m = Array(shorter.length + 1).fill(0).map(() => Array(longer.length + 1).fill(0));
    for (let i = 1; i <= shorter.length; i++) {
      for (let j = 1; j <= longer.length; j++) {
        m[i][j] = shorter[i - 1] === longer[j - 1]
          ? m[i - 1][j - 1] + 1
          : Math.max(m[i - 1][j], m[i][j - 1]);
      }
    }
    return (2 * m[shorter.length][longer.length]) / (a.length + b.length);
  }
  if (ratio(head, 'aanya') >= 0.7) return rest;
  return null;
}

/**
 * Find the wake word anywhere in the first few words, not only as the first
 * word: the 2s lead-in often carries the tail of something said before it
 * ("...okay Anya, what's the time"). Returns { command } (text after the wake
 * word, possibly empty) or null when no wake word is there.
 */
function findWakeWord(transcript) {
  const text = String(transcript || '').trim();
  if (!text) return null;
  const head = stripWakeWord(text);
  if (head != null) return { command: head };
  const words = text.split(/\s+/);
  const norm = (w) => String(w || '').toLowerCase().replace(/[^a-z-]/g, '');
  const limit = Math.min(words.length, 8);
  for (let i = 0; i < limit; i++) {
    const one = norm(words[i]);
    const two = i + 1 < words.length ? one + norm(words[i + 1]) : '';
    if (WAKE_VARIANTS.has(one)) {
      return { command: words.slice(i + 1).join(' ').replace(/^[,.!?\s]+/, '').trim() };
    }
    if (two && WAKE_VARIANTS.has(two)) {
      return { command: words.slice(i + 2).join(' ').replace(/^[,.!?\s]+/, '').trim() };
    }
  }
  return null;
}

/** True when the text she is about to say contains her own name. */
function speechMentionsName(text) {
  return /\b(a+nya|ania|anaya)\b/i.test(String(text || ''));
}

function resolveUserData() {
  try {
    const { app } = require('electron');
    if (app && typeof app.getPath === 'function') return app.getPath('userData');
  } catch { /* plain node */ }
  return null;
}

function loadConversationId(userDataPath) {
  if (!userDataPath) return null;
  try {
    const raw = fs.readFileSync(path.join(userDataPath, VOICE_CONV_FILE), 'utf8');
    const j = JSON.parse(raw);
    return (j && typeof j.id === 'string' && j.id) || null;
  } catch {
    return null;
  }
}

function saveConversationId(userDataPath, id) {
  if (!userDataPath || !id) return;
  try {
    fs.mkdirSync(userDataPath, { recursive: true });
    fs.writeFileSync(
      path.join(userDataPath, VOICE_CONV_FILE),
      JSON.stringify({ id }, null, 2),
      { mode: 0o600 }
    );
  } catch { /* ignore */ }
}

function resolveCredentials(opts = {}) {
  if (opts.serverUrl != null || opts.token != null) {
    return {
      serverUrl: String(opts.serverUrl || '').replace(/\/$/, ''),
      token: String(opts.token || '').trim(),
    };
  }
  const userData = opts.userDataPath || resolveUserData();
  let serverUrl = 'http://127.0.0.1:8010';
  let token = '';
  if (userData) {
    try {
      const s = settingsLib.load(userData);
      if (s.serverUrl) serverUrl = String(s.serverUrl).replace(/\/$/, '');
      if (s.token) token = String(s.token).trim();
    } catch { /* ignore */ }
    try {
      const session = require('./session');
      const stored = session.load(userData);
      if (stored && stored.token) token = String(stored.token).trim();
    } catch { /* ignore */ }
  }
  return { serverUrl, token };
}

/** IPC payload is one bare Int16 PCM buffer from the single capture stream. */
function decodePcmPayload(payload) {
  if (payload == null) return null;
  const bare = Buffer.isBuffer(payload)
    || payload instanceof ArrayBuffer
    || ArrayBuffer.isView(payload);
  if (!bare) return null;
  const u8 = Buffer.isBuffer(payload) ? payload : Buffer.from(payload);
  const n = Math.floor(u8.byteLength / 2);
  if (n <= 0) return null;
  const samples = new Int16Array(n);
  for (let i = 0; i < n; i++) samples[i] = u8.readInt16LE(i * 2);
  return samples;
}

/**
 * @param {{
 *   onEvent?: (kind:string, data:object) => void,
 *   onStatus?: (s:{state:string, detail:string}) => void,
 *   fetchImpl?: typeof fetch,
 *   createCapture?: function,
 *   userDataPath?: string,
 *   modelsDir?: string,
 * }} opts
 */
function createVoiceEngine(opts = {}) {
  const bus = new EventEmitter();
  const onEvent = typeof opts.onEvent === 'function' ? opts.onEvent : () => {};
  const onStatus = typeof opts.onStatus === 'function' ? opts.onStatus : () => {};
  const fetchImpl = opts.fetchImpl || (typeof fetch === 'function' ? fetch.bind(globalThis) : null);

  let running = false;
  let phase = 'idle';
  let reason = '';
  let state = 'disconnected'; // connecting | connected | unavailable | disconnected
  let serverUrl = '';
  let token = '';
  let scorer = null;
  let capture = null;
  // Dev-terminal diagnostics: why a spoken "aanya" did or did not wake her.
  // Printed to the same console as the rest of the app; nothing leaves the machine.
  const vlog = (msg) => { try { console.log(`[voice] ${msg}`); } catch { /* ignore */ } };
  const logTranscripts = opts.logTranscripts != null ? !!opts.logTranscripts : shouldLogTranscripts();
  let pcmBlocks = 0;
  // Said just "aanya": listen once more for the command instead of giving up.
  let followUp = false;
  let startFollowUp = false;
  let lastBeat = Date.now();
  let lastCandidateLog = 0;
  // Interruption / conversation state.
  const bargeMode = String(opts.bargeMode || process.env.AANYA_VOICE_BARGE || 'wake').toLowerCase();
  let currentSpeech = null;      // text being played right now
  let currentSpeechEpoch = 0;    // turn epoch that text belongs to
  let supersededThrough = 0;     // acks of turns up to this epoch are skipped (interrupted)
  let activeAsks = 0;            // brain requests still waiting for their answer
  let activeAskCid = null;
  const askingEpochs = new Set(); // turns whose brain request is still in flight
  let levelTick = 0;
  let backlogNoted = false;
  let lastPcmAt = 0;
  let micRestarts = 0;
  let micWatch = null;
  // The mic itself is refused (permission denied / no device). Restarting it
  // every few seconds cannot fix that, so the watchdog stands down until the
  // capture window reports ready again.
  let micBlocked = false;
  // Bumped by every start() and stop(). A start() that awaited (wake model
  // load) and comes back to a different generation was overtaken by a stop()
  // — e.g. voice turned off, or signed out — and must not open the mic.
  let startGen = 0;
  let finishCurrentSpeech = null; // resolves the reply being played (used when it is cut off)
  let abortControllers = new Set();
  let utterance = null; // { endpointer, frames: Buffer[], speakerLevel }
  let speaking = false;
  let destroyed = false;
  let conversationId = null;
  let userDataPath = opts.userDataPath || null;
  // One chain. handlePcm awaits (level, scoring, transcription) while the
  // capture renderer keeps delivering blocks every 30 ms — without this,
  // two blocks interleave at an await and splice the utterance out of order.
  let pcmChain = Promise.resolve();
  let speechChain = Promise.resolve();
  const preRoll = [];
  let bargeRun = 0;
  let bargeResiduals = [];
  let bargeArmedAt = 0;
  let turnEpoch = 0;
  const turns = createTurnBook();
  const screenTurn = opts.screenTurn || createScreenTurn();

  async function enrich(data) {
    const vol = await getSystemVolume().catch(() => lastKnown());
    return {
      ...(data || {}),
      system_volume: vol.system_volume,
      volume_muted: !!vol.volume_muted,
    };
  }

  async function publish(kind, data) {
    const payload = await enrich(data);
    try { onEvent(kind, payload); } catch { /* ignore */ }
    try { bus.emit('event', kind, payload); } catch { /* ignore */ }
  }

  function setStatus(next, detail, extra) {
    state = next;
    reason = detail || '';
    try { onStatus({ state, detail: reason, ...(extra || {}) }); } catch { /* ignore */ }
  }

  function newAbort() {
    const ac = new AbortController();
    abortControllers.add(ac);
    ac.signal.addEventListener('abort', () => abortControllers.delete(ac));
    return ac;
  }

  function abortAll() {
    for (const ac of [...abortControllers]) {
      try { ac.abort(); } catch { /* ignore */ }
    }
    abortControllers.clear();
  }

  /**
   * 'listening' is the resting state of a running engine and stays there.
   * 'idle' means the engine is stopped (see stop()) and is the only phase
   * that hides the notch.
   */
  async function setPhase(p, extra) {
    phase = p;
    await publish('state', { phase: p, ...(extra || {}) });
  }

  // ---- HTTP helpers ----------------------------------------------------

  async function httpJson(method, urlPath, body, timeoutMs) {
    if (!fetchImpl) throw new Error('fetch unavailable');
    const ac = newAbort();
    const timer = setTimeout(() => {
      try { ac.abort(); } catch { /* ignore */ }
    }, timeoutMs || ASK_TIMEOUT_MS);
    try {
      const res = await fetchImpl(`${serverUrl}${urlPath}`, {
        method,
        headers: {
          Authorization: `Bearer ${token}`,
          'Content-Type': 'application/json',
          Accept: 'application/json',
        },
        body: body != null ? JSON.stringify(body) : undefined,
        signal: ac.signal,
      });
      return res;
    } finally {
      clearTimeout(timer);
      abortControllers.delete(ac);
    }
  }

  async function transcribe(wavBuf) {
    if (!fetchImpl) throw new Error('fetch unavailable');
    const ac = newAbort();
    const timer = setTimeout(() => {
      try { ac.abort(); } catch { /* ignore */ }
    }, TRANSCRIBE_TIMEOUT_MS);
    try {
      const form = new FormData();
      const blob = new Blob([wavBuf], { type: 'audio/wav' });
      form.append('file', blob, 'utterance.wav');
      const res = await fetchImpl(`${serverUrl}/transcribe`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${token}` },
        body: form,
        signal: ac.signal,
      });
      if (res.status === 401) {
        const e = new Error('not signed in (brain returned 401)');
        e.code = 'AUTH';
        throw e;
      }
      if (!res.ok) {
        const t = await res.text().catch(() => '');
        const e = new Error(`/transcribe ${res.status}: ${t.slice(0, 200)}`);
        e.status = res.status;
        throw e;
      }
      const j = await res.json();
      return String((j && j.text) || '').trim();
    } finally {
      clearTimeout(timer);
      abortControllers.delete(ac);
    }
  }

  /** Add `text` to the brain's still-running turn. Resolves true when it was queued there. */
  async function injectIntoRunning(cid, text) {
    if (!fetchImpl || !cid || !text) return false;
    try {
      const res = await httpJson('POST', '/ask/inject', { conversation_id: cid, text }, INJECT_TIMEOUT_MS);
      if (!res || !res.ok) return false;
      const j = await res.json();
      return !!(j && j.queued);
    } catch {
      return false;
    }
  }

  async function ensureConversation(firstMessage) {
    // One conversation per app boot: never resume the id a previous run saved.
    // The id lives only in memory, so each launch starts a fresh voice session.
    if (conversationId) return conversationId;
    try {
      const res = await httpJson('POST', '/conversations', {
        title: (firstMessage || 'Voice session').slice(0, 80),
      }, 15000);
      if (res.ok) {
        const j = await res.json();
        if (j && j.id) {
          conversationId = String(j.id);
          saveConversationId(userDataPath, conversationId);
          return conversationId;
        }
      }
    } catch { /* best-effort — brain still works without a thread */ }
    return null;
  }

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  /**
   * Completion and progress lines wait out an active capture and any audio
   * already playing. A newer spoken question (higher epoch, still being
   * captured / answered) is not interrupted or upstaged.
   */
  async function waitUntilCanSpeak(meta) {
    while (!destroyed) {
      if (utterance || speaking) {
        await sleep(40);
        continue;
      }
      const mine = meta && meta.epoch ? meta.epoch : 0;
      // Hold back only while a NEWER question is actually still being asked —
      // never on the notch phase alone, which can rest on 'processing'.
      const newerInFlight = mine && [...askingEpochs].some((e) => e > mine);
      if (newerInFlight) {
        await sleep(40);
        continue;
      }
      return;
    }
  }

  async function playSpeech(text, meta) {
    const completion = !!(meta && meta.completion);
    await waitUntilCanSpeak(meta);
    if (destroyed) return;
    if (meta && meta.ack && meta.epoch && meta.epoch <= supersededThrough) {
      vlog('skipping a reply you interrupted');
      return;
    }
    if (!text) {
      if (completion) await publish('notice', { text: 'Could not speak the result' });
      return;
    }
    const wavOut = await speak(text);
    if (!wavOut) {
      // speak() already published a notice for the HTTP / audio failure.
      return;
    }
    if (!capture) {
      if (completion) await publish('notice', { text: 'Could not speak the result' });
      return;
    }
    speaking = true;
    currentSpeech = text;
    currentSpeechEpoch = (meta && meta.epoch) || 0;
    if (scorer) {
      // Energy barge-in mutes the wake model for the whole reply. Wake barge-in
      // keeps it listening (that is how "aanya" interrupts her) but starts from
      // a clean window so nothing said before the reply is scored.
      if (bargeMode === 'energy' || bargeMode === 'off') scorer.setSpeaking(true);
      else scorer.zeroBuffer();
    }
    armBarge();
    if (completion) {
      const shown = (meta && meta.displayText) || text;
      await publish('answer', { text: shown, ...(meta && meta.display ? { display: meta.display } : {}) });
    }
    await setPhase('speaking');
    await new Promise((resolve) => {
      let settled = false;
      const done = () => {
        if (settled) return;
        settled = true;
        finishCurrentSpeech = null;
        speaking = false;
        currentSpeech = null;
        if (scorer) {
          if (bargeMode === 'energy' || bargeMode === 'off') scorer.setSpeaking(false);
          else scorer.zeroBuffer(); // the reply's echo tail must not be scored afterwards
        }
        resolve();
      };
      finishCurrentSpeech = done;
      const prev = capture._onPlaybackEnded;
      capture._onPlaybackEnded = () => {
        if (typeof prev === 'function') prev();
        done();
      };
      try {
        capture.play(wavOut);
      } catch {
        done();
        return;
      }
      setTimeout(done, Math.max(5000, Math.ceil(wavOut.length / 32)));
    });
    if (!running || destroyed) return;
    // Applies after ANY speech (ack, progress, or completion) — previously
    // this only ran for completions, so a plain immediate answer left the
    // notch parked on 'speaking' forever once its audio finished. A finished
    // turn rests on 'listening' and stays there; the engine is still running.
    const stillWorking = turns.turns.some((t) => t.sawTask && !turnAllTerminal(t) && !t.completionQueued);
    if (phase !== 'capturing' && phase !== 'processing') {
      await setPhase(stillWorking ? 'working' : 'listening');
    }
  }

  function enqueueSpeech(text, meta) {
    const run = speechChain.then(() => playSpeech(text, meta));
    speechChain = run.then(() => {}, () => {});
    return run;
  }

  function handleTurnDecision(decision) {
    if (!decision || decision.action === 'ignore' || decision.action === 'tracked'
      || decision.action === 'ack' || decision.action === 'closed') {
      return;
    }
    if (decision.action === 'progress') {
      if (decision.text) {
        enqueueSpeech(decision.text, { progress: true, epoch: decision.turn && decision.turn.epoch });
      }
      if (decision.follow) handleTurnDecision(decision.follow);
      return;
    }
    if (decision.action === 'working') {
      const turn = decision.turn;
      if (turn) turn.wantWorking = true;
      if (turn && turn.ackQueued && !speaking
        && phase !== 'processing' && phase !== 'capturing' && phase !== 'speaking') {
        setPhase('working').catch(() => {});
      }
      return;
    }
    if (decision.action === 'complete') {
      const epoch = decision.turn && decision.turn.epoch;
      if (decision.text) {
        const turn = decision.turn;
        if (turn) turn.wantWorking = true;
        if (phase !== 'capturing' && phase !== 'speaking') {
          setPhase('working').catch(() => {});
        }
        enqueueCompletion(decision.text, { completion: true, epoch, displayText: decision.text });
      } else {
        publish('notice', { text: 'Could not speak the result' }).catch(() => {});
        if (phase !== 'capturing' && phase !== 'processing') {
          setPhase('listening').catch(() => {});
        }
      }
    }
  }

  async function summarizeCompletion(fullText) {
    if (!fetchImpl || !fullText) return { spoken: null, display: null };
    const ac = newAbort();
    const timer = setTimeout(() => {
      try { ac.abort(); } catch { /* ignore */ }
    }, SUMMARIZE_TIMEOUT_MS);
    try {
      const res = await fetchImpl(`${serverUrl}/summarize`, {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${token}`,
          'Content-Type': 'application/json',
          Accept: 'application/json',
        },
        body: JSON.stringify({ text: fullText, kind: 'completion' }),
        signal: ac.signal,
      });
      if (!res.ok) return { spoken: null, display: null };
      const j = await res.json();
      const spoken = j && typeof j.spoken === 'string' ? j.spoken.trim() : '';
      const display = j && typeof j.display === 'string' ? j.display.trim() : '';
      return { spoken: spoken || null, display: display || null };
    } catch {
      return { spoken: null, display: null };
    } finally {
      clearTimeout(timer);
      abortControllers.delete(ac);
    }
  }

  function enqueueCompletion(fullText, meta) {
    const run = speechChain.then(async () => {
      await waitUntilCanSpeak(meta);
      if (destroyed) return;
      if (phase !== 'capturing') await setPhase('working');
      let short = null;
      let display = null;
      try {
        const out = await summarizeCompletion(fullText);
        short = out.spoken;
        display = out.display;
      } catch { short = null; display = null; }
      const say = short || fullText;
      if (!say) {
        await publish('notice', { text: 'Could not speak the result' });
        return;
      }
      await playSpeech(say, { ...meta, completion: true, displayText: fullText, display });
    });
    speechChain = run.then(() => {}, () => {});
    return run;
  }

  function screenMetaFrom(obj) {
    const signal = obj && typeof obj.screen_context_signal === 'string'
      ? obj.screen_context_signal
      : null;
    const candidates = obj && Array.isArray(obj.screen_context_candidates)
      ? obj.screen_context_candidates
      : null;
    return { signal: signal || null, candidates };
  }

  /**
   * One POST of the voice ask. `turn` is the book entry already opened for
   * this utterance — a need_frames resubmit reuses it so the notch does not
   * show two turns. Returns { promise, abort }.
   */
  function postVoiceAsk(text, cid, card, turn, snip) {
    const body = screenTurn.bodyFor(text, { conversationId: cid || null, card: card || null, snip: snip || null });

    const ac = newAbort();
    const timer = setTimeout(() => {
      try { ac.abort(); } catch { /* ignore */ }
    }, ASK_TIMEOUT_MS);

    let settled = false;
    let resolveAnswer;
    let rejectAnswer;
    const answerReady = new Promise((resolve, reject) => {
      resolveAnswer = resolve;
      rejectAnswer = reject;
    });
    const screenMeta = { signal: null, candidates: null };
    const attachScreen = (obj) => {
      const meta = screenMetaFrom(obj);
      if (meta.signal) screenMeta.signal = meta.signal;
      if (meta.candidates) screenMeta.candidates = meta.candidates;
    };
    const pack = (value) => ({
      text: value.text,
      spoken: value.spoken || null,
      display: value.display || null,
      unconsumed: Array.isArray(value.unconsumed) ? value.unconsumed.filter((t) => typeof t === 'string' && t.trim()) : [],
      signal: screenMeta.signal,
      candidates: screenMeta.candidates,
    });

    const deliver = (value) => {
      if (settled) return;
      settled = true;
      resolveAnswer(pack(value));
    };
    const fail = (err) => {
      if (settled) return;
      settled = true;
      rejectAnswer(err);
    };

    // The brain keeps /ask/stream open for the whole background-task tail
    // (server.py _STREAM_TAIL_SECONDS). Speaking must happen on the answer
    // event itself — awaiting stream close is what made the acknowledgment
    // arrive only after the worker had already finished. The pump keeps
    // reading so task events on this stream still update the turn; the
    // caller is released as soon as the answer is known. Completion speech
    // comes from those task events and from /ws, not from stream close.
    const pump = (async () => {
      try {
        let res = await fetchImpl(`${serverUrl}/ask/stream`, {
          method: 'POST',
          headers: {
            Authorization: `Bearer ${token}`,
            'Content-Type': 'application/json',
            Accept: 'text/event-stream',
          },
          body: JSON.stringify(body),
          signal: ac.signal,
        });

        if (res.status === 404) {
          res = await fetchImpl(`${serverUrl}/ask`, {
            method: 'POST',
            headers: {
              Authorization: `Bearer ${token}`,
              'Content-Type': 'application/json',
              Accept: 'application/json',
            },
            body: JSON.stringify(body),
            signal: ac.signal,
          });
          if (!res.ok) {
            const t = await res.text().catch(() => '');
            throw new Error(`/ask ${res.status}: ${t.slice(0, 200)}`);
          }
          const j = await res.json();
          attachScreen(j);
          const full = String((j && (j.answer || j.text || j.response)) || '');
          const spoken = j && typeof j.spoken === 'string' ? j.spoken : null;
          const display = j && typeof j.display === 'string' ? j.display : null;
          deliver({
            text: full,
            spoken: spoken && spoken.trim() ? spoken.trim() : null,
            display: display && display.trim() ? display.trim() : null,
          });
          handleTurnDecision(turns.markStreamClosed(turn));
          return;
        }

        if (res.status === 401) {
          const e = new Error('not signed in (brain returned 401)');
          e.code = 'AUTH';
          throw e;
        }
        if (!res.ok) {
          const t = await res.text().catch(() => '');
          throw new Error(`/ask/stream ${res.status}: ${t.slice(0, 200)}`);
        }

        const reader = res.body && res.body.getReader ? res.body.getReader() : null;
        let answer = '';

        const takeEvent = (ev) => {
          const typ = ev.type || ev.kind;
          if (typ === 'activity') {
            // Raw worker/tool lines are internal. They used to be published
            // as the notch's "working — …" label and clipped. The working
            // surface is a dots indicator; it does not name tools.
            return;
          }
          if (typ === 'task') {
            handleTurnDecision(turns.note(turn, ev, { fromStream: true }));
            return;
          }
          if (typ === 'answer') {
            const full = ev.answer != null && String(ev.answer) !== ''
              ? String(ev.answer)
              : String(ev.text || '');
            answer = full;
            const spoken = typeof ev.spoken === 'string' && ev.spoken.trim()
              ? ev.spoken.trim()
              : null;
            const display = typeof ev.display === 'string' && ev.display.trim()
              ? ev.display.trim()
              : null;
            attachScreen(ev);
            deliver({ text: full, spoken, display, unconsumed: ev.unconsumed });
            return;
          }
          if (typ === 'error') {
            throw new Error(ev.message || ev.text || ev.error || 'brain error');
          }
          if (typ === 'done') {
            handleTurnDecision(turns.markStreamClosed(turn));
            return;
          }
          if (ev.answer && !answer) {
            answer = String(ev.answer);
            const spoken = typeof ev.spoken === 'string' && ev.spoken.trim()
              ? ev.spoken.trim()
              : null;
            const display = typeof ev.display === 'string' && ev.display.trim()
              ? ev.display.trim()
              : null;
            attachScreen(ev);
            deliver({ text: answer, spoken, display });
          }
        };

        if (!reader) {
          const textBody = await res.text();
          for (const line of textBody.split('\n')) {
            if (!line.startsWith('data:')) continue;
            const raw = line.slice(5).trim();
            if (!raw || raw === '[DONE]') continue;
            let ev;
            try { ev = JSON.parse(raw); } catch { continue; }
            takeEvent(ev);
          }
          if (!settled) deliver({ text: answer, spoken: null });
          handleTurnDecision(turns.markStreamClosed(turn));
          return;
        }

        const dec = new TextDecoder();
        let buf = '';
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buf += dec.decode(value, { stream: true });
          let idx;
          while ((idx = buf.indexOf('\n\n')) !== -1) {
            const chunk = buf.slice(0, idx);
            buf = buf.slice(idx + 2);
            for (const line of chunk.split('\n')) {
              if (!line.startsWith('data:')) continue;
              const raw = line.slice(5).trim();
              if (!raw || raw === '[DONE]' || raw.startsWith(':')) continue;
              let ev;
              try { ev = JSON.parse(raw); } catch { continue; }
              takeEvent(ev);
            }
          }
        }
        if (!settled) deliver({ text: answer, spoken: null });
        handleTurnDecision(turns.markStreamClosed(turn));
      } catch (err) {
        if (!settled) fail(err);
        handleTurnDecision(turns.markStreamClosed(turn));
      } finally {
        clearTimeout(timer);
        abortControllers.delete(ac);
      }
    })();
    void pump;
    return {
      promise: answerReady,
      abort() {
        try { ac.abort(); } catch { /* ignore */ }
      },
    };
  }

  async function askStream(text, askOpts) {
    if (!fetchImpl) throw new Error('fetch unavailable');
    const cid = await ensureConversation(text);
    // Open the turn BEFORE the request so a /ws "started" that races the
    // SSE tail still belongs to this question. A need_frames resubmit
    // reuses this same entry.
    const turn = turns.open(cid, turnEpoch);
    let card = askOpts && askOpts.screenContext ? askOpts.screenContext : null;
    const snip = askOpts && askOpts.screenSnip ? askOpts.screenSnip : null;

    const first = postVoiceAsk(text, cid, card, turn, snip);
    let got = await first.promise;
    const retry = got
      && got.signal === 'need_frames'
      && card
      && card.screen_related === true;
    if (!retry) return got;

    // One resubmit only. releaseFor encodes buffers the collector already
    // holds — it does not capture again.
    first.abort();
    let released = null;
    try {
      const ids = (got.candidates || [])
        .map((c) => (c && c.window_id != null ? c.window_id : null))
        .filter((id) => id != null);
      released = await screenTurn.releaseFor(ids);
    } catch {
      released = null;
    }
    if (!released || released.screen_related !== true) return got;
    const second = postVoiceAsk(text, cid, released, turn);
    return second.promise;
  }

  async function speak(text) {
    if (!fetchImpl || !text) return false;
    const ac = newAbort();
    const timer = setTimeout(() => {
      try { ac.abort(); } catch { /* ignore */ }
    }, SPEAK_TIMEOUT_MS);
    try {
      const res = await fetchImpl(`${serverUrl}/speak`, {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${token}`,
          'Content-Type': 'application/json',
          Accept: 'audio/wav',
        },
        body: JSON.stringify({ text }),
        signal: ac.signal,
      });
      if (!res.ok) {
        vlog(`speak failed: HTTP ${res.status}`);
        await publish('notice', { text: friendlyError('speak', res.status) });
        return false;
      }
      const ab = await res.arrayBuffer();
      if (!ab || ab.byteLength < 44) {
        vlog('speak failed: the server sent no audio');
        await publish('notice', { text: friendlyError('speak') });
        return false;
      }
      return Buffer.from(ab);
    } catch (err) {
      vlog(`speak failed: ${err && err.message ? err.message : err}`);
      await publish('notice', { text: friendlyError('speak', err) });
      return false;
    } finally {
      clearTimeout(timer);
      abortControllers.delete(ac);
    }
  }

  // ---- capture window / fake capture -----------------------------------

  function defaultCreateCapture(handlers) {
    let BrowserWindow;
    try {
      BrowserWindow = require('electron').BrowserWindow;
    } catch {
      return null;
    }
    if (!BrowserWindow) return null;

    const { ipcMain } = require('electron');
    const win = new BrowserWindow({
      show: false,
      width: 100,
      height: 100,
      skipTaskbar: true,
      webPreferences: {
        preload: path.join(DESKTOP_DIR, 'voice', 'capture-preload.js'),
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
        backgroundThrottling: false,
        // Hidden window, no user gesture ever reaches it: her replies must
        // still be allowed to play.
        autoplayPolicy: 'no-user-gesture-required',
      },
    });
    try { win.setMenuBarVisibility(false); } catch { /* ignore */ }

    const onPcm = (_e, payload) => {
      try {
        const samples = decodePcmPayload(payload);
        if (!samples) return;
        handlers.onPcm(samples);
      } catch { /* ignore */ }
    };
    const onErr = (_e, payload) => {
      handlers.onError(payload || {});
    };
    const onEnded = (_e, payload) => {
      handlers.onPlaybackEnded(payload || {});
    };
    const onReady = () => {
      handlers.onReady && handlers.onReady();
      return { ok: true };
    };

    ipcMain.on('voice-capture:pcm', onPcm);
    ipcMain.on('voice-capture:error', onErr);
    ipcMain.on('voice-capture:playback-ended', onEnded);
    ipcMain.handle('voice-capture:ready', onReady);

    win.loadFile(path.join(DESKTOP_DIR, 'voice', 'capture.html')).catch((err) => {
      handlers.onError({ message: err && err.message, code: 'LOAD' });
    });

    return {
      play(wavBuf) {
        if (win.isDestroyed()) return;
        win.webContents.send('voice-capture:play', { wav: wavBuf.buffer.slice(
          wavBuf.byteOffset, wavBuf.byteOffset + wavBuf.byteLength
        ) });
      },
      stopPlayback() {
        if (win.isDestroyed()) return;
        win.webContents.send('voice-capture:stop-playback');
      },
      startMic() {
        if (win.isDestroyed()) return;
        win.webContents.send('voice-capture:start-mic');
      },
      stopMic() {
        if (win.isDestroyed()) return;
        win.webContents.send('voice-capture:stop-mic');
      },
      destroy() {
        try { ipcMain.removeListener('voice-capture:pcm', onPcm); } catch { /* ignore */ }
        try { ipcMain.removeListener('voice-capture:error', onErr); } catch { /* ignore */ }
        try { ipcMain.removeListener('voice-capture:playback-ended', onEnded); } catch { /* ignore */ }
        try { ipcMain.removeHandler('voice-capture:ready'); } catch { /* ignore */ }
        try {
          if (!win.isDestroyed()) {
            win.removeAllListeners();
            win.destroy();
          }
        } catch { /* ignore */ }
      },
    };
  }

  // ---- utterance / wake loop -------------------------------------------

  function beginUtterance(leadIn, speakerLevel, meta) {
    // Default seed is 0. Callers must not pass the wake-word peak: that peak
    // floors the endpointer for the whole utterance and a quieter command
    // after it is classified as silence.
    const seed = speakerLevel || 0;
    const endpointer = new Endpointer(30, seed);
    const frames = [];
    if (leadIn && leadIn.length) {
      // Feed lead-in through the endpointer in 30ms blocks so it seeds properly.
      const i16 = new Int16Array(
        leadIn.buffer,
        leadIn.byteOffset,
        Math.floor(leadIn.byteLength / 2)
      );
      for (let i = 0; i + BLOCK_SAMPLES <= i16.length; i += BLOCK_SAMPLES) {
        const block = i16.subarray(i, i + BLOCK_SAMPLES);
        const energy = rms(block);
        const d = endpointer.feed(block, energy);
        if (d === Endpointer.KEEP || d === Endpointer.STOP) {
          frames.push(Buffer.from(block.buffer, block.byteOffset, block.byteLength));
        }
      }
    }
    utterance = {
      endpointer,
      frames,
      startedAt: Date.now(),
      maxMs: opts.maxUtteranceMs || MAX_UTTERANCE_S * 1000,
      seed,
      // How this capture started: { score, during: 'idle'|'processing'|'speaking' }
      // for a wake, { followUp: true } for the listen-again after a bare "aanya".
      meta: meta || {},
    };
  }

  function finishUtterance() {
    const u = utterance;
    utterance = null;
    if (!u || !u.frames.length) return null;
    return Buffer.concat(u.frames);
  }

  function resetBarge() {
    bargeRun = 0;
    bargeResiduals = [];
    bargeArmedAt = 0;
  }

  function armBarge() {
    bargeRun = 0;
    bargeResiduals = [];
    bargeArmedAt = Date.now();
  }

  function pushPreRoll(samples) {
    const copy = Buffer.from(samples.buffer, samples.byteOffset, samples.byteLength);
    preRoll.push(copy);
    while (preRoll.length > PRE_ROLL_BLOCKS) preRoll.shift();
  }

  function preRollBuffer() {
    if (!preRoll.length) return Buffer.alloc(0);
    return Buffer.concat(preRoll);
  }

  /**
   * Residual floor is the echo that AEC did not remove, not the user's voice.
   * Blocks that already clear the bar are left out so a real interruption
   * cannot ratchet the floor up above itself.
   */
  function bargeBar() {
    const floor = bargeResiduals.length
      ? percentile(bargeResiduals, BARGE_RESIDUAL_PERCENTILE)
      : 0;
    return Math.max(BARGE_MIN_RMS, floor * BARGE_RESIDUAL_MULT);
  }

  function noteResidual(energy) {
    bargeResiduals.push(energy);
    if (bargeResiduals.length > BARGE_RESIDUAL_WINDOW) bargeResiduals.shift();
  }

  async function confirmBarge() {
    // Phase is assigned synchronously inside setPhase, before any await, and
    // we wait for it to finish BEFORE cutting playback — so the ended
    // callback sees 'capturing' and cannot park the notch on 'listening'.
    await setPhase('capturing');
    speaking = false;
    if (scorer) scorer.setSpeaking(false);
    beginUtterance(preRollBuffer(), 0);
    try {
      if (capture && typeof capture.stopPlayback === 'function') capture.stopPlayback();
    } catch { /* ignore */ }
    const fin = finishCurrentSpeech;
    if (fin) fin();
    resetBarge();
  }

  /**
   * While she is playing audio, decide from the AEC'd stream whether the
   * user has started talking. One block above the bar is not enough.
   */
  async function maybeBarge(block) {
    const energy = rms(block);
    const bar = bargeBar();
    const hot = looksLikeSpeech(block) && energy >= bar;
    if (!hot) {
      noteResidual(energy);
      bargeRun = 0;
      return;
    }
    const armed = bargeArmedAt && (Date.now() - bargeArmedAt) >= BARGE_ARM_MS;
    if (!armed) {
      bargeRun = 0;
      return;
    }
    bargeRun += 1;
    if (bargeRun < BARGE_MIN_BLOCKS) return;
    await confirmBarge();
  }

  /**
   * Serialize the single capture pipeline. handlePcm awaits (level, scoring,
   * transcription) while blocks keep arriving every 30 ms.
   */
  function enqueuePcm(samples) {
    const block = new Int16Array(samples);
    const enqueuedAt = Date.now();
    const run = pcmChain.then(() => handlePcm(block, enqueuedAt));
    pcmChain = run.then(() => {}, () => {});
    return run;
  }

  /** Notch level meter — fire-and-forget and thinned, never awaited by the mic loop. */
  function publishLevel(block) {
    levelTick += 1;
    if (levelTick % LEVEL_EVERY_N_BLOCKS !== 0) return;
    publish('level', { rms: rms(block) }).catch(() => {});
  }

  /** Echo bar while she talks: her own residual, measured on this stream. */
  function echoWakeBar() {
    const floor = bargeResiduals.length ? percentile(bargeResiduals, BARGE_RESIDUAL_PERCENTILE) : 0;
    return floor * ECHO_WAKE_MULT;
  }

  /** Stop her mid-sentence because the user said "aanya". The reply is not replayed. */
  function interruptSpeech() {
    if (!speaking) return;
    vlog('interrupted — stopping her reply');
    supersededThrough = Math.max(supersededThrough, currentSpeechEpoch || 0);
    speaking = false;
    currentSpeech = null;
    resetBarge();
    try {
      if (capture && typeof capture.stopPlayback === 'function') capture.stopPlayback();
    } catch { /* ignore */ }
    // The capture window does not report "ended" for a stopped clip; release
    // the waiting reply now so the next one is not held for the old clip's length.
    const fin = finishCurrentSpeech;
    if (fin) fin();
  }

  /**
   * The mic loop. It must never wait on a turn (brain request, speech): a turn
   * runs on its own, and every 30ms block here is handled live. Waiting on the
   * turn used to queue seconds of audio and replay it afterwards, which woke on
   * her own voice and pushed the noise floor above the user's voice.
   */
  async function handlePcm(samples, enqueuedAt) {
    if (!running || destroyed) return;
    const block = samples instanceof Int16Array ? samples : new Int16Array(samples);
    lastPcmAt = Date.now();
    // Same 2s ring for the wake lead-in and the barge lead-in. One stream,
    // so this is the audio the scorer just saw.
    pushPreRoll(block);
    pcmBlocks += 1;
    if (Date.now() - lastBeat >= 60000) {
      const secs = Math.round((Date.now() - lastBeat) / 1000);
      vlog(`mic alive: ${pcmBlocks} blocks in ${secs}s · phase ${phase}${speaking ? ' · speaking' : ''}${utterance ? ' · capturing' : ''}`
        + (activeAsks ? ` · ${activeAsks} turn(s) thinking` : '')
        + (scorer ? ` · room level ${Math.round(scorer.ambient)} · wake needs peak ≥ ${Math.round(scorer.minPeak)}` : ''));
      pcmBlocks = 0;
      lastBeat = Date.now();
    }
    publishLevel(block);

    if (utterance) {
      await feedOpenUtterance(block);
      return;
    }

    if (speaking) {
      if (bargeMode === 'energy') {
        // Legacy: any loud speech interrupts. AANYA_VOICE_BARGE=energy.
        await maybeBarge(block);
        return;
      }
      const energy = rms(block);
      noteResidual(energy);
      if (bargeMode === 'off') return;
      // She is saying her own name: her voice and yours can't be told apart.
      if (speechMentionsName(currentSpeech)) return;
    }

    if (!scorer) return;
    const stale = enqueuedAt && (Date.now() - enqueuedAt) > STALE_BLOCK_MS;
    if (stale) {
      if (!backlogNoted) {
        backlogNoted = true;
        vlog('mic audio arrived late — not scoring stale audio for the wake word');
      }
      return;
    }
    backlogNoted = false;

    let result;
    try {
      result = await scorer.feed(block, { learnAmbient: !speaking });
    } catch {
      return;
    }
    if (result && !result.fired && result.reason === 'too quiet' && Date.now() - lastCandidateLog > 1500) {
      lastCandidateLog = Date.now();
      vlog(`heard something wake-like (score ${result.score.toFixed(2)}) but too quiet: peak ${Math.round(result.peak)} < needed ${Math.round(result.floor)} — speak a bit louder or closer`);
    }
    if (!result || !result.fired) return;

    const during = speaking ? 'speaking' : (activeAsks > 0 ? 'processing' : 'idle');
    if (speaking) {
      const bar = echoWakeBar();
      if (result.score < SPEAKING_WAKE_MIN_SCORE || result.peak < bar) {
        vlog(`ignored a wake during her reply (score ${result.score.toFixed(2)}, peak ${Math.round(result.peak)} vs echo bar ${Math.round(bar)})`);
        return;
      }
      interruptSpeech();
    }

    followUp = false;
    vlog(`wake word${result.weak ? ' (single frame — will confirm from the words)' : ''}: score ${result.score.toFixed(2)} · peak ${Math.round(result.peak)} (needed ${Math.round(result.floor || 0)})${during !== 'idle' ? ` · while ${during}` : ''}`);
    await setPhase('capturing');
    try { screenTurn.onWake(); } catch { /* ignore */ }
    // Room seed, never result.peak. The pre-roll still carries the first word.
    beginUtterance(preRollBuffer(), 0, { score: result.score, during, weak: !!result.weak });
  }

  /** Run one finished utterance as its own task. The mic loop does not wait for it. */
  function startTurn(pcm, meta) {
    processUtterance(pcm, meta).catch((err) => {
      vlog(`turn failed: ${err && err.message ? err.message : err}`);
    });
  }

  async function feedOpenUtterance(samples) {
    const energy = rms(samples);
    const d = utterance.endpointer.feed(samples, energy);
    if (d === Endpointer.WAITING) return;
    if (d === Endpointer.GAVE_UP) {
      utterance = null;
      try { screenTurn.discard(); } catch { /* ignore */ }
      if (running && !destroyed) {
        try { screenTurn.arm(); } catch { /* ignore */ }
      }
      vlog('no speech after the wake word — back to waiting (say "aanya" and the command together, or pause briefly then speak)');
      await publish('notice', { text: 'heard the wake word but no command' });
      await setPhase('listening');
      return;
    }
    utterance.frames.push(Buffer.from(
      samples.buffer, samples.byteOffset, samples.byteLength
    ));
    const elapsed = Date.now() - utterance.startedAt;
    if (d === Endpointer.STOP || elapsed >= utterance.maxMs) {
      const meta = utterance.meta;
      const pcm = finishUtterance();
      startTurn(pcm, meta);
    }
  }

  async function ingestWsEvent(ev) {
    try {
      handleTurnDecision(turns.noteWs(ev));
    } catch {
      /* a bad frame must not break the socket */
    }
  }

  /** Where the notch rests when this turn has nothing more to show. */
  function restingPhase() {
    const working = turns.turns.some((t) => t.sawTask && !turnAllTerminal(t) && !t.completionQueued);
    if (working) return 'working';
    if (activeAsks > 0) return 'processing';
    return 'listening';
  }

  async function settle() {
    if (!running || destroyed) return;
    if (phase === 'capturing' || phase === 'speaking') return;
    await setPhase(restingPhase());
  }

  /**
   * One spoken utterance → transcript → (verify the wake) → a turn.
   * `meta` says how the capture began; see beginUtterance. Direct callers
   * (tests, the follow-up) may omit it and are treated as trusted.
   */
  async function processUtterance(pcm, meta = {}) {
    let ownsScreenTurn = true;
    try {
      if (!pcm || pcm.length < Math.floor(SAMPLE_RATE * MIN_UTTERANCE_S) * 2) {
        await publish('notice', { text: 'heard the wake word but no command' });
        await settle();
        return;
      }
      await setPhase('processing');
      const wav = encodeWav(pcm);
      let text = '';
      try {
        text = await transcribe(wav);
      } catch (err) {
        vlog(`transcription failed: ${err && err.message ? err.message : err}`);
        await publish('notice', { text: friendlyError('transcribe', err) });
        await settle();
        return;
      }

      const found = findWakeWord(text);
      let command;
      if (found) {
        command = found.command;
      } else if (meta.followUp || meta.score == null) {
        command = text;
      } else if (!meta.weak && meta.score >= TRUSTED_WAKE_SCORE && (meta.during || 'idle') === 'idle') {
        // A confident acoustic wake whose transcript simply missed the word.
        command = text;
      } else {
        // Two-stage check failed: the detector fired, but what was actually said
        // has no "aanya" in it. Treat it as a false wake and say nothing.
        vlog(`ignored a likely false wake (score ${Number(meta.score).toFixed(2)}${meta.during && meta.during !== 'idle' ? `, while ${meta.during}` : ''})${logTranscripts ? `: heard ${JSON.stringify(text)}` : ''}`);
        await settle();
        return;
      }
      if (logTranscripts) {
        vlog(`heard: ${JSON.stringify(text)}${command !== text ? ` → command ${JSON.stringify(command)}` : ''}`);
      } else {
        vlog(`heard ${text.split(/\s+/).filter(Boolean).length} words`);
      }

      if (!command) {
        if (found && !followUp && running && !destroyed) {
          // Only the wake word was heard (a pause before the command). Keep the
          // microphone open for the command itself rather than dropping the turn.
          followUp = true;
          startFollowUp = true;
          vlog('wake word only — listening for the command');
          return;
        }
        await publish('notice', { text: 'heard the wake word but no command' });
        await settle();
        return;
      }
      followUp = false;

      // Interruption while the brain is still working on an earlier request:
      // add it to that turn (like typing into Claude Code while it works)
      // rather than starting a second, competing one.
      if (activeAsks > 0 && activeAskCid) {
        const queued = await injectIntoRunning(activeAskCid, command);
        if (queued) {
          vlog('added to the request already in progress');
          await publish('transcript', { text: command });
          await publish('notice', { text: 'Got it — adding that' });
          await settle();
          return;
        }
      }
      ownsScreenTurn = false;
      await runCommand(command, { fromVoice: true });
    } finally {
      // Every path, including transcription failure, empty audio, "no command",
      // a dropped false wake and a throw. Leave the screen state alone when a
      // NEWER capture has already started (an interruption mid-turn).
      if (ownsScreenTurn && !utterance) {
        try { screenTurn.discard(); } catch { /* ignore */ }
        if (running && !destroyed) {
          try { screenTurn.arm(); } catch { /* ignore */ }
        }
      }
      // Wake word heard alone: reopen capture for the command. Done here, not
      // after the try/finally, because the early `return`s above skip anything
      // that follows this block.
      if (startFollowUp) {
        startFollowUp = false;
        if (running && !destroyed && !utterance) {
          await setPhase('capturing');
          // The annotation trail starts with the command, like any other wake.
          try { screenTurn.onWake(); } catch { /* ignore */ }
          beginUtterance(null, 0, { followUp: true });
        }
      }
    }
  }

  /** A command that becomes a brain turn: screen context, ask, speak, leftovers. */
  async function runCommand(command, cmdOpts = {}) {
    let askCounted = false;
    try {
      await publish('transcript', { text: command });

      // Snip fast path first: ONE annotated screenshot, no OCR/AX/windows. Any
      // failure (or snip mode off) falls back to the card path; a card is
      // never sent alongside a snip. Only for what was just spoken.
      let snip = null;
      let card = null;
      if (cmdOpts.fromVoice) {
        try {
          if (typeof screenTurn.onUtteranceEndSnip === 'function') {
            snip = await screenTurn.onUtteranceEndSnip(command);
          }
        } catch { snip = null; }
        if (!snip) {
          try { card = await screenTurn.onUtteranceEnd(command); } catch { card = null; }
        }
      }

      turnEpoch += 1;
      const epoch = turnEpoch;
      let answer = '';
      let spoken = null;
      let display = null;
      let leftovers = [];
      try {
        const cid = await ensureConversation(command);
        activeAsks += 1;
        askCounted = true;
        askingEpochs.add(epoch);
        activeAskCid = cid;
        const got = await askStream(command, { screenContext: card, screenSnip: snip });
        if (got && typeof got === 'object') {
          answer = String(got.text || '');
          spoken = got.spoken || null;
          display = got.display || null;
          leftovers = Array.isArray(got.unconsumed) ? got.unconsumed : [];
        } else {
          answer = String(got || '');
        }
      } catch (err) {
        vlog(`request failed: ${err && err.message ? err.message : err}`);
        await publish('notice', { text: friendlyError('ask', err) });
        answer = 'Sorry, something went wrong.';
        spoken = null;
        display = null;
      } finally {
        askingEpochs.delete(epoch);
        if (askCounted) {
          activeAsks = Math.max(0, activeAsks - 1);
          askCounted = false;
          if (activeAsks === 0) activeAskCid = null;
        }
      }

      // The turn askStream opened is the newest one. Queue the acknowledgment
      // BEFORE any completion so a worker that already finished cannot speak
      // over "On it". The published answer is the full text. TTS gets the
      // brain's spoken form when it produced one.
      const turn = turns.turns[turns.turns.length - 1];
      if (turn) turn.epoch = epoch;
      const early = turn ? turns.markAckQueued(turn) : null;

      if (answer) {
        await publish('answer', { text: answer, ...(display ? { display } : {}) });
        const ackJob = enqueueSpeech(speechForAnswer(answer, spoken), { ack: true, epoch });
        if (early && early.action === 'complete') handleTurnDecision(early);
        await ackJob;
      } else if (early && early.action === 'complete') {
        handleTurnDecision(early);
      }

      // Things the user added mid-turn that the brain never got to read: send
      // them now as the next turn, so nothing said is dropped.
      if (leftovers.length && running && !destroyed) {
        vlog(`following up with what you added while it was finishing (${leftovers.length})`);
        await runCommand(leftovers.join('\n'), {});
        return;
      }

      if (running && turn && turn.sawTask && (!turnAllTerminal(turn) || turn.completionQueued)) {
        if (phase !== 'speaking' && phase !== 'capturing') await setPhase('working');
      } else if (
        running && (!turn || !turn.sawTask)
        && phase !== 'speaking' && phase !== 'capturing'
      ) {
        // A barge-in during this answer has already moved the notch to
        // 'capturing'. Don't pull it back to 'listening' when playback ends.
        await setPhase(restingPhase());
      }
    } finally {
      if (cmdOpts.fromVoice && !utterance) {
        try { screenTurn.discard(); } catch { /* ignore */ }
        if (running && !destroyed) {
          try { screenTurn.arm(); } catch { /* ignore */ }
        }
      }
    }
  }

  /** Watchdog: the mic stream must keep delivering audio while voice is on. */
  function checkMic() {
    if (!running || destroyed || !capture || micBlocked) return;
    if (!lastPcmAt) { lastPcmAt = Date.now(); return; }
    if (Date.now() - lastPcmAt < MIC_SILENT_MS) { micRestarts = 0; return; }
    micRestarts += 1;
    lastPcmAt = Date.now();
    if (micRestarts <= MIC_RESTART_LIMIT) {
      vlog(`no microphone audio for ${MIC_SILENT_MS / 1000}s — restarting the mic (${micRestarts}/${MIC_RESTART_LIMIT})`);
      try { capture.stopMic && capture.stopMic(); } catch { /* ignore */ }
      try { capture.startMic && capture.startMic(); } catch { /* ignore */ }
      return;
    }
    vlog('mic still silent — rebuilding the capture window');
    micRestarts = 0;
    rebuildCapture();
  }

  let captureHandlers = null;
  function rebuildCapture() {
    if (!captureHandlers) return;
    try {
      if (capture) {
        try { capture.stopMic && capture.stopMic(); } catch { /* ignore */ }
        try { capture.destroy && capture.destroy(); } catch { /* ignore */ }
      }
    } catch { /* ignore */ }
    const createCap = opts.createCapture || defaultCreateCapture;
    capture = createCap(captureHandlers);
    try { capture && capture.startMic && capture.startMic(); } catch { /* ignore */ }
  }

  // ---- public API ------------------------------------------------------

  async function start(startOpts = {}) {
    if (running) return status();
    const gen = ++startGen;
    const overtaken = () => gen !== startGen;
    destroyed = false;
    micBlocked = false;
    userDataPath = startOpts.userDataPath || userDataPath || resolveUserData();
    // conversationId deliberately not restored from disk: a new boot is a new session.

    const creds = resolveCredentials({
      serverUrl: startOpts.serverUrl,
      token: startOpts.token,
      userDataPath,
    });
    serverUrl = creds.serverUrl;
    token = creds.token;

    if (!token) {
      setStatus('unavailable', 'Not signed in — sign in so aanya can reach the brain.');
      await publish('state', { phase: 'unavailable' });
      return status();
    }
    if (!modelsPresent(startOpts.modelsDir || opts.modelsDir || wakeModelsDir())) {
      setStatus('unavailable', 'Wake-word models missing from the app bundle.');
      await publish('state', { phase: 'unavailable' });
      return status();
    }

    setStatus('connecting', 'starting voice engine');
    const modelsDirForScorer = startOpts.modelsDir || opts.modelsDir;
    let scorerErrors = [];
    const makeScorer = () => createWakeScorer({
      modelsDir: modelsDirForScorer,
      onError: (err) => {
        // Keep looping. A scorer that keeps failing would leave her silently
        // deaf, so after a burst of errors it is rebuilt from the model files.
        const now = Date.now();
        scorerErrors = scorerErrors.filter((t) => now - t < 30000);
        scorerErrors.push(now);
        vlog(`wake model error: ${err && err.message ? err.message : err}`);
        if (scorerErrors.length >= 5 && running && !destroyed) {
          scorerErrors = [];
          vlog('wake model keeps failing — reloading it');
          const fresh = makeScorer();
          fresh.ensureSessions().then(() => {
            const old = scorer;
            scorer = fresh;
            try { if (old) old.destroy(); } catch { /* ignore */ }
          }).catch((e2) => vlog(`wake model reload failed: ${e2 && e2.message ? e2.message : e2}`));
        }
        if (state === 'connected') {
          setStatus('connected', `wake scorer warning: ${err && err.message ? err.message : err}`);
        }
      },
    });
    let freshScorer = null;
    try {
      freshScorer = makeScorer();
      scorer = freshScorer;
      await freshScorer.ensureSessions();
    } catch (err) {
      if (overtaken()) {
        try { freshScorer && freshScorer.destroy(); } catch { /* ignore */ }
        return status();
      }
      const code = err && err.code;
      const msg = code === 'RUNTIME_MISSING'
        ? 'Wake-word runtime unavailable (onnxruntime-node failed to load).'
        : code === 'MODELS_MISSING'
          ? 'Wake-word models missing from the app bundle.'
          : `Wake-word failed to load: ${err && err.message ? err.message : err}`;
      vlog(msg);
      setStatus('unavailable', msg);
      scorer = null;
      await publish('state', { phase: 'unavailable' });
      return status();
    }
    if (overtaken()) {
      // stop() ran while the wake model was loading: leave the mic closed.
      try { freshScorer.destroy(); } catch { /* ignore */ }
      if (scorer === freshScorer) scorer = null;
      return status();
    }

    const handlers = {
      onPcm: (samples) => enqueuePcm(samples),
      onError: async (payload) => {
        const code = payload && payload.code;
        if (code === 'PLAYBACK') {
          // Her reply could not play; playback-ended already released the
          // turn. Not a microphone problem — the engine keeps listening.
          vlog(`playback failed: ${(payload && payload.message) || 'unknown'}`);
          return;
        }
        vlog(`microphone error (${code || 'unknown'}): ${(payload && payload.message) || ''}`);
        let detail = 'The microphone stopped working.';
        let notice = "Can't hear you \u00b7 check the mic";
        if (code === 'NotAllowedError') {
          detail = 'Microphone access denied. Enable it in System Settings → Privacy & Security → Microphone.';
          notice = 'Microphone is off for aanya';
          micBlocked = true;
        } else if (code === 'NotFoundError') {
          detail = 'No microphone found.';
          notice = 'No microphone found';
          micBlocked = true;
        }
        setStatus('unavailable', detail, { micDenied: code === 'NotAllowedError', micMissing: code === 'NotFoundError' });
        await publish('notice', { text: notice });
        await publish('state', { phase: 'unavailable' });
      },
      onPlaybackEnded: () => {
        if (capture && typeof capture._onPlaybackEnded === 'function') {
          try { capture._onPlaybackEnded(); } catch { /* ignore */ }
        }
      },
      onReady: () => {
        // The capture window opened the mic: whatever went wrong before (a
        // denial since fixed, a rebuilt window) is over.
        micBlocked = false;
        lastPcmAt = 0;
        if (running && !destroyed && state !== 'connected') {
          setStatus('connected', 'built-in voice engine');
        }
      },
    };

    captureHandlers = handlers;
    const createCap = opts.createCapture || defaultCreateCapture;
    capture = createCap(handlers);
    if (!capture) {
      // Allow tests to inject a fake; in production this means no Electron.
      if (!opts.createCapture) {
        setStatus('unavailable', 'Could not open the capture window.');
        await publish('state', { phase: 'unavailable' });
        return status();
      }
    }

    running = true;
    try { screenTurn.arm(); } catch { /* ignore */ }
    setStatus('connected', 'built-in voice engine');
    await setPhase('listening');
    if (capture && typeof capture.startMic === 'function') {
      try { capture.startMic(); } catch { /* ignore */ }
    }
    lastPcmAt = 0;
    micRestarts = 0;
    if (!micWatch && opts.micWatchdog !== false) {
      micWatch = setInterval(checkMic, 1000);
      if (micWatch && typeof micWatch.unref === 'function') micWatch.unref();
    }
    return status();
  }

  async function stop() {
    startGen += 1;
    running = false;
    speaking = false;
    currentSpeech = null;
    activeAsks = 0;
    activeAskCid = null;
    if (micWatch) { clearInterval(micWatch); micWatch = null; }
    resetBarge();
    preRoll.length = 0;
    try { screenTurn.stop(); } catch { /* ignore */ }
    utterance = null;
    abortAll();
    try {
      if (capture) {
        try { capture.stopPlayback && capture.stopPlayback(); } catch { /* ignore */ }
        try { capture.stopMic && capture.stopMic(); } catch { /* ignore */ }
        try { capture.destroy && capture.destroy(); } catch { /* ignore */ }
      }
    } catch { /* ignore */ }
    capture = null;
    try { if (scorer) scorer.destroy(); } catch { /* ignore */ }
    scorer = null;
    phase = 'idle';
    setStatus('disconnected', 'stopped');
    try { await publish('state', { phase: 'idle' }); } catch { /* ignore */ }
    destroyed = true;
    return status();
  }

  function status() {
    return {
      running,
      state,
      detail: reason,
      phase,
      reason,
      serverUrl,
      hasToken: !!token,
      engine: state === 'connected' ? 'connected'
        : state === 'connecting' ? 'connecting'
          : state === 'unavailable' ? 'unavailable'
            : 'disconnected',
    };
  }

  /** Test helpers — feed a PCM block / force phase without a mic. */
  return {
    start,
    stop,
    status,
    publish,
    encodeWav,
    stripWakeWord,
    handlePcm,
    beginUtterance,
    finishUtterance,
    processUtterance,
    runCommand,
    interruptSpeech,
    ingestWsEvent,
    setPhase,
    _setSpeaking(v) {
      speaking = !!v;
      if (scorer) scorer.setSpeaking(speaking);
      if (speaking) armBarge();
      else resetBarge();
    },
    _debug() {
      let utteranceBytes = 0;
      let lastFrame = null;
      if (utterance && utterance.frames.length) {
        for (const f of utterance.frames) utteranceBytes += f.length;
        lastFrame = utterance.frames[utterance.frames.length - 1];
      }
      return {
        speaking,
        bargeRun,
        bargeBar: bargeBar(),
        bargeAgeMs: bargeArmedAt ? (Date.now() - bargeArmedAt) : 0,
        residualCount: bargeResiduals.length,
        preRollBlocks: preRoll.length,
        preRollBytes: preRoll.reduce((n, b) => n + b.length, 0),
        lastPreRoll: preRoll.length ? preRoll[preRoll.length - 1] : null,
        seed: utterance ? utterance.seed : 0,
        threshold: utterance ? utterance.endpointer.threshold() : 0,
        utteranceFrames: utterance ? utterance.frames.length : 0,
        utteranceBytes,
        lastFrame,
        hasUtterance: !!utterance,
      };
    },
    get phase() { return phase; },
    get activeAsks() { return activeAsks; },
    get speakingNow() { return speaking; },
    get _turnCount() { return turns.turns.length; },
    get scorer() { return scorer; },
    get conversationId() { return conversationId; },
    on: bus.on.bind(bus),
    constants: {
      SAMPLE_RATE,
      BLOCK_SAMPLES,
      PRE_ROLL_BLOCKS,
      BARGE_ARM_MS,
      BARGE_MIN_RMS,
      BARGE_RESIDUAL_WINDOW,
      BARGE_RESIDUAL_PERCENTILE,
      BARGE_RESIDUAL_MULT,
      BARGE_MIN_BLOCKS,
    },
  };
}

module.exports = {
  createVoiceEngine,
  encodeWav,
  stripWakeWord,
  findWakeWord,
  speechMentionsName,
  resolveCredentials,
  loadConversationId,
  saveConversationId,
  decodePcmPayload,
  SAMPLE_RATE,
  BLOCK_SAMPLES,
  PRE_ROLL_BLOCKS,
  BARGE_ARM_MS,
  BARGE_MIN_RMS,
  BARGE_RESIDUAL_WINDOW,
  BARGE_RESIDUAL_PERCENTILE,
  BARGE_RESIDUAL_MULT,
  BARGE_MIN_BLOCKS,
};
