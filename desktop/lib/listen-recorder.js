'use strict';

/**
 * The listening recorder, main-process side: a hidden BrowserWindow
 * (renderer/listen-recorder.html) records the microphone and the computer's
 * own sound and hands back finished pieces of audio.
 *
 * System sound, by platform:
 *   macOS / Windows  getDisplayMedia answered with { audio: 'loopback' }. On
 *                    macOS that needs the Screen & System Audio Recording
 *                    permission; without it the person is told and only the
 *                    microphone is recorded.
 *   Linux            the sound server's "Monitor of ..." input, if it has one.
 *
 * The display-media handler is one per session, and Linux teach mode sets its
 * own: ours answers every other request the way that one does (the primary
 * screen, no audio), so installing it does not break teach mode.
 *
 * Every Electron object is handed in, so tests drive this with fakes.
 */

const path = require('path');

const READY_TIMEOUT_MS = 30 * 1000;
const STOP_TIMEOUT_MS = 20 * 1000;
const PAGE = 'listen-recorder.html';

function systemModeFor(platform, screenAccess) {
  if (platform === 'linux') return { mode: 'monitor', reason: '' };
  if (platform === 'darwin' && screenAccess && screenAccess !== 'granted') {
    return { mode: 'off', reason: 'permission' };
  }
  if (platform === 'darwin' || platform === 'win32') return { mode: 'loopback', reason: '' };
  return { mode: 'off', reason: 'unsupported' };
}

function createListenRecorder(opts = {}) {
  const { BrowserWindow, ipcMain, desktopCapturer, session, systemPreferences } = opts;
  if (!BrowserWindow || !ipcMain) throw new Error('createListenRecorder needs BrowserWindow and ipcMain');
  const platform = opts.platform || process.platform;
  const desktopDir = opts.desktopDir || path.join(__dirname, '..');
  const timers = opts.timers || { setTimeout, clearTimeout };
  const log = opts.log || ((m) => { try { console.error(`[listen] ${m}`); } catch { /* ignore */ } });

  let win = null;
  let handlers = null;      // {onPiece, onLevel, onEnded}
  let stopResolvers = [];
  let ipcOn = false;

  const fromOurWindow = (event) => win && !win.isDestroyed() && event && event.sender && event.sender.id === win.webContents.id;

  function screenAccess() {
    if (platform !== 'darwin') return 'granted';
    try { return systemPreferences.getMediaAccessStatus('screen'); } catch { return 'unknown'; }
  }

  function installDisplayHandler() {
    if (!session || !desktopCapturer) return;
    const ses = session.defaultSession || session;
    if (!ses || typeof ses.setDisplayMediaRequestHandler !== 'function') return;
    ses.setDisplayMediaRequestHandler((request, callback) => {
      let ours = false;
      try { ours = String((request.frame && request.frame.url) || '').endsWith(PAGE); } catch { /* ignore */ }
      desktopCapturer.getSources({ types: ['screen'], thumbnailSize: { width: 1, height: 1 } })
        .then((sources) => {
          const src = (sources || [])[0];
          if (!src) return callback({});
          return callback(ours ? { video: src, audio: 'loopback' } : { video: src });
        })
        .catch(() => callback({}));
    });
  }

  function installIpc() {
    if (ipcOn) return;
    ipcOn = true;
    ipcMain.on('listenrec:piece', (event, meta, buf) => {
      if (!fromOurWindow(event) || !handlers) return;
      try { handlers.onPiece(meta || {}, Buffer.from(buf || [])); } catch (err) { log(`piece: ${err.message || err}`); }
    });
    ipcMain.on('listenrec:level', (event, info) => {
      if (fromOurWindow(event) && handlers && handlers.onLevel) { try { handlers.onLevel(info || {}); } catch { /* ignore */ } }
    });
    ipcMain.on('listenrec:ended', (event, info) => {
      if (fromOurWindow(event) && handlers && handlers.onEnded) { try { handlers.onEnded(info || {}); } catch { /* ignore */ } }
    });
    ipcMain.on('listenrec:stopped', (event, info) => {
      if (!fromOurWindow(event)) return;
      const r = stopResolvers; stopResolvers = [];
      r.forEach((fn) => fn(info || {}));
    });
    ipcMain.on('listenrec:error', (event, msg) => {
      if (fromOurWindow(event)) log(`page: ${msg}`);
    });
  }

  async function start({ onPiece, onLevel, onEnded, minPieceMs, maxPieceMs } = {}) {
    if (win) throw new Error('already listening');
    const sys = systemModeFor(platform, screenAccess());
    if (sys.mode === 'loopback') installDisplayHandler();
    installIpc();
    handlers = { onPiece, onLevel, onEnded };
    win = new BrowserWindow({
      show: false, width: 320, height: 200, skipTaskbar: true,
      webPreferences: {
        preload: path.join(desktopDir, 'listen-recorder-preload.js'),
        contextIsolation: true, nodeIntegration: false, sandbox: false, backgroundThrottling: false,
      },
    });
    const ready = await new Promise((resolve) => {
      let settled = false;
      const done = (v) => { if (!settled) { settled = true; timers.clearTimeout(timer); resolve(v); } };
      const timer = timers.setTimeout(() => done({ ok: false, error: 'the recorder did not start in time' }), READY_TIMEOUT_MS);
      const onReady = (event, info) => { if (fromOurWindow(event)) { ipcMain.removeListener('listenrec:ready', onReady); done(info || {}); } };
      ipcMain.on('listenrec:ready', onReady);
      win.on('closed', () => done({ ok: false, error: 'the recorder window closed' }));
      win.webContents.once('did-finish-load', () => {
        const cfg = { systemMode: sys.mode, systemReason: sys.reason, reopenSystemOnChange: platform !== 'darwin' };
        if (minPieceMs) cfg.minPieceMs = minPieceMs;
        if (maxPieceMs) cfg.maxPieceMs = maxPieceMs;
        try { win.webContents.send('listenrec:start', cfg); } catch (err) { done({ ok: false, error: err.message || String(err) }); }
      });
      win.loadFile(path.join(desktopDir, 'renderer', PAGE)).catch((err) => done({ ok: false, error: err.message || String(err) }));
    });
    if (!ready || !ready.ok) {
      teardown();
      return { ok: false, mic: false, system: false, micError: (ready && ready.micError) || '', systemError: (ready && ready.systemError) || '',
        error: (ready && ready.error) || 'nothing could be recorded' };
    }
    return { ok: true, mic: !!ready.mic, system: !!ready.system, micError: ready.micError || '',
      systemError: ready.system ? '' : (sys.reason || ready.systemError || '') };
  }

  function teardown() {
    if (win && !win.isDestroyed()) { try { win.destroy(); } catch { /* ignore */ } }
    win = null;
    handlers = null;
  }

  /** Stop recording. Resolves once every last piece has been handed over. */
  async function stop() {
    if (!win) return { duration_ms: 0 };
    const info = await new Promise((resolve) => {
      const timer = timers.setTimeout(() => resolve({ timeout: true }), STOP_TIMEOUT_MS);
      stopResolvers.push((v) => { timers.clearTimeout(timer); resolve(v); });
      try { win.webContents.send('listenrec:stop'); } catch { resolve({ error: 'send failed' }); }
    });
    teardown();
    return info || {};
  }

  return { start, stop, dispose: teardown, isRunning: () => !!win };
}

module.exports = { createListenRecorder, systemModeFor, READY_TIMEOUT_MS };
