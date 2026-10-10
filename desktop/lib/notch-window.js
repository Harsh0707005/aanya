'use strict';

/**
 * Main-process controller for the Electron notch surface window.
 * Creates a BrowserWindow only when the voice-notch setting is enabled.
 * Listening is the resting state and stays visible. Idle means the engine
 * is stopped and hides the window. The window is a wide transparent canvas
 * centred on the notch; the silhouette inside grows sideways. The window
 * itself is not resized per phase.
 *
 * When enabled, starts the built-in voice engine (mic + wake + brain).
 * The Python socket relay is a developer-only secondary event source for
 * people who also run aanya-voice from the repo (opts.useRelay); packaged
 * builds never start it. The built-in engine is authoritative when running.
 *
 * The engine runs only while signed in (opts.getAuth), and restarts when the
 * token changes so it never talks to the brain as a stale or previous user.
 * Before it opens the mic, macOS microphone permission is checked in the
 * main process (and asked for once); a denial stops it and calls
 * opts.onMicDenied instead of retrying a mic that cannot open.
 */

const path = require('path');
const {
  H_EXPANDED,
  NOTCH_W,
  NOTCH_WIDE_W,
  NOTCH_X0,
  BAND_H,
  notchRect,
} = require('./notch-geometry');
const { createVoiceRelay } = require('./voice-relay');
const { createVoiceEngine } = require('./voice-engine');
const { modelsPresent, wakeModelsDir } = require('./wake-onnx');

const DESKTOP_DIR = path.join(__dirname, '..');
const IDLE_HIDE_MS = 4000;
const ACTIVE_PHASES = new Set([
  'listening',
  'capturing',
  'processing',
  'speaking',
  'muted',
  'keyboard',
  'notice',
  'working',
]);

const SIGNED_OUT_REASON = 'Sign in to talk to aanya.';
const MIC_OFF_REASON = 'Microphone access is off for aanya.';

/** macOS microphone permission, read and requested in the MAIN process. */
function defaultMicAccess() {
  function prefs() {
    try {
      const sp = require('electron').systemPreferences;
      return sp && typeof sp === 'object' ? sp : null;
    } catch {
      return null;
    }
  }
  return {
    /** 'granted' | 'denied' | 'restricted' | 'not-determined' | 'unknown' */
    status() {
      const sp = prefs();
      if (!sp || typeof sp.getMediaAccessStatus !== 'function') return 'unknown';
      try { return String(sp.getMediaAccessStatus('microphone') || 'unknown'); } catch { return 'unknown'; }
    },
    async ask() {
      const sp = prefs();
      if (!sp || typeof sp.askForMediaAccess !== 'function') return true;
      try { return !!(await sp.askForMediaAccess('microphone')); } catch { return false; }
    },
  };
}

/**
 * @param {{
 *   getEnabled: () => boolean,
 *   isQuitting?: () => boolean,
 *   onStatusChange?: function,
 *   getAuth?: () => ({ signedIn: boolean, token: string, serverUrl: string }),
 *   useRelay?: boolean,
 *   micAccess?: { status: () => string, ask: () => Promise<boolean> },
 *   onMicDenied?: (info: { status: string }) => void,
 *   createEngine?: function,
 *   startEngine?: boolean,
 * }} opts
 */
