'use strict';

/**
 * Main-process controller for the Electron notch surface window.
 * Creates a BrowserWindow only when the voice-notch setting is enabled.
 * Idle = hidden; content animates inside a fixed H_EXPANDED frame.
 */

const path = require('path');
const {
  H_EXPANDED,
  NOTCH_W,
  BAND_H,
  windowBounds,
  notchRect,
} = require('./notch-geometry');
const { createVoiceRelay } = require('./voice-relay');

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
]);

/**
 * @param {{ getEnabled: () => boolean, isQuitting?: () => boolean, onStatusChange?: function }} opts
 */
function createNotchController(opts = {}) {
  const getEnabled = typeof opts.getEnabled === 'function' ? opts.getEnabled : () => false;
  const isQuitting = typeof opts.isQuitting === 'function' ? opts.isQuitting : () => false;
  const onStatusChange = typeof opts.onStatusChange === 'function' ? opts.onStatusChange : () => {};

  let win = null;
  let relay = null;
  let engineState = 'unavailable';
  let engineReason = 'no voice engine on this machine';
  let displayInfo = { notched: false, reason: 'not probed' };
  let hideTimer = null;
  let destroyed = false;

  function getScreen() {
    // Lazy so this module is require()-able under plain node in tests.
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
    if (info.notched && info.x != null && info.width != null) {
      // Measured MacBook Air path uses the fixed constants via windowBounds
      // when the display matches; otherwise use the detected rect.
      if (info.x === 646 && info.width === 179) {
        return windowBounds(null, H_EXPANDED);
      }
      return { x: info.x, y: 0, width: info.width, height: H_EXPANDED };
    }
    return {
      x: info.x != null ? info.x : 646,
      y: 0,
      width: info.width != null ? info.width : NOTCH_W,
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
      if (ACTIVE_PHASES.has(phase)) {
        showInactive();
        if (phase === 'notice') {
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
    engineState = state || 'disconnected';
    engineReason = detail || '';
    if (engineState === 'unavailable') {
      engineReason = engineReason || 'no voice engine on this machine';
      // Honest unavailable notice on the surface once.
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
      if (engineState === 'unavailable' && getEnabled()) {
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
      onEvent: handleVoiceEvent,
      onStatus: handleRelayStatus,
    });
    relay.start();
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
    } catch {
      /* never throw */
    }
  }

  function destroy() {
    clearHideTimer();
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
  }

  function refresh() {
    destroyed = false;
    try {
      if (!getEnabled()) {
        // Tear down but allow a later ensure.
        clearHideTimer();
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
        return;
      }
      ensure();
    } catch {
      /* never throw */
    }
  }

  function status() {
    try {
      probeDisplay();
      const st = relay ? relay.status() : { state: engineState, detail: engineReason };
      const engine = st.state === 'connected'
        ? 'connected'
        : (st.state === 'connecting' ? 'connecting' : (st.state === 'unavailable' ? 'unavailable' : engineState));
      return {
        enabled: !!getEnabled(),
        engine,
        reason: st.detail || engineReason || '',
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

  return { ensure, destroy, refresh, status };
}

module.exports = { createNotchController };
