'use strict';

/**
 * Learn mode controller (Electron main): teach aanya by demonstration.
 *
 *   start({topic}) → starts a RECORDER that records the screen at ~2 fps with
 *                    the microphone, plus an event log. On macOS that is the
 *                    Swift recorder (orchestrator/learn/recorder, built once into
 *                    ~/.aanya/bin/aanya_learn_rec), driven as a child process;
 *                    on Linux it is the in-app Electron recorder
 *                    (lib/linux/learn-recorder.js). Both speak the same small
 *                    interface (createProcessRecorder below documents it), so
 *                    the controller, the upload and the UI are shared.
 *   stop()         → stops the recorder, then uploads the bundle to the brain
 *                    (POST /learn/sessions) and polls until it is learned
 *
 * One recording at a time. State changes are pushed through onChange so the
 * main window, the recording pill and the notch can show them. Every seam
 * (spawn, fetch, fs, clock) is injectable for tests.
 *
 * The recorder never writes text typed into a password field; the brain filters
 * the event log again before anything is stored (orchestrator/learn/privacy.py).
 */

const fs = require('fs');
const os = require('os');
const path = require('path');
const crypto = require('crypto');
const childProcess = require('child_process');

const DEFAULT_MAX_SECONDS = 30 * 60;
const READY_TIMEOUT_MS = 45 * 1000;   // first run may sit on a permission prompt
const STOP_TIMEOUT_MS = 25 * 1000;
const BUILD_TIMEOUT_MS = 5 * 60 * 1000;
const POLL_MS = 3000;
const POLL_LIMIT_MS = 20 * 60 * 1000;

function defaultBin() {
  return path.join(os.homedir(), '.aanya', 'bin', 'aanya_learn_rec');
}

function sourceDir(repoRoot) {
  return repoRoot ? path.join(repoRoot, 'orchestrator', 'learn', 'recorder') : null;
}

function sourceHash(dir, fsImpl = fs) {
  const h = crypto.createHash('sha256');
  for (const name of ['main.swift', 'Info.plist']) {
    try { h.update(fsImpl.readFileSync(path.join(dir, name))); } catch { /* missing */ }
  }
  return h.digest('hex').slice(0, 16);
}

/**
 * macOS privacy permissions the recorder can lack, in plain words, with the
 * System Settings pane that grants each one. The renderer shows `label` and
 * `why`; the pane id goes to x-apple.systempreferences: (see settingsUrl).
 */
const PERMISSIONS = {
  screen_recording: { label: 'Screen Recording', why: 'so she can see your screen', pane: 'Privacy_ScreenCapture' },
  accessibility: { label: 'Accessibility', why: 'so she can see what you click', pane: 'Privacy_Accessibility' },
  input_monitoring: { label: 'Input Monitoring', why: 'so she can see what you type', pane: 'Privacy_ListenEvent' },
  microphone: { label: 'Microphone', why: 'so she can hear you explain', pane: 'Privacy_Microphone' },
};

/** The System Settings URL for one permission key, or null for an unknown key. */
function settingsUrl(key) {
  const p = PERMISSIONS[key];
  return p ? `x-apple.systempreferences:com.apple.preference.security?${p.pane}` : null;
}

/**
 * Which permissions are missing, from the recorder's own report.
 *  - on a failed start: Screen Recording when the recorder says so (it exits
 *    before anything else is checked);
 *  - on a started recording: Accessibility / Input Monitoring when the event
 *    tap could not start, and the microphone when it is not granted.
 */
function missingPermissions(perms, { failed = false, errorText = '' } = {}) {
  const p = perms || {};
  const out = [];
  if (failed) {
    if (p.screen_recording === false || /screen recording/i.test(String(errorText || ''))) out.push('screen_recording');
    return out;
  }
  if (p.event_tap === false) {
    const ax = p.accessibility === false;
    const im = p.input_monitoring === false;
    if (ax || !im) out.push('accessibility');
    if (im || !ax) out.push('input_monitoring');
  }
  if (p.microphone && p.microphone !== 'granted') out.push('microphone');
  return out;
}