function createNotchController(opts = {}) {
  const getEnabled = typeof opts.getEnabled === 'function' ? opts.getEnabled : () => false;
  const isQuitting = typeof opts.isQuitting === 'function' ? opts.isQuitting : () => false;
  const onStatusChange = typeof opts.onStatusChange === 'function' ? opts.onStatusChange : () => {};
  const startEngine = opts.startEngine !== false;
  const getAuth = typeof opts.getAuth === 'function' ? opts.getAuth : null;
  const useRelay = opts.useRelay !== false;
  const micAccess = opts.micAccess || defaultMicAccess();
  const onMicDenied = typeof opts.onMicDenied === 'function' ? opts.onMicDenied : () => {};
  const makeEngine = typeof opts.createEngine === 'function' ? opts.createEngine : createVoiceEngine;

  let win = null;
  let relay = null;
  let engine = null;
  let engineState = 'disconnected';
  let engineReason = '';
  // Why the engine is deliberately NOT running: 'signed-out' | 'mic' | null.
  let blockedBy = null;
  // serverUrl + token the running engine was started with.
  let engineAuthKey = null;
  // Engine start/stop run one at a time, in order: a stop requested while a
  // start is still loading the wake model must land after it, not race it.
  let engineOps = Promise.resolve();
  let displayInfo = { notched: false, reason: 'not probed' };
  let hideTimer = null;
  let destroyed = false;
  let builtinActive = false; // built-in engine is the authority when true

  function getScreen() {
    try {
      return require('electron').screen;
    } catch {
      return null;
    }
  }

  function getBrowserWindow() {
    try {
      return require('electron').BrowserWindow;
    } catch {
      return null;
    }
  }

  function clearHideTimer() {
    if (hideTimer != null) {
      clearTimeout(hideTimer);
      hideTimer = null;
    }
  }

  function probeDisplay() {
    try {
      const scr = getScreen();
      if (!scr || typeof scr.getPrimaryDisplay !== 'function') {
        displayInfo = { notched: false, reason: 'screen unavailable' };
        return displayInfo;
      }
      const display = scr.getPrimaryDisplay();
      const rect = notchRect(display);
      if (rect.notched) {
        displayInfo = {
          notched: true,
          x: rect.x,
          width: rect.width,
          bandH: rect.bandH,
        };
      } else {
        const bounds = (display && display.bounds) || {};
        const workArea = (display && display.workArea) || {};
        const bw = Number(bounds.width) || 1470;
        const inset = Number(workArea.y) - Number(bounds.y || 0);
        const bandH = inset > 0 ? inset : BAND_H;
        const width = Math.round(bw * (179 / 1470)) || NOTCH_W;
        const x = Math.round((bw - width) / 2);
        displayInfo = {
          notched: false,
          x,
          width,
          bandH,
          reason: rect.reason || 'no hardware notch',
        };
      }
      return displayInfo;
    } catch (err) {
      displayInfo = {
        notched: false,
        reason: err && err.message ? err.message : 'display probe failed',
      };
      return displayInfo;
    }
  }

  function boundsForWindow() {
    const info = probeDisplay();
    const hasBand = info.x != null && info.width != null;
    const notchWidth = hasBand ? info.width : NOTCH_W;
    const w = Math.max(NOTCH_WIDE_W, notchWidth);
    const center = hasBand ? (info.x + info.width / 2) : (NOTCH_X0 + NOTCH_W / 2);
    return {
      x: Math.round(center - w / 2),
      y: 0,
      width: w,
      height: H_EXPANDED,
    };
  }

  function sendStatusToSurface() {
    if (!win || win.isDestroyed()) return;
    try {
      win.webContents.send('notch:status', status());
    } catch {
      /* ignore */
    }
  }

  function showInactive() {
    if (!win || win.isDestroyed() || isQuitting()) return;
    clearHideTimer();
    try {
      if (typeof win.showInactive === 'function') {
        win.showInactive();
      } else {
        win.show();
      }
    } catch {
      /* ignore */
    }
  }

  function hideWindow() {
    clearHideTimer();
    if (!win || win.isDestroyed()) return;
    try {
      win.hide();
    } catch {
      /* ignore */
    }
  }

  function scheduleIdleHide() {
    clearHideTimer();
    hideTimer = setTimeout(() => {
      hideTimer = null;
      hideWindow();
    }, IDLE_HIDE_MS);
  }

  function handleVoiceEvent(kind, data) {
    if (!win || win.isDestroyed()) return;
    try {
      win.webContents.send('notch:voice', { kind, data: data || {} });
    } catch {
      /* ignore */
    }

    if (kind === 'state') {
      const phase = data && data.phase;
      if (phase === 'idle' || phase === 'notice_done') {
        hideWindow();
        return;
      }
      if (ACTIVE_PHASES.has(phase) || phase === 'unavailable') {
        showInactive();
        if (phase === 'notice' || phase === 'unavailable') {
          scheduleIdleHide();
        } else {
          clearHideTimer();
        }
        return;
      }
    }
    if (kind === 'notice') {
      showInactive();
      scheduleIdleHide();
    }
  }

  function handleRelayStatus({ state, detail }) {
    // Built-in engine wins when it is running.
    if (builtinActive) return;
    // A missing developer socket is the normal case, not a problem: it only
    // updates status and never shows the notch. The surface is driven by the
    // relay's EVENTS, which only arrive while it is genuinely connected.
    engineState = state || 'disconnected';
    engineReason = detail || '';
    sendStatusToSurface();
    try {
      onStatusChange(status());
    } catch {
      /* ignore */
    }
  }

  function notifyStatus() {
    sendStatusToSurface();
    try {
      onStatusChange(status());
    } catch {
      /* ignore */
    }
  }

  function handleEngineStatus({ state, detail, micDenied }) {
    engineState = state || 'disconnected';
    engineReason = detail || '';
    builtinActive = state === 'connected' || state === 'connecting';
    if (micDenied) {
      // getUserMedia refused the mic. Stop instead of retrying forever; a
      // later recheckMic() (app focus) starts it again once access is on.
      serial(async () => {
        await doStopEngine();
        blockMic('denied');
      }).catch(() => {});
    }
    notifyStatus();
  }

  function ensureWindow() {
    if (win && !win.isDestroyed()) return win;
    if (isQuitting()) return null;
    const BrowserWindow = getBrowserWindow();
    if (!BrowserWindow) return null;

    const b = boundsForWindow();
    try {
      win = new BrowserWindow({
        x: b.x,
        y: 0,
        width: b.width || NOTCH_W,
        height: H_EXPANDED,
        frame: false,
        transparent: true,
        backgroundColor: '#00000000',
        hasShadow: false,
        roundedCorners: false,
        resizable: false,
        movable: false,
        minimizable: false,
        maximizable: false,
        fullscreenable: false,
        skipTaskbar: true,
        show: false,
        focusable: false,
        acceptFirstMouse: false,
        enableLargerThanScreen: true,
        webPreferences: {
          preload: path.join(DESKTOP_DIR, 'notch-preload.js'),
          contextIsolation: true,
          nodeIntegration: false,
          sandbox: true,
        },
      });
    } catch (err) {
      win = null;
      engineReason = err && err.message ? err.message : 'window create failed';
      return null;
    }

    try { win.setIgnoreMouseEvents(true); } catch { /* ignore */ }
    try { win.setAlwaysOnTop(true, 'screen-saver', 1); } catch {
      try { win.setAlwaysOnTop(true); } catch { /* ignore */ }
    }
    try {
      win.setVisibleOnAllWorkspaces(true, {
        visibleOnFullScreen: true,
        skipTransformProcessType: true,
      });
    } catch {
      try { win.setVisibleOnAllWorkspaces(true); } catch { /* ignore */ }
    }
    try {
      if (typeof win.setWindowButtonVisibility === 'function') {
        win.setWindowButtonVisibility(false);
      }
    } catch { /* ignore */ }
    try {
      if (typeof win.setExcludedFromShownWindowsMenu === 'function') {
        win.setExcludedFromShownWindowsMenu(true);
      }
    } catch { /* ignore */ }

    win.on('closed', () => {
      win = null;
    });

    win.webContents.on('did-finish-load', () => {
      sendStatusToSurface();
      if (startEngine && engineState === 'unavailable' && !blockedBy && getEnabled()) {
        showInactive();
        try {
          win.webContents.send('notch:voice', {
            kind: 'state',
            data: { phase: 'unavailable' },
          });
        } catch { /* ignore */ }
        scheduleIdleHide();
      }
    });

    try {
      win.loadFile(path.join(DESKTOP_DIR, 'renderer', 'notch.html'));
    } catch {
      /* ignore */
    }
    return win;
  }

  function ensureRelay() {
    if (relay) return;
    relay = createVoiceRelay({
      onEvent: (kind, data) => {
        // When the built-in engine is active it owns the surface; drop
        // socket events so two sources don't fight over phases.
        if (builtinActive) return;
        handleVoiceEvent(kind, data);
      },
      onStatus: handleRelayStatus,
    });
    relay.start();
  }

  function serial(fn) {
    const run = engineOps.then(fn, fn);
    engineOps = run.catch(() => {});
    return run;
  }

  /** null when no getAuth was given (legacy: the engine reads disk itself). */
  function authNow() {
    if (!getAuth) return null;
    try {
      const a = getAuth() || {};
      const token = String(a.token || '').trim();
      return {
        signedIn: !!a.signedIn && !!token,
        token,
        serverUrl: String(a.serverUrl || '').replace(/\/+$/, ''),
      };
    } catch {
      return { signedIn: false, token: '', serverUrl: '' };
    }
  }

  function authKey(a) {
    return a ? `${a.serverUrl}\n${a.token}` : 'disk';
  }

  /** { ok } — may the mic be opened? Asks macOS once if never decided. */
  async function micAllowed() {
    let st = 'unknown';
    try { st = String(micAccess.status() || 'unknown'); } catch { st = 'unknown'; }
    if (st === 'granted' || st === 'unknown') return { ok: true, status: st };
    if (st === 'not-determined') {
      let ok = false;
      try { ok = !!(await micAccess.ask()); } catch { ok = false; }
      return { ok, status: ok ? 'granted' : 'denied' };
    }
    return { ok: false, status: st };
  }

  function blockMic(st) {
    blockedBy = 'mic';
    engineState = 'unavailable';
    engineReason = MIC_OFF_REASON;
    hideWindow();
    notifyStatus();
    try { onMicDenied({ status: st || 'denied' }); } catch { /* ignore */ }
  }

  async function doStopEngine() {
    builtinActive = false;
    engineAuthKey = null;
    if (!engine) return;
    try {
      await engine.stop();
    } catch { /* ignore */ }
  }

  async function doEnsureEngine() {
    if (!getEnabled() || destroyed || isQuitting()) return;
    const a = authNow();
    if (a && !a.signedIn) {
      // Never listen while signed out — there is nobody to answer as.
      await doStopEngine();
      blockedBy = 'signed-out';
      engineState = 'disconnected';
      engineReason = SIGNED_OUT_REASON;
      hideWindow();
      notifyStatus();
      return;
    }
    const key = authKey(a);
    if (engine && engine.status().running) {
      if (key === engineAuthKey) return;
      // Signed in as someone else, or the session was renewed: the running
      // engine holds the old token. Restart it with the new one.
      await doStopEngine();
    }
    const mic = await micAllowed();
    if (!getEnabled() || destroyed || isQuitting()) return;
    if (!mic.ok) {
      await doStopEngine();
      blockMic(mic.status);
      return;
    }
    blockedBy = null;
    try {
      if (!engine) {
        engine = makeEngine({
          onEvent: handleVoiceEvent,
          onStatus: handleEngineStatus,
        });
      }
      engineAuthKey = key;
      await engine.start(a ? { serverUrl: a.serverUrl, token: a.token } : {});
      if (!engine.status().running) engineAuthKey = null;
    } catch (err) {
      engineAuthKey = null;
      engineState = 'unavailable';
      engineReason = err && err.message ? err.message : 'voice engine failed to start';
      builtinActive = false;
      sendStatusToSurface();
    }
  }

  function ensureEngine() {
    return serial(doEnsureEngine);
  }

  function stopEngine() {
    builtinActive = false;
    return serial(doStopEngine);
  }

  function ensure() {
    if (destroyed || isQuitting()) return;
    try {
      if (!getEnabled()) {
        destroy();
        destroyed = false;
        return;
      }
      const a = authNow();
      if (a && !a.signedIn) {
        // Signed out: stop the mic, show nothing. syncAuth() brings it back.
        if (startEngine) ensureEngine().catch(() => {});
        hideWindow();
        return;
      }
      if (useRelay) ensureRelay();
      ensureWindow();
      if (startEngine) {
        // Fire-and-forget — never throw into the app.
        ensureEngine().catch(() => {});
      }
    } catch {
      /* never throw */
    }
  }

  function destroy() {
    clearHideTimer();
    try {
      stopEngine().catch(() => {});
    } catch { /* ignore */ }
    try {
      if (relay) {
        relay.stop();
        relay = null;
      }
    } catch { /* ignore */ }
    try {
      if (win && !win.isDestroyed()) {
        win.removeAllListeners();
        win.destroy();
      }
    } catch { /* ignore */ }
    win = null;
    destroyed = true;
    builtinActive = false;
  }

  function refresh() {
    destroyed = false;
    try {
      if (!getEnabled()) {
        clearHideTimer();
        try { stopEngine().catch(() => {}); } catch { /* ignore */ }
        try {
          if (relay) {
            relay.stop();
            relay = null;
          }
        } catch { /* ignore */ }
        try {
          if (win && !win.isDestroyed()) {
            win.removeAllListeners();
            win.destroy();
          }
        } catch { /* ignore */ }
        win = null;
        builtinActive = false;
        engineState = 'disconnected';
        engineReason = 'voice notch off';
        blockedBy = null;
        return;
      }
      ensure();
    } catch {
      /* never throw */
    }
  }

  function thisEngineRunning() {
    try {
      return !!(engine && engine.status && engine.status().running);
    } catch {
      return false;
    }
  }

  function status() {
    try {
      probeDisplay();
      let eng = engineState;
      let reason = engineReason;
      if (blockedBy) {
        return {
          enabled: !!getEnabled(),
          engine: 'unavailable',
          reason: blockedBy === 'mic' ? MIC_OFF_REASON : SIGNED_OUT_REASON,
          blockedBy,
          windowOpen: !!(win && !win.isDestroyed() && win.isVisible && win.isVisible()),
          display: { ...displayInfo },
        };
      }

      if (builtinActive && thisEngineRunning()) {
        const st = engine.status();
        eng = st.engine || st.state || 'connected';
        reason = st.detail || st.reason || 'built-in voice engine';
      } else if (engine && engine.status) {
        const st = engine.status();
        if (st.running) {
          eng = st.engine || st.state;
          reason = st.detail || st.reason || reason;
        } else if (st.state === 'unavailable') {
          eng = 'unavailable';
          reason = st.detail || st.reason || reason;
        }
      }

      if (eng === 'unavailable' || eng === 'disconnected') {
        if (!modelsPresent(wakeModelsDir())) {
          eng = 'unavailable';
          reason = reason || 'Wake-word models missing from the app bundle.';
        }
      }

      // Prefer relay status only when built-in is not the authority.
      if (!builtinActive && relay) {
        const st = relay.status();
        if (st.state === 'connected') {
          eng = 'connected';
          reason = st.detail || reason;
        } else if (eng !== 'unavailable' && eng !== 'connected' && eng !== 'connecting') {
          eng = st.state === 'connecting' ? 'connecting' : eng;
          reason = st.detail || reason;
        }
      }

      return {
        enabled: !!getEnabled(),
        engine: eng,
        reason: reason || '',
        windowOpen: !!(win && !win.isDestroyed() && win.isVisible && win.isVisible()),
        display: { ...displayInfo },
      };
    } catch (err) {
      return {
        enabled: !!getEnabled(),
        engine: 'unavailable',
        reason: err && err.message ? err.message : 'status failed',
        windowOpen: false,
        display: { notched: false, reason: 'status failed' },
      };
    }
  }

  function ingestWs(ev) {
    if (!engine || typeof engine.ingestWsEvent !== 'function') return;
    try {
      const ret = engine.ingestWsEvent(ev);
      if (ret && typeof ret.then === 'function') ret.catch(() => {});
    } catch {
      /* ignore */
    }
  }

  /** Drive the real surface from a test harness. Production uses voice events. */
  function pushEvent(kind, data) {
    handleVoiceEvent(kind, data);
  }

  /**
   * The signed-in user or their token changed (sign-in, sign-out, renewal,
   * expiry). Stops a running engine that holds a stale token and, when voice
   * is on and someone is signed in, starts it again with the current one.
   */
  function syncAuth() {
    if (destroyed || isQuitting()) return;
    if (!getEnabled()) return;
    ensure();
  }

  /**
   * App came to the front: if voice was held back only because macOS had the
   * microphone off, and it is on now, start listening — no restart needed.
   */
  function recheckMic() {
    if (blockedBy !== 'mic' || !getEnabled() || destroyed || isQuitting()) return false;
    let st = 'unknown';
    try { st = String(micAccess.status() || 'unknown'); } catch { st = 'unknown'; }
    if (st !== 'granted') return false;
    blockedBy = null;
    engineState = 'disconnected';
    engineReason = '';
    ensure();
    return true;
  }

  return {
    ensure,
    destroy,
    refresh,
    status,
    ingestWs,
    pushEvent,
    syncAuth,
    recheckMic,
    /** Resolves once queued engine start/stop work has finished (tests). */
    settled: () => engineOps,
  };
}

module.exports = { createNotchController };
