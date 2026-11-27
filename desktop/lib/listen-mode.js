'use strict';

/**
 * Listening: the controller. It starts a conversation on aanya's server, runs
 * the recorder (lib/listen-recorder.js), sends each piece of audio as it is
 * made, and ends the conversation when the person stops it.
 *
 * Nothing said is lost to a bad connection: a piece is written to a spool
 * folder first and deleted only after the server has it. Sending is retried
 * for as long as listening runs; whatever could not be sent stays on this
 * computer and goes out later (resumeSpool), after which the conversation is
 * finished on the server as usual.
 *
 * Listening is started only by the person (the app, a shortcut, or asking
 * aanya). It stops by itself after a long stretch with no sound, and at a
 * hard limit, so a forgotten session does not record all day.
 *
 * Phases: idle → starting → listening → stopping → finishing → ready | failed
 *
 * Everything outside (recorder, fetch, files, clock) is handed in, so tests
 * drive this with stand-ins.
 */

const { deviceWord } = require('./device-word');
const fs = require('fs');
const os = require('os');
const path = require('path');

const SOUND_RMS = 0.012;                    // same bar the recorder uses for "someone is speaking"
const IDLE_STOP_MS = 15 * 60 * 1000;        // this long with no sound at all → stop
const MAX_MS = 6 * 60 * 60 * 1000;          // never longer than this
const DRAIN_MS = 90 * 1000;                 // how long stop waits for the last pieces to go out
const FINISH_POLL_MS = 3000;
const FINISH_MAX_MS = 20 * 60 * 1000;
const RETRY_MS = [2000, 5000, 15000, 30000];

function fmtDuration(ms) {
  const s = Math.max(0, Math.round((ms || 0) / 1000));
  const h = Math.floor(s / 3600); const m = Math.floor((s % 3600) / 60);
  if (h) return `${h} h ${m} min`;
  if (m) return `${m} min`;
  return `${s} s`;
}

/** What to tell the person when a track is missing. */
function trackNotes({ mic, system, micError, systemError }, platform) {
  const out = [];
  if (!system) {
    if (systemError === 'permission') {
      out.push({ key: 'screen_recording', text: `aanya can hear only your microphone. To hear the other side of calls and anything playing on this ${deviceWord()}, turn on aanya under Screen & System Audio Recording in System Settings, then start again.` });
    } else if (platform === 'linux') {
      out.push({ key: 'system', text: 'aanya can hear only your microphone: this computer does not offer its own sound as an input.' });
    } else {
      out.push({ key: 'system', text: 'aanya can hear only your microphone, not the sound this computer plays.' });
    }
  }
  if (!mic) {
    out.push({ key: 'microphone', text: /NotAllowed|denied/i.test(micError || '')
      ? 'aanya cannot hear your microphone. Allow the microphone for aanya, then start again.'
      : 'aanya cannot hear your microphone, only the sound this computer plays.' });
  }
  return out;
}

