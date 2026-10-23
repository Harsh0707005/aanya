'use strict';

/**
 * The Linux teach-mode recorder: screen + microphone through Electron itself,
 * so a downloaded AppImage records on every desktop with nothing to install.
 *
 * How: a hidden BrowserWindow (renderer/learn-recorder.html) calls
 * getDisplayMedia — Electron answers it through desktopCapturer, which on X11
 * reads the screen directly and on Wayland asks the xdg-desktop-portal (the
 * system's own "share your screen" dialog) — adds the microphone, and runs a
 * MediaRecorder at ~2 fps / ≤1440 px. Chunks stream here over IPC into
 * <dir>/screen.webm. Alongside, lib/linux/x11-event-log.js writes
 * events.jsonl (clicks, typed text, app/window changes) on X11 sessions; on
 * Wayland the log has no input events and the narration carries the lesson.
 *
 * Same interface as createProcessRecorder in lib/learn-mode.js:
 *   ensure() · start({dir,fps,maxEdge,maxSeconds,onExit}) → ready/error ·
 *   stop() → {event:'stopped', duration_ms, events} · dispose()
 *
 * Every Electron object (BrowserWindow, ipcMain, desktopCapturer, session) is
 * handed in, so tests drive this with fakes.
 */

const fs = require('fs');
const os = require('os');
const path = require('path');
const x11 = require('./x11');
const { createX11EventLog } = require('./x11-event-log');
const { which } = require('./screen');

const READY_TIMEOUT_MS = 60 * 1000;   // the Wayland portal dialog waits on the user
const STOP_TIMEOUT_MS = 25 * 1000;
const VIDEO_NAME = 'screen.webm';
const EVENTS_NAME = 'events.jsonl';

