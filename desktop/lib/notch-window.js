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
 * The Python socket relay stays as a secondary event source for users who
 * also run aanya-voice; the built-in engine is authoritative when running.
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

/**
 * @param {{ getEnabled: () => boolean, isQuitting?: () => boolean, onStatusChange?: function }} opts
 */
function createNotchController(opts = {}) {
  const getEnabled = typeof opts.getEnabled === 'function' ? opts.getEnabled : () => false;
  const isQuitting = typeof opts.isQuitting === 'function' ? opts.isQuitting : () => false;
  const onStatusChange = typeof opts.onStatusChange === 'function' ? opts.onStatusChange : () => {};
  const startEngine = opts.startEngine !== false;

  let win = null;
  let relay = null;
  let engine = null;
  let engineStarting = false;
  let engineState = 'unavailable';
  let engineReason = 'no voice engine on this machine';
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
    engineState = state || 'disconnected';
    engineReason = detail || '';
    if (engineState === 'unavailable') {
      engineReason = engineReason || 'no voice engine on this machine';
      if (win && !win.isDestroyed() && getEnabled()) {
        showInactive();
        try {
          win.webContents.send('notch:voice', {
            kind: 'state',
            data: { phase: 'unavailable' },
          });
        } catch {
          /* ignore */
        }
        scheduleIdleHide();
      }
    }
    sendStatusToSurface();
    try {
      onStatusChange(status());
    } catch {
      /* ignore */
    }
  }

  function handleEngineStatus({ state, detail }) {
    engineState = state || 'disconnected';
    engineReason = detail || '';
    builtinActive = state === 'connected' || state === 'connecting';
    sendStatusToSurface();
    try {
      onStatusChange(status());
    } catch {
      /* ignore */
    }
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
      if (startEngine && engineState === 'unavailable' && getEnabled()) {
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

  async function ensureEngine() {
    if (engineStarting) return;
    if (engine && engine.status().running) return;
    engineStarting = true;
    try {
      if (!engine) {
        engine = createVoiceEngine({
          onEvent: handleVoiceEvent,
          onStatus: handleEngineStatus,
        });
      }
      await engine.start();
    } catch (err) {
      engineState = 'unavailable';
      engineReason = err && err.message ? err.message : 'voice engine failed to start';
      builtinActive = false;
      sendStatusToSurface();
    } finally {
      engineStarting = false;
    }
  }

  async function stopEngine() {
    builtinActive = false;
    if (!engine) return;
    try {
      await engine.stop();
    } catch { /* ignore */ }
  }

  function ensure() {
    if (destroyed || isQuitting()) return;
    try {
      if (!getEnabled()) {
        destroy();
        destroyed = false;
        return;
      }
      ensureRelay();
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
      stopEngine();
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
        try { stopEngine(); } catch { /* ignore */ }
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

  return { ensure, destroy, refresh, status, ingestWs, pushEvent };
}

module.exports = { createNotchController };