function createListenMode(opts = {}) {
  const recorder = opts.recorder;
  if (!recorder) throw new Error('createListenMode needs a recorder');
  const getAuth = opts.getAuth || (() => ({}));
  const fetchImpl = opts.fetchImpl || ((...a) => fetch(...a));
  const fsImpl = opts.fsImpl || fs;
  const now = opts.now || (() => Date.now());
  const timers = opts.timers || { setTimeout, clearTimeout, setInterval, clearInterval };
  const platform = opts.platform || process.platform;
  const spoolDir = opts.spoolDir || path.join(os.tmpdir(), 'aanya-listen');
  const onChange = opts.onChange || (() => {});
  const log = opts.log || ((m) => { try { console.error(`[listen] ${m}`); } catch { /* ignore */ } });
  const idleStopMs = opts.idleStopMs || IDLE_STOP_MS;
  const maxMs = opts.maxMs || MAX_MS;
  const drainMs = opts.drainMs || DRAIN_MS;
  const retryMs = opts.retryMs || RETRY_MS;

  let state = { phase: 'idle', sessionId: null, title: '', startedAt: 0, endedAt: 0, mic: false, system: false,
    notes: [], error: '', errorDetail: '', stopReason: '', summary: '', resultTitle: '' };
  let level = { mic: 0, system: 0 };
  let lastSoundAt = 0;
  let queue = [];           // [{sid, file, meta}]
  let sending = false;
  let retryTimer = null;
  let watch = null;
  let disposed = false;

  function snapshot() {
    const live = ['starting', 'listening', 'stopping'].includes(state.phase);
    return {
      ...state,
      elapsedMs: state.startedAt ? (live ? now() : (state.endedAt || now())) - state.startedAt : 0,
      pending: queue.length,
      level: { ...level },
    };
  }

  function emit(patch) {
    state = { ...state, ...patch };
    try { onChange(snapshot()); } catch { /* ignore */ }
  }

  function auth() {
    const a = getAuth() || {};
    return { baseUrl: String(a.baseUrl || '').replace(/\/+$/, ''), token: a.token || '' };
  }

  async function call(method, route, body) {
    const { baseUrl, token } = auth();
    if (!baseUrl || !token) { const e = new Error('not signed in'); e.status = 401; throw e; }
    const init = { method, headers: { Authorization: `Bearer ${token}` } };
    if (body && typeof body.append === 'function') init.body = body;
    else if (body) { init.headers['Content-Type'] = 'application/json'; init.body = JSON.stringify(body); }
    const res = await fetchImpl(`${baseUrl}${route}`, init);
    let data = null;
    try { data = await res.json(); } catch { /* not json */ }
    if (!res.ok) {
      const e = new Error((data && data.detail) || `HTTP ${res.status}`);
      e.status = res.status;
      throw e;
    }
    return data || {};
  }

  // ── the spool: every piece is on disk until the server has it ──────────

  const dirFor = (sid) => path.join(spoolDir, String(sid));

  function spool(sid, meta, buf) {
    const dir = dirFor(sid);
    fsImpl.mkdirSync(dir, { recursive: true });
    const base = `${meta.source}-${String(meta.seq).padStart(5, '0')}`;
    const file = path.join(dir, `${base}.webm`);
    fsImpl.writeFileSync(file, buf);
    fsImpl.writeFileSync(path.join(dir, `${base}.json`), JSON.stringify(meta));
    queue.push({ sid, file, meta });
    pump();
  }

  function unspool(item) {
    for (const f of [item.file, item.file.replace(/\.webm$/, '.json')]) {
      try { fsImpl.rmSync(f, { force: true }); } catch { /* ignore */ }
    }
  }

  async function send(item) {
    const buf = fsImpl.readFileSync(item.file);
    const form = new FormData();
    form.append('audio', new Blob([buf], { type: 'audio/webm' }), path.basename(item.file));
    form.append('source', String(item.meta.source));
    form.append('seq', String(item.meta.seq));
    form.append('start_ms', String(Math.round(item.meta.start_ms || 0)));
    form.append('duration_ms', String(Math.round(item.meta.duration_ms || 0)));
    form.append('silent', item.meta.silent ? 'true' : 'false');
    await call('POST', `/listen/sessions/${item.sid}/segments`, form);
  }

  let attempt = 0;
  async function pump() {
    if (sending || disposed) return;
    sending = true;
    try {
      while (queue.length && !disposed) {
        const item = queue[0];
        try {
          await send(item);
          attempt = 0;
        } catch (err) {
          // The conversation is gone or closed on the server: this piece has nowhere to go.
          if (err && [404, 409, 413].includes(err.status)) {
            log(`dropping a piece of conversation ${item.sid}: ${err.message}`);
          } else {
            const wait = retryMs[Math.min(attempt, retryMs.length - 1)];
            attempt += 1;
            if (retryTimer) timers.clearTimeout(retryTimer);
            retryTimer = timers.setTimeout(() => { retryTimer = null; pump(); }, wait);
            return;
          }
        }
        queue.shift();
        unspool(item);
      }
    } finally {
      sending = false;
    }
  }

  async function drain(ms) {
    const end = now() + ms;
    while (queue.length && now() < end) {
      if (!sending && !retryTimer) pump();
      await new Promise((r) => timers.setTimeout(r, 200));
    }
    return queue.length === 0;
  }

  /** Send what an earlier run left behind, then finish those conversations. */
  async function resumeSpool() {
    if (['starting', 'listening', 'stopping'].includes(state.phase)) return 0;
    let dirs = [];
    try { dirs = fsImpl.readdirSync(spoolDir).filter((d) => /^\d+$/.test(d)); } catch { return 0; }
    let done = 0;
    for (const d of dirs) {
      if (Number(d) === state.sessionId && state.phase !== 'failed') continue;
      const dir = dirFor(d);
      let files = [];
      try { files = fsImpl.readdirSync(dir).filter((f) => f.endsWith('.webm')).sort(); } catch { continue; }
      let ok = true;
      for (const f of files) {
        const file = path.join(dir, f);
        let meta;
        try { meta = JSON.parse(fsImpl.readFileSync(file.replace(/\.webm$/, '.json'), 'utf8')); } catch { unspool({ file }); continue; }
        try { await send({ sid: Number(d), file, meta }); unspool({ file }); } catch (err) {
          if (err && [404, 409, 413].includes(err.status)) unspool({ file }); else { ok = false; break; }
        }
      }
      if (!ok) continue;
      try { await call('POST', `/listen/sessions/${d}/finish`); } catch { /* already finished or gone */ }
      try { fsImpl.rmSync(dir, { recursive: true, force: true }); } catch { /* ignore */ }
      done += 1;
    }
    return done;
  }

  // ── start / stop ───────────────────────────────────────────────────────

  async function start({ title } = {}) {
    if (['starting', 'listening', 'stopping'].includes(state.phase)) {
      return { ok: false, error: 'already listening', text: statusText() };
    }
    const cleanTitle = String(title || '').replace(/\s+/g, ' ').trim().slice(0, 200);
    emit({ phase: 'starting', sessionId: null, title: cleanTitle, startedAt: 0, endedAt: 0, notes: [], error: '',
      errorDetail: '', stopReason: '', summary: '', resultTitle: '', mic: false, system: false });
    let sid;
    try {
      const made = await call('POST', '/listen/sessions', { title: cleanTitle, device: opts.deviceName || os.hostname() });
      sid = made.id;
    } catch (err) {
      const error = err && err.status === 401 ? 'Sign in to aanya first.' : 'Couldn’t reach aanya. Check your connection and try again.';
      emit({ phase: 'failed', error, errorDetail: String((err && err.message) || err) });
      return { ok: false, error };
    }
    let started;
    try {
      started = await recorder.start({
        onPiece: (meta, buf) => { try { spool(sid, meta, buf); } catch (e) { log(`spool: ${e.message || e}`); } },
        onLevel: (l) => {
          level = { mic: l.mic || 0, system: l.system || 0 };
          if (level.mic >= SOUND_RMS || level.system >= SOUND_RMS) lastSoundAt = now();
        },
        onEnded: (info) => {
          if (info && info.reopened) return;
          if (info && info.source === 'mic') emit({ mic: false, notes: [...state.notes, { key: 'microphone', text: 'The microphone went away, so aanya can no longer hear you.' }] });
          if (info && info.source === 'system') emit({ system: false });
        },
      });
    } catch (err) {
      started = { ok: false, error: String((err && err.message) || err) };
    }
    if (!started || !started.ok) {
      try { await call('DELETE', `/listen/sessions/${sid}`); } catch { /* ignore */ }
      const micDenied = /NotAllowed|denied/i.test((started && started.micError) || '');
      const error = micDenied
        ? 'aanya is not allowed to use the microphone. Allow it for aanya in your system settings, then try again.'
        : 'Listening couldn’t start. Please try again.';
      emit({ phase: 'failed', error, errorDetail: (started && (started.error || started.micError)) || '',
        notes: micDenied ? [{ key: 'microphone', text: error }] : [] });
      return { ok: false, error };
    }
    lastSoundAt = now();
    emit({ phase: 'listening', sessionId: sid, startedAt: now(), mic: started.mic, system: started.system,
      notes: trackNotes(started, platform) });
    if (watch) timers.clearInterval(watch);
    watch = timers.setInterval(() => {
      if (state.phase !== 'listening') return;
      if (now() - state.startedAt >= maxMs) stop({ reason: 'limit' }).catch(() => {});
      else if (now() - lastSoundAt >= idleStopMs) stop({ reason: 'quiet' }).catch(() => {});
    }, 5000);
    const heard = started.system && started.mic ? 'your microphone and this computer’s sound'
      : (started.mic ? 'your microphone only' : 'this computer’s sound only');
    return { ok: true, id: sid, text: `Listening now (conversation #${sid}), hearing ${heard}. An indicator stays on screen until it is stopped.` };
  }

  async function stop({ reason } = {}) {
    if (state.phase !== 'listening') {
      return { ok: false, error: 'not listening', text: statusText() };
    }
    const sid = state.sessionId;
    if (watch) { timers.clearInterval(watch); watch = null; }
    emit({ phase: 'stopping', stopReason: reason || 'asked' });
    try { await recorder.stop(); } catch (err) { log(`stop: ${err.message || err}`); }
    emit({ endedAt: now() });
    const sent = await drain(drainMs);
    if (!sent) {
      const error = 'Couldn’t reach aanya. What was heard is kept on this computer and will be sent when you are back online.';
      queue = [];   // the pieces stay on disk; resumeSpool sends them
      emit({ phase: 'failed', error });
      scheduleResume();
      return { ok: false, error };
    }
    try {
      await call('POST', `/listen/sessions/${sid}/finish`);
    } catch (err) {
      const error = 'Couldn’t reach aanya to finish the notes. It will be tried again.';
      emit({ phase: 'failed', error, errorDetail: String((err && err.message) || err) });
      try { fsImpl.mkdirSync(dirFor(sid), { recursive: true }); } catch { /* ignore */ }
      scheduleResume();
      return { ok: false, error };
    }
    try { fsImpl.rmSync(dirFor(sid), { recursive: true, force: true }); } catch { /* ignore */ }
    emit({ phase: 'finishing' });
    follow(sid).catch(() => {});
    return { ok: true, id: sid,
      text: `Stopped listening after ${fmtDuration(state.endedAt - state.startedAt)}. The notes for conversation #${sid} are being written.` };
  }

  async function follow(sid) {
    const end = now() + FINISH_MAX_MS;
    while (!disposed && now() < end && state.sessionId === sid && state.phase === 'finishing') {
      await new Promise((r) => timers.setTimeout(r, opts.finishPollMs || FINISH_POLL_MS));
      let row;
      try { row = await call('GET', `/listen/sessions/${sid}`); } catch { continue; }
      if (state.sessionId !== sid || state.phase !== 'finishing') return;
      if (row.status === 'ready') { emit({ phase: 'ready', resultTitle: row.title || '', summary: row.summary || '' }); return; }
      if (row.status === 'failed') { emit({ phase: 'failed', error: row.error || 'The notes could not be written.' }); return; }
    }
  }

  let resumeTimer = null;
  function scheduleResume(ms) {
    if (resumeTimer || disposed) return;
    resumeTimer = timers.setTimeout(async () => {
      resumeTimer = null;
      let left = false;
      try { await resumeSpool(); left = fsImpl.readdirSync(spoolDir).some((d) => /^\d+$/.test(d)); } catch { /* ignore */ }
      if (left) scheduleResume(120000);
    }, ms || 120000);
    if (resumeTimer && typeof resumeTimer.unref === 'function') resumeTimer.unref();
  }

  function statusText() {
    const s = snapshot();
    if (s.phase === 'listening') return `Listening (conversation #${s.sessionId}), ${fmtDuration(s.elapsedMs)} so far.`;
    if (s.phase === 'starting') return 'Starting to listen.';
    if (s.phase === 'stopping' || s.phase === 'finishing') return `Stopped; the notes for conversation #${s.sessionId} are being written.`;
    return 'Not listening.';
  }

  async function handleWireCall(args = {}) {
    const action = String(args.action || '').toLowerCase();
    let r;
    if (action === 'start') r = await start({ title: args.title });
    else if (action === 'stop') r = await stop({ reason: 'asked' });
    else if (action === 'status') r = { ok: true, text: statusText() };
    else r = { ok: false, error: `unknown listen action '${action}'` };
    if (r.ok) return { ok: true, payload: { text: r.text } };
    return { ok: false, error: r.error };
  }

  function dispose() {
    disposed = true;
    if (watch) timers.clearInterval(watch);
    if (retryTimer) timers.clearTimeout(retryTimer);
    if (resumeTimer) timers.clearTimeout(resumeTimer);
    try { recorder.dispose(); } catch { /* ignore */ }
  }

  // Anything a previous run could not send goes out shortly after launch.
  scheduleResume(opts.resumeAfterMs || 20000);

  return { start, stop, status: snapshot, statusText, handleWireCall, resumeSpool, dispose,
    _queue: () => queue.length };
}

module.exports = { createListenMode, fmtDuration, trackNotes, IDLE_STOP_MS, MAX_MS };