function createElectronRecorder(opts = {}) {
  const { BrowserWindow, ipcMain, desktopCapturer, session } = opts;
  if (!BrowserWindow || !ipcMain) throw new Error('createElectronRecorder needs BrowserWindow and ipcMain');
  const spawn = opts.spawn || require('child_process').spawn;
  const env = opts.env || process.env;
  const fsImpl = opts.fsImpl || fs;
  const now = opts.now || (() => Date.now());
  const timers = opts.timers || { setTimeout, clearTimeout };
  const log = opts.log || ((m) => { try { console.error(`[learn/linux] ${m}`); } catch { /* ignore */ } });
  const desktopDir = opts.desktopDir || path.join(__dirname, '..', '..');
  const eventLogFactory = opts.eventLogFactory || createX11EventLog;
  const sessionKind = () => (opts.session_type || x11.sessionType(env));

  let win = null;
  let stream = null;
  let eventLog = null;
  let startedAt = 0;
  let maxTimer = null;
  let stopResolvers = [];
  let handlersOn = false;
  let displayHandlerOn = false;
  let current = null; // {dir, onExit}

  function installDisplayHandler() {
    if (displayHandlerOn || !session || !desktopCapturer) return;
    const ses = session.defaultSession || session;
    if (!ses || typeof ses.setDisplayMediaRequestHandler !== 'function') return;
    // Answer the hidden window's getDisplayMedia with the primary screen. On
    // Wayland getSources() shows the portal picker; the user's choice wins.
    ses.setDisplayMediaRequestHandler((request, callback) => {
      desktopCapturer.getSources({ types: ['screen'], thumbnailSize: { width: 1, height: 1 } })
        .then((sources) => {
          const src = (sources || [])[0];
          if (src) callback({ video: src }); else callback({});
        })
        .catch(() => callback({}));
    });
    displayHandlerOn = true;
  }

  const fromOurWindow = (event) => win && !win.isDestroyed() && event && event.sender && event.sender.id === win.webContents.id;

  function installIpc() {
    if (handlersOn) return;
    handlersOn = true;
    ipcMain.on('learnrec:chunk', (event, buf) => {
      if (!fromOurWindow(event) || !stream) return;
      try { stream.write(Buffer.from(buf)); } catch (err) { log(`write: ${err.message || err}`); }
    });
    ipcMain.on('learnrec:stopped', (event, info) => {
      if (!fromOurWindow(event)) return;
      const r = stopResolvers; stopResolvers = [];
      r.forEach((fn) => fn(info || {}));
    });
    ipcMain.on('learnrec:error', (event, msg) => {
      if (!fromOurWindow(event)) return;
      log(`renderer: ${msg}`);
      const r = stopResolvers; stopResolvers = [];
      r.forEach((fn) => fn({ error: String(msg) }));
    });
  }

  async function ensure() { /* nothing to build: Electron is the recorder */ }

  async function start({ dir, fps = 2, maxEdge = 1440, maxSeconds = 1800, onExit } = {}) {
    if (win) throw new Error('already recording');
    installDisplayHandler();
    installIpc();
    fsImpl.mkdirSync(dir, { recursive: true });
    current = { dir, onExit };
    win = new BrowserWindow({
      show: false, width: 320, height: 200, skipTaskbar: true,
      webPreferences: {
        preload: path.join(desktopDir, 'learn-recorder-preload.js'),
        contextIsolation: true, nodeIntegration: false, sandbox: false, backgroundThrottling: false,
      },
    });
    const ready = await new Promise((resolve) => {
      let settled = false;
      const done = (v) => { if (!settled) { settled = true; timers.clearTimeout(timer); resolve(v); } };
      const timer = timers.setTimeout(() => done({ ok: false, error: 'the screen picker did not answer in time' }), READY_TIMEOUT_MS);
      const onReady = (event, info) => { if (fromOurWindow(event)) { ipcMain.removeListener('learnrec:ready', onReady); done(info || {}); } };
      ipcMain.on('learnrec:ready', onReady);
      const onErr = (event, msg) => { if (fromOurWindow(event)) { ipcMain.removeListener('learnrec:error', onErr); done({ ok: false, error: String(msg) }); } };
      ipcMain.on('learnrec:error', onErr);
      win.on('closed', () => done({ ok: false, error: 'the recorder window closed' }));
      win.webContents.once('did-finish-load', () => {
        try { win.webContents.send('learnrec:start', { fps, maxEdge, maxSeconds }); } catch (err) { done({ ok: false, error: err.message || String(err) }); }
      });
      win.loadFile(path.join(desktopDir, 'renderer', 'learn-recorder.html')).catch((err) => done({ ok: false, error: err.message || String(err) }));
    });
    if (!ready || !ready.ok) {
      await teardown();
      const detail = (ready && ready.error) || 'screen capture did not start';
      const permissions = { screen_recording: !/denied|permission|not allowed|cancel/i.test(detail), microphone: 'unknown', event_tap: false, session: sessionKind() };
      return {
        event: 'error', error: 'the recorder failed to start', detail: `screen capture: ${detail}`, permissions,
        plain: /denied|not allowed|cancel/i.test(detail)
          ? 'Screen sharing was not allowed. Choose your screen in the system dialog when it appears, then try again.'
          : 'Recording couldn’t start. Please try again.',
      };
    }
    startedAt = now();
    stream = fsImpl.createWriteStream(path.join(dir, VIDEO_NAME));
    // the event log (X11 only; the Wayland log carries start/stop + warnings)
    const eventsPath = path.join(dir, EVENTS_NAME);
    fsImpl.writeFileSync(eventsPath, '');
    eventLog = eventLogFactory({
      spawn, env, now, t0: startedAt, log,
      writeLine: (obj) => fsImpl.appendFileSync(eventsPath, `${JSON.stringify(obj)}\n`),
    });
    let tap = { event_tap: false, window_watch: false };
    if (sessionKind() === 'x11') {
      try { tap = await eventLog.start(); } catch (err) { log(`event log: ${err.message || err}`); }
    } else {
      try { eventLog.start && eventLog.start(); } catch { /* ignore */ }
      tap = { event_tap: false, window_watch: false };
    }
    if (maxSeconds > 0) {
      maxTimer = timers.setTimeout(() => {
        stop().then(() => { if (current && typeof current.onExit === 'function') current.onExit({ code: 0 }); }).catch(() => {});
      }, maxSeconds * 1000);
    }
    const permissions = { screen_recording: true, microphone: ready.mic || 'denied', event_tap: !!tap.event_tap, session: sessionKind() };
    const warnings = [];
    if (!tap.event_tap) {
      warnings.push(sessionKind() === 'wayland'
        ? 'On Wayland your clicks and typing can’t be captured, so say what you do as you do it.'
        : 'Your clicks and typing are not being captured (xinput/xprop are missing: sudo apt install xinput x11-utils) — say what you do as you do it.');
    }
    if (permissions.microphone !== 'granted') warnings.push('Your voice is not being recorded — allow the microphone for aanya and try again, or type what each step does afterwards.');
    return { event: 'ready', permissions, warnings, video: path.join(dir, VIDEO_NAME), width: ready.width, height: ready.height };
  }

  async function teardown() {
    if (maxTimer) { timers.clearTimeout(maxTimer); maxTimer = null; }
    if (eventLog) { try { eventLog.stop(); } catch { /* ignore */ } }
    if (stream) {
      await new Promise((r) => { try { stream.end(r); } catch { r(); } });
      stream = null;
    }
    if (win && !win.isDestroyed()) { try { win.destroy(); } catch { /* ignore */ } }
    win = null;
  }

  /** Give the MediaRecorder's webm a seekable header/cues when ffmpeg is around (best-effort). */
  async function remux(dir) {
    const ff = which('ffmpeg', { env });
    if (!ff) return;
    const src = path.join(dir, VIDEO_NAME); const out = path.join(dir, 'screen.remux.webm');
    await new Promise((resolve) => {
      let p;
      try { p = spawn(ff, ['-y', '-loglevel', 'error', '-i', src, '-c', 'copy', out], { env, stdio: 'ignore' }); } catch { resolve(); return; }
      const t = timers.setTimeout(() => { try { p.kill('SIGKILL'); } catch { /* ignore */ } resolve(); }, 60_000);
      p.on('error', () => { timers.clearTimeout(t); resolve(); });
      p.on('close', (code) => {
        timers.clearTimeout(t);
        try { if (code === 0 && fsImpl.statSync(out).size > 0) fsImpl.renameSync(out, src); else fsImpl.rmSync(out, { force: true }); } catch { /* ignore */ }
        resolve();
      });
    });
  }

  async function stop() {
    if (!win) return { event: 'none' };
    const dir = current ? current.dir : null;
    const info = await new Promise((resolve) => {
      const timer = timers.setTimeout(() => resolve({ timeout: true }), STOP_TIMEOUT_MS);
      stopResolvers.push((v) => { timers.clearTimeout(timer); resolve(v); });
      try { win.webContents.send('learnrec:stop'); } catch { resolve({ error: 'send failed' }); }
    });
    const events = eventLog ? eventLog.count() : 0;
    await teardown();
    if (dir) await remux(dir);
    const duration = (info && info.duration_ms) || (startedAt ? now() - startedAt : 0);
    current = null;
    return { event: info && info.timeout ? 'killed' : 'stopped', duration_ms: duration, events, video: dir ? path.join(dir, VIDEO_NAME) : null };
  }

  function dispose() { teardown().catch(() => {}); current = null; }

  return { ensure, start, stop, dispose, VIDEO_NAME, EVENTS_NAME };
}

module.exports = { createElectronRecorder, VIDEO_NAME, EVENTS_NAME, READY_TIMEOUT_MS };