function fmtDuration(ms) {
  const s = Math.max(0, Math.round((ms || 0) / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

/**
 * The macOS recorder as a child process, behind the recorder interface the
 * controller uses on every platform:
 *
 *   ensure()                      build/locate the recorder; throws when absent
 *   start({dir, fps, maxEdge, maxSeconds, onExit}) → {event:'ready', permissions}
 *                                 or {event:'error', error, permissions?}; may
 *                                 throw with .detail / .permissions
 *   stop()                        → {event:'stopped', duration_ms, events} (or
 *                                 'killed' / 'exit' / 'none')
 *   dispose()
 *
 * Protocol with aanya_learn_rec: argv --out DIR --fps N --max-edge N
 * --max-seconds N; JSON lines on stdout ({event:'ready'|'error'|'stopped'});
 * "stop\n" on stdin ends the recording.
 */
function createProcessRecorder({ spawn, binPath, fsImpl = fs, log = () => {}, repoRoot = null, deviceWord = 'Mac' } = {}) {
  let child = null;
  let stopWaiters = [];

  function runBuild(srcDir) {
    return new Promise((resolve, reject) => {
      log('building the learn recorder (one time, about 30 seconds)…');
      const p = spawn('sh', [path.join(srcDir, 'build.sh'), binPath], { stdio: ['ignore', 'pipe', 'pipe'] });
      let err = '';
      const timer = setTimeout(() => { try { p.kill('SIGKILL'); } catch { /* ignore */ } }, BUILD_TIMEOUT_MS);
      if (p.stderr) p.stderr.on('data', (d) => { err += String(d); });
      p.on('error', (e) => { clearTimeout(timer); reject(e); });
      p.on('close', (code) => {
        clearTimeout(timer);
        if (code === 0) resolve();
        else reject(Object.assign(new Error(`Couldn\u2019t get the recorder ready on this ${deviceWord}.`),
          { detail: `recorder build failed: ${err.slice(-300) || `exit ${code}`}` }));
      });
    });
  }

  async function ensure() {
    const src = sourceDir(repoRoot);
    const stamp = `${binPath}.src`;
    if (!src || !fsImpl.existsSync(path.join(src, 'main.swift'))) {
      if (fsImpl.existsSync(binPath)) return;
      throw new Error(`The part of aanya that records your screen is not installed on this ${deviceWord}.`);
    }
    const want = sourceHash(src, fsImpl);
    let have = '';
    try { have = String(fsImpl.readFileSync(stamp, 'utf8')).trim(); } catch { /* none */ }
    if (fsImpl.existsSync(binPath) && have === want) return;
    await runBuild(src);
    try { fsImpl.writeFileSync(stamp, want); } catch { /* ignore */ }
  }

  async function start({ dir, fps = 2, maxEdge = 1440, maxSeconds = DEFAULT_MAX_SECONDS, onExit } = {}) {
    await ensure();
    let p;
    try {
      p = spawn(binPath, ['--out', dir, '--fps', String(fps), '--max-edge', String(maxEdge), '--max-seconds', String(maxSeconds)],
        { stdio: ['pipe', 'pipe', 'pipe'] });
    } catch (err) {
      throw Object.assign(new Error('Recording couldn\u2019t start. Please try again.'), { detail: `could not start the recorder: ${err.message || err}` });
    }
    child = p;
    let started = false;
    const ready = await new Promise((resolve) => {
      let buf = '';
      let settled = false;
      const done = (v) => { if (!settled) { settled = true; clearTimeout(timer); resolve(v); } };
      const timer = setTimeout(() => done({ event: 'error', error: 'the recorder did not start in time' }), READY_TIMEOUT_MS);
      p.stdout.on('data', (d) => {
        buf += String(d);
        let i;
        while ((i = buf.indexOf('\n')) >= 0) {
          const line = buf.slice(0, i).trim();
          buf = buf.slice(i + 1);
          if (!line) continue;
          let msg;
          try { msg = JSON.parse(line); } catch { continue; }
          if (msg.event === 'ready' || msg.event === 'error') done(msg);
          if (msg.event === 'stopped' || msg.event === 'error') {
            const waiters = stopWaiters; stopWaiters = [];
            waiters.forEach((w) => w(msg));
          }
        }
      });
      if (p.stderr) p.stderr.on('data', () => { /* swift noise */ });
      p.on('error', (e) => done({ event: 'error', error: e.message || String(e) }));
      p.on('close', (code) => {
        done({ event: 'error', error: `the recorder exited (${code})` });
        child = null;
        const waiters = stopWaiters; stopWaiters = [];
        waiters.forEach((w) => w({ event: 'exit', code }));
        if (started && typeof onExit === 'function') onExit({ code });
      });
    });
    if (ready.event !== 'ready') {
      try { p.kill('SIGKILL'); } catch { /* ignore */ }
      child = null;
      return { event: 'error', error: ready.error || 'the recorder failed to start', permissions: ready.permissions };
    }
    started = true;
    return ready;
  }

  function stop() {
    return new Promise((resolve) => {
      if (!child) { resolve({ event: 'none' }); return; }
      const p = child;
      const timer = setTimeout(() => {
        try { p.kill('SIGKILL'); } catch { /* ignore */ }
        resolve({ event: 'killed' });
      }, STOP_TIMEOUT_MS);
      stopWaiters.push((msg) => { clearTimeout(timer); resolve(msg); });
      try { p.stdin.write('stop\n'); } catch { try { p.kill('SIGINT'); } catch { /* ignore */ } }
    });
  }

  function dispose() {
    if (child) { try { child.kill('SIGINT'); } catch { /* ignore */ } }
    child = null;
  }

  return { ensure, start, stop, dispose };
}

/**
 * @param {{
 *   repoRoot?: string|null, binPath?: string, dataDir?: string,
 *   spawn?: Function, fetchImpl?: Function, fsImpl?: object, now?: Function,
 *   getAuth: () => ({ baseUrl: string, token: string }),
 *   deviceName?: string, appVersion?: string,
 *   onChange?: (state) => void, log?: (msg) => void,
 *   keepLocal?: boolean, maxSeconds?: number, pollMs?: number,
 *   recorder?: object, platform?: string,
 * }} opts
 */
function createLearnMode(opts = {}) {
  const spawn = opts.spawn || childProcess.spawn;
  const fetchImpl = opts.fetchImpl || globalThis.fetch;
  const fsImpl = opts.fsImpl || fs;
  const now = opts.now || (() => Date.now());
  const binPath = opts.binPath || defaultBin();
  const dataDir = opts.dataDir || path.join(os.homedir(), '.aanya', 'learn_local');
  const log = opts.log || ((m) => { try { console.error(`[learn] ${m}`); } catch { /* ignore */ } });
  const onChange = typeof opts.onChange === 'function' ? opts.onChange : () => {};
  const keepLocal = opts.keepLocal != null ? !!opts.keepLocal
    : ['1', 'true', 'yes'].includes(String(process.env.AANYA_LEARN_KEEP_LOCAL || '').toLowerCase());
  const maxSeconds = opts.maxSeconds || Number(process.env.AANYA_LEARN_MAX_SECONDS) || DEFAULT_MAX_SECONDS;
  const pollMs = opts.pollMs || POLL_MS;

  const deviceWord = (opts.platform || process.platform) === 'darwin' ? 'Mac' : 'computer';
  const recorder = opts.recorder || createProcessRecorder({
    spawn, binPath, fsImpl, log, repoRoot: opts.repoRoot, deviceWord,
  });
  let recording = false; // a recorder session is live (start() succeeded, stop() not yet done)
  let state = {
    phase: 'idle',      // idle | starting | recording | stopping | uploading | processing | learned | failed
    topic: '',
    startedAt: 0,
    durationMs: 0,
    dir: '',
    sessionId: null,
    title: '',
    summary: '',
    stage: '',
    error: '',          // plain words, safe to show anyone
    errorDetail: '',    // the technical reason, for Developer mode / the model
    warnings: [],
    missing: [],        // permission keys from PERMISSIONS that are not granted
    permissions: null,
  };

  function emit(patch) {
    state = { ...state, ...patch };
    try { onChange(snapshot()); } catch { /* ignore */ }
  }

  function snapshot() {
    const elapsed = state.phase === 'recording' && state.startedAt ? now() - state.startedAt : state.durationMs;
    return { ...state, elapsedMs: elapsed };
  }

  // ---- start / stop ------------------------------------------------------

  async function start({ topic, extend } = {}) {
    if (recording || ['starting', 'recording', 'stopping'].includes(state.phase)) {
      return { ok: true, text: `Already recording${state.topic ? ` (${state.topic})` : ''} — ${fmtDuration(snapshot().elapsedMs)} so far.` };
    }
    const cleanTopic = String(topic || '').replace(/\s+/g, ' ').trim().slice(0, 200);
    // A re-teach: on upload this goes to /learn/sessions/<id>/extend and
    // is merged into that earlier session instead of creating a new one.
    state.extend = Number(extend) > 0 ? Number(extend) : null;
    emit({ phase: 'starting', topic: cleanTopic, error: '', errorDetail: '', warnings: [], missing: [],
      sessionId: null, title: '', summary: '', stage: '' });
    const stamp = new Date(now()).toISOString().replace(/[:.]/g, '-');
    const dir = path.join(dataDir, stamp);
    try { fsImpl.mkdirSync(dir, { recursive: true }); } catch { /* ignore */ }
    emit({ dir });

    let ready;
    try {
      ready = await recorder.start({
        dir, fps: 2, maxEdge: 1440, maxSeconds,
        // The recorder ended on its own (hit --max-seconds, or crashed) while
        // recording: keep what was captured.
        onExit: ({ code } = {}) => {
          const wasRecording = recording;
          recording = false;
          if (wasRecording && state.phase === 'recording') {
            emit({ durationMs: state.startedAt ? now() - state.startedAt : 0 });
            finishAndUpload(`the recording ended on its own (${code == null ? 'stopped' : `exit ${code}`})`).catch(() => {});
          }
        },
      });
    } catch (err) {
      ready = { event: 'error', error: (err && err.message) || String(err), detail: err && err.detail, permissions: err && err.permissions };
    }

    if (!ready || ready.event !== 'ready') {
      const detail = (ready && (ready.detail || ready.error)) || 'the recorder failed to start';
      const missing = missingPermissions(ready && ready.permissions, { failed: true, errorText: detail });
      const notInstalled = /not installed/i.test(String((ready && ready.error) || ''));
      const error = missing.includes('screen_recording')
        ? 'aanya needs Screen Recording permission to watch you. Turn it on in System Settings, then try again.'
        : (notInstalled ? String(ready.error) : (ready && ready.plain) || 'Recording couldn\u2019t start. Please try again.');
      emit({ phase: 'failed', error, errorDetail: detail, missing, permissions: (ready && ready.permissions) || null });
      return { ok: false, error: state.error };
    }
    recording = true;
    const perms = ready.permissions || {};
    const missing = missingPermissions(perms);
    // A recorder may word its own warnings (the Linux one has no System
    // Settings panes to point at); otherwise the macOS wording applies.
    const warnings = Array.isArray(ready.warnings) ? ready.warnings.filter(Boolean).map(String) : [];
    if (!Array.isArray(ready.warnings)) {
      if (perms.event_tap === false) {
        warnings.push('Your clicks and typing are not being captured — turn on aanya under Accessibility and Input Monitoring in System Settings.');
      }
      if (perms.microphone && perms.microphone !== 'granted') {
        warnings.push('Your voice is not being recorded — turn on the microphone for aanya in System Settings.');
      }
    }
    emit({ phase: 'recording', startedAt: now(), permissions: perms, warnings, missing });
    const tip = cleanTopic ? ` "${cleanTopic}"` : '';
    return {
      ok: true,
      text: `Recording started${tip}. I'm watching your screen and listening — narrate as you go, `
        + `then say "stop" or press Stop when you're done.${warnings.length ? ` Note: ${warnings.join(' ')}` : ''}`,
    };
  }

  async function stopRecorder() {
    if (!recording) return { event: 'none' };
    recording = false;
    try { return await recorder.stop(); } catch (err) { return { event: 'error', error: (err && err.message) || String(err) }; }
  }

  async function stop() {
    if (state.phase !== 'recording' && state.phase !== 'starting') {
      return { ok: true, text: 'Not recording right now.' };
    }
    emit({ phase: 'stopping' });
    const msg = await stopRecorder();
    const durationMs = (msg && msg.duration_ms) || (state.startedAt ? now() - state.startedAt : 0);
    emit({ durationMs });
    // Upload in the background — the caller (a voice turn) should not wait on it.
    finishAndUpload().catch((err) => log(`upload failed: ${err.message || err}`));
    return { ok: true, text: `Stopped after ${fmtDuration(durationMs)}. I'm processing what you showed me now — I'll have learned it in a minute or two.` };
  }

  // ---- upload + poll -------------------------------------------------------

  function readFile(p) {
    try { return fsImpl.readFileSync(p); } catch { return null; }
  }

  async function finishAndUpload(reason) {
    const dir = state.dir;
    if (!dir) return;
    if (reason) log(reason);
    emit({ phase: 'uploading', stage: 'uploading the recording' });
    const events = readFile(path.join(dir, 'events.jsonl'));
    const videoName = ['screen.mp4', 'screen.webm'].find((n) => fsImpl.existsSync(path.join(dir, n))) || 'screen.mp4';
    const video = readFile(path.join(dir, videoName));
    const videoMime = videoName.endsWith('.webm') ? 'video/webm' : 'video/mp4';
    if (!events) {
      emit({ phase: 'failed', error: 'Nothing was recorded. Please try again.',
        errorDetail: 'the recording produced no event log' });
      return;
    }
    let eventCount = 0;
    try { eventCount = String(events).split('\n').filter(Boolean).length; } catch { /* ignore */ }
    const meta = {
      topic: state.topic,
      duration_ms: state.durationMs,
      event_count: eventCount,
      started_at: state.startedAt ? new Date(state.startedAt).toISOString() : null,
      permissions: state.permissions,
      app_version: opts.appVersion || '',
      platform: process.platform,
    };
    const { baseUrl, token } = opts.getAuth ? opts.getAuth() : {};
    if (!baseUrl) {
      emit({ phase: 'failed', error: `Sign in to aanya to finish teaching. Your recording is kept on this ${deviceWord}.`,
        errorDetail: 'no server URL — not signed in' });
      return;
    }
    const form = new FormData();
    form.append('topic', state.topic || '');
    form.append('meta', JSON.stringify(meta));
    form.append('device', opts.deviceName || os.hostname());
    form.append('events', new Blob([events]), 'events.jsonl');
    if (video) form.append('video', new Blob([video], { type: videoMime }), videoName);
    let res;
    try {
      const uploadPath = state.extend
        ? `/learn/sessions/${state.extend}/extend`
        : '/learn/sessions';
      res = await fetchImpl(`${String(baseUrl).replace(/\/+$/, '')}${uploadPath}`, {
        method: 'POST',
        headers: token ? { Authorization: `Bearer ${token}` } : {},
        body: form,
      });
    } catch (err) {
      emit({ phase: 'failed', error: `Couldn\u2019t reach aanya to send the recording. It is kept on this ${deviceWord}.`,
        errorDetail: `upload: ${err.message || err}` });
      return;
    }
    if (!res.ok) {
      let detail = '';
      try { detail = (await res.json()).detail || ''; } catch { /* ignore */ }
      emit({ phase: 'failed', error: `Couldn\u2019t send the recording to aanya. It is kept on this ${deviceWord}.`,
        errorDetail: `upload failed (${res.status}) ${detail}`.trim() });
      return;
    }
    const body = await res.json().catch(() => ({}));
    emit({ phase: 'processing', sessionId: body.id || null, stage: 'processing' });
    if (!keepLocal) {
      try { fsImpl.rmSync(dir, { recursive: true, force: true }); } catch { /* ignore */ }
    }
    if (body.id) await poll(body.id, baseUrl, token);
  }

  async function poll(id, baseUrl, token) {
    const until = now() + POLL_LIMIT_MS;
    while (now() < until) {
      await new Promise((r) => setTimeout(r, pollMs));
      let row;
      try {
        const res = await fetchImpl(`${String(baseUrl).replace(/\/+$/, '')}/learn/sessions/${id}`, {
          headers: token ? { Authorization: `Bearer ${token}`, Accept: 'application/json' } : { Accept: 'application/json' },
        });
        if (!res.ok) continue;
        row = await res.json();
      } catch { continue; }
      if (row.status === 'learned') {
        emit({ phase: 'learned', title: row.title || '', summary: row.summary || '', stage: '' });
        return;
      }
      if (row.status === 'failed') {
        emit({ phase: 'failed', error: 'aanya couldn\u2019t learn from that recording. Try showing her again.',
          errorDetail: row.error || 'processing failed', stage: '' });
        return;
      }
      if (row.stage && row.stage !== state.stage) emit({ stage: row.stage });
    }
  }

  // ---- status / device-link wire tool ------------------------------------

  function statusText() {
    const s = snapshot();
    switch (s.phase) {
      case 'recording': return `Recording${s.topic ? ` "${s.topic}"` : ''} — ${fmtDuration(s.elapsedMs)} so far.`;
      case 'starting': return 'Starting the recording.';
      case 'stopping': return 'Stopping the recording.';
      case 'uploading': return 'Uploading the recording.';
      case 'processing': return `Learning from the recording${s.stage ? ` — ${s.stage}` : ''}.`;
      case 'learned': return `Learned: ${s.title || s.topic || 'the last session'}. ${s.summary || ''}`.trim();
      case 'failed': return `The last learn session failed: ${s.error}${s.errorDetail ? ` (${s.errorDetail})` : ''}`;
      default: return 'Not recording.';
    }
  }

  /** The device-link wire tool `learn_mode` (args: {action, topic}). */
  async function handleWireCall(args = {}) {
    const action = String(args.action || '').toLowerCase();
    let r;
    if (action === 'start') r = await start({ topic: args.topic, extend: args.extend });
    else if (action === 'stop') r = await stop();
    else if (action === 'status') r = { ok: true, text: statusText() };
    else r = { ok: false, error: `unknown learn_mode action '${action}'` };
    if (r.ok) return { ok: true, payload: { text: r.text } };
    const detail = r.error === state.error && state.errorDetail ? ` (${state.errorDetail})` : '';
    return { ok: false, error: `${r.error}${detail}` };
  }

  function dispose() {
    recording = false;
    try { recorder.dispose(); } catch { /* ignore */ }
  }

  return { start, stop, status: snapshot, statusText, handleWireCall, dispose, _ensureBinary: () => recorder.ensure() };
}

module.exports = {
  createLearnMode, createProcessRecorder, fmtDuration, sourceHash, defaultBin, PERMISSIONS, settingsUrl, missingPermissions,
};
