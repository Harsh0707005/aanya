'use strict';

/**
 * Built-in Electron voice engine: mic + wake + endpointing in main,
 * STT / brain / TTS via the remote aanya-server.
 *
 * See VOICE_IN_DMG.md. One echo-cancelled mic (AGC off). The wake scorer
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
  let pcmBlocks = 0;
  // Said just "aanya": listen once more for the command instead of giving up.
  let followUp = false;
  let startFollowUp = false;
  let lastBeat = Date.now();
  let lastCandidateLog = 0;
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

  function setStatus(next, detail) {
    state = next;
    reason = detail || '';
    try { onStatus({ state, detail: reason }); } catch { /* ignore */ }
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
        throw new Error(`/transcribe ${res.status}: ${t.slice(0, 200)}`);
      }
      const j = await res.json();
      return String((j && j.text) || '').trim();
    } finally {
      clearTimeout(timer);
      abortControllers.delete(ac);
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
      const newer = mine && turnEpoch > mine;
      if (newer && (phase === 'capturing' || phase === 'processing' || phase === 'speaking')) {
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
    if (scorer) scorer.setSpeaking(true);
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
        speaking = false;
        if (scorer) scorer.setSpeaking(false);
        resolve();
      };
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
            deliver({ text: full, spoken, display });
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
      if (res.status === 404) {
        await publish('notice', { text: 'Voice playback unavailable (no /speak on this server)' });
        return false;
      }
      if (!res.ok) {
        await publish('notice', { text: `Could not speak the answer (${res.status})` });
        return false;
      }
      const ab = await res.arrayBuffer();
      if (!ab || ab.byteLength < 44) {
        await publish('notice', { text: 'Could not speak the answer (empty audio)' });
        return false;
      }
      return Buffer.from(ab);
    } catch (err) {
      await publish('notice', {
        text: `Could not speak the answer (${err && err.message ? err.message : 'error'})`,
      });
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

  function beginUtterance(leadIn, speakerLevel) {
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
      maxMs: MAX_UTTERANCE_S * 1000,
      seed,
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
    const run = pcmChain.then(() => handlePcm(block));
    pcmChain = run.then(() => {}, () => {});
    return run;
  }

  async function handlePcm(samples) {
    if (!running || destroyed) return;
    const block = samples instanceof Int16Array ? samples : new Int16Array(samples);
    // Same 2s ring for the wake lead-in and the barge lead-in. One stream,
    // so this is the audio the scorer just saw.
    pushPreRoll(block);
    pcmBlocks += 1;
    if (Date.now() - lastBeat >= 60000) {
      const secs = Math.round((Date.now() - lastBeat) / 1000);
      vlog(`mic alive: ${pcmBlocks} blocks in ${secs}s · phase ${phase}${speaking ? ' · speaking' : ''}${utterance ? ' · capturing' : ''}`
        + (scorer ? ` · room level ${Math.round(scorer.ambient)} · wake needs peak ≥ ${Math.round(scorer.minPeak)}` : ''));
      pcmBlocks = 0;
      lastBeat = Date.now();
    }

    if (speaking) {
      // Scorer stays muted for the whole playback (setSpeaking(true) when
      // speech starts). Barge-in runs on this same echo-cancelled stream.
      await maybeBarge(block);
      return;
    }

    if (utterance) {
      try {
        await publish('level', { rms: rms(block) });
      } catch { /* ignore */ }
      await feedOpenUtterance(block);
      return;
    }

    try {
      await publish('level', { rms: rms(block) });
    } catch { /* ignore */ }

    if (!scorer) return;
    let result;
    try {
      result = await scorer.feed(block);
    } catch {
      return;
    }
    if (result && !result.fired && result.reason === 'too quiet' && Date.now() - lastCandidateLog > 1500) {
      lastCandidateLog = Date.now();
      vlog(`heard something wake-like (score ${result.score.toFixed(2)}) but too quiet: peak ${Math.round(result.peak)} < needed ${Math.round(result.floor)} — speak a bit louder or closer`);
    }
    if (!result || !result.fired) return;

    followUp = false;
    vlog(`wake word: score ${result.score.toFixed(2)} · peak ${Math.round(result.peak)} (needed ${Math.round(result.floor)})`);
    await setPhase('capturing');
    try { screenTurn.onWake(); } catch { /* ignore */ }
    // Room seed, never result.peak. The pre-roll still carries the first word.
    beginUtterance(preRollBuffer(), 0);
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
      const pcm = finishUtterance();
      await processUtterance(pcm);
    }
  }

  async function ingestWsEvent(ev) {
    try {
      handleTurnDecision(turns.noteWs(ev));
    } catch {
      /* a bad frame must not break the socket */
    }
  }

  async function processUtterance(pcm) {
    try {
    if (!pcm || pcm.length < Math.floor(SAMPLE_RATE * MIN_UTTERANCE_S) * 2) {
      await publish('notice', { text: 'heard the wake word but no command' });
      await setPhase('listening');
      return;
    }
    await setPhase('processing');
    const wav = encodeWav(pcm);
    let text = '';
    try {
      text = await transcribe(wav);
    } catch (err) {
      const msg = err && err.code === 'AUTH'
        ? 'Not signed in — sign in to talk to aanya.'
        : `Transcription failed: ${err && err.message ? err.message : err}`;
      await publish('notice', { text: msg });
      await setPhase('listening');
      return;
    }
    const stripped = stripWakeWord(text);
    const command = stripped != null ? stripped : text;
    vlog(`heard: ${JSON.stringify(text)}${command !== text ? ` → command ${JSON.stringify(command)}` : ''}`);
    if (!command) {
      if (stripped === '' && !followUp && running && !destroyed) {
        // Only the wake word was heard (a pause before the command). Keep the
        // microphone open for the command itself rather than dropping the turn.
        followUp = true;
        startFollowUp = true;
        vlog('wake word only — listening for the command');
        return;
      }
      await publish('notice', { text: 'heard the wake word but no command' });
      await setPhase('listening');
      return;
    }
    followUp = false;
    await publish('transcript', { text: command });

    // Snip fast path first: ONE annotated screenshot, no OCR/AX/windows. Any
    // failure (or snip mode off) falls back to the card path; a card is
    // never sent alongside a snip.
    let snip = null;
    try {
      if (typeof screenTurn.onUtteranceEndSnip === 'function') {
        snip = await screenTurn.onUtteranceEndSnip(command);
      }
    } catch { snip = null; }
    let card = null;
    if (!snip) {
      try { card = await screenTurn.onUtteranceEnd(command); } catch { card = null; }
    }

    turnEpoch += 1;
    const epoch = turnEpoch;
    let answer = '';
    let spoken = null;
    let display = null;
    try {
      const got = await askStream(command, { screenContext: card, screenSnip: snip });
      if (got && typeof got === 'object') {
        answer = String(got.text || '');
        spoken = got.spoken || null;
        display = got.display || null;
      } else {
        answer = String(got || '');
      }
    } catch (err) {
      const msg = err && err.code === 'AUTH'
        ? 'Not signed in — sign in to talk to aanya.'
        : (err && err.message ? err.message : 'Something went wrong');
      await publish('notice', { text: msg });
      answer = 'Sorry, something went wrong.';
      spoken = null;
      display = null;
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

    if (running && turn && turn.sawTask && (!turnAllTerminal(turn) || turn.completionQueued)) {
      if (phase !== 'speaking' && phase !== 'capturing') await setPhase('working');
    } else if (
      running && (!turn || !turn.sawTask)
      && phase !== 'speaking' && phase !== 'capturing' && phase !== 'processing'
    ) {
      // A barge-in during this answer has already moved the notch to
      // 'capturing'. Don't pull it back to 'listening' when playback ends.
      await setPhase('listening');
    }
    } finally {
      // Every path, including transcription failure, empty audio, "no
      // command", and a throw. Frames are zero-filled here; the next wake
      // gets a fresh pre-wake ring.
      try { screenTurn.discard(); } catch { /* ignore */ }
      if (running && !destroyed) {
        try { screenTurn.arm(); } catch { /* ignore */ }
      }
      // Wake word heard alone: reopen capture for the command. Done here, not
      // after the try/finally, because the early `return`s above skip anything
      // that follows this block.
      if (startFollowUp) {
        startFollowUp = false;
        if (running && !destroyed) {
          await setPhase('capturing');
          // The annotation trail starts with the command, like any other wake.
          try { screenTurn.onWake(); } catch { /* ignore */ }
          beginUtterance(null, 0);
        }
      }
    }
  }

  // ---- public API ------------------------------------------------------

  async function start(startOpts = {}) {
    if (running) return status();
    destroyed = false;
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
    try {
      scorer = createWakeScorer({
        modelsDir: startOpts.modelsDir || opts.modelsDir,
        onError: (err) => {
          /* keep looping; surface once */
          if (state === 'connected') {
            setStatus('connected', `wake scorer warning: ${err && err.message ? err.message : err}`);
          }
        },
      });
      await scorer.ensureSessions();
    } catch (err) {
      const code = err && err.code;
      const msg = code === 'RUNTIME_MISSING'
        ? 'Wake-word runtime unavailable (onnxruntime-node failed to load).'
        : code === 'MODELS_MISSING'
          ? 'Wake-word models missing from the app bundle.'
          : `Wake-word failed to load: ${err && err.message ? err.message : err}`;
      setStatus('unavailable', msg);
      scorer = null;
      await publish('state', { phase: 'unavailable' });
      return status();
    }

    const handlers = {
      onPcm: (samples) => enqueuePcm(samples),
      onError: async (payload) => {
        const code = payload && payload.code;
        let detail = (payload && payload.message) || 'microphone error';
        if (code === 'NotAllowedError') {
          detail = 'Microphone access denied. Enable it in System Settings → Privacy & Security → Microphone.';
        } else if (code === 'NotFoundError') {
          detail = 'No microphone found.';
        }
        setStatus('unavailable', detail);
        await publish('notice', { text: detail });
        await publish('state', { phase: 'unavailable' });
      },
      onPlaybackEnded: () => {
        if (capture && typeof capture._onPlaybackEnded === 'function') {
          try { capture._onPlaybackEnded(); } catch { /* ignore */ }
        }
      },
      onReady: () => {},
    };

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
    return status();
  }

  async function stop() {
    running = false;
    speaking = false;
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
