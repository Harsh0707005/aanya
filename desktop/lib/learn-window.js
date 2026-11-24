'use strict';

/**
 * Electron wiring for learn mode: the controller (lib/learn-mode.js), the
 * always-on-top recording pill, the shortcut and the IPC channels.
 *
 *   ⌘⇧L                       start / stop teaching
 *   IPC learn:start {topic} | {topic, extend: <sessionId>}   learn:stop   learn:status
 *   IPC learn:start {openSettings: key}   open the System Settings pane for a
 *                             missing permission (see PERMISSIONS in learn-mode;
 *                             carried on learn:start because the preload has no
 *                             other learn channel — learn:open-settings is the
 *                             same thing for a future preload entry)
 *   push learn:state           to the main window and the pill
 *
 * ⌘⇧L is a GLOBAL shortcut only while it can mean something to us: while one of
 * aanya's own windows is focused, or while a recording is running (you are
 * demonstrating in another app and need to stop from there; the pill's Stop
 * does the same). The rest of the time it is released, so ⇧⌘L keeps working
 * in Safari, VS Code and every other app. It used to be registered for the
 * whole session, which also swallowed the app's own Chat menu accelerator.
 *
 * The pill is the "you are being recorded" indicator: a small red-dot window
 * pinned top-centre on every Space while recording, with elapsed time and a
 * Stop button. It is never hidden while the recorder runs.
 */

const path = require('path');
const { createLearnMode, settingsUrl } = require('./learn-mode');
const { resolveRepoRoot } = require('./device-local');
const { createElectronRecorder } = require('./linux/learn-recorder');

const SHORTCUT = 'CommandOrControl+Shift+L';
const PILL_W = 300;
const PILL_H = 44;

function installLearnMode({
  ipcMain, BrowserWindow, globalShortcut, screen,
  getAuth, sendToRenderer, desktopDir, appVersion, deviceName,
  electronApp, shell, desktopCapturer, session, platform = process.platform,
  // Teach aanya is hidden for now: the shortcut works only when this says so.
  // Left out, it is always on.
  isEnabled = () => true,
}) {
  let pill = null;
  let tick = null;
  let shortcutOn = false;
  let electron = null;
  function el() {
    if (!electron) { try { electron = require('electron'); } catch { electron = {}; } }
    return electron;
  }
  const appRef = electronApp || el().app || null;
  const shellRef = shell || el().shell || null;

  function pushState(st) {
    try { sendToRenderer('learn:state', st); } catch { /* ignore */ }
    if (pill && !pill.isDestroyed()) {
      try { pill.webContents.send('learn:state', st); } catch { /* ignore */ }
    }
    const live = ['starting', 'recording', 'stopping'].includes(st.phase);
    if (live) showPill(); else hidePill();
    if (st.phase === 'recording' && !tick) {
      tick = setInterval(() => pushState(controller.status()), 1000);
    } else if (st.phase !== 'recording' && tick) {
      clearInterval(tick); tick = null;
    }
    syncShortcut();
  }

  function isLive(st) {
    return !!st && ['starting', 'recording', 'stopping'].includes(st.phase);
  }

  // Own ⌘⇧L only while an aanya window is focused or a recording runs.
  function wantShortcut() {
    let st = null;
    try { st = controller && controller.status(); } catch { /* not created yet */ }
    if (isLive(st)) return true;   // a running recording can always be stopped
    try { if (!isEnabled()) return false; } catch { return false; }
    try {
      const w = BrowserWindow.getFocusedWindow();
      return !!(w && !w.isDestroyed() && w !== pill);
    } catch { return false; }
  }

  function syncShortcut() {
    const want = wantShortcut();
    if (want && !shortcutOn) {
      try {
        shortcutOn = !!globalShortcut.register(SHORTCUT, () => { toggle().catch(() => {}); });
      } catch (err) {
        try { console.error('[learn] shortcut not registered:', err && err.message); } catch { /* ignore */ }
      }
    } else if (!want && shortcutOn) {
      try { globalShortcut.unregister(SHORTCUT); } catch { /* ignore */ }
      shortcutOn = false;
    }
  }

  async function openSettings(key) {
    const url = settingsUrl(String(key || ''));
    if (!url) return { ok: false, error: 'unknown permission' };
    // The x-apple.systempreferences: panes exist only on macOS.
    if (platform !== 'darwin') return { ok: false, error: 'system settings panes are not available on this platform' };
    if (!shellRef || typeof shellRef.openExternal !== 'function') return { ok: false, error: 'not available' };
    await shellRef.openExternal(url);
    return { ok: true, opened: key };
  }

  // Linux records through Electron itself (lib/linux/learn-recorder.js); macOS
  // keeps the Swift recorder (the default inside createLearnMode).
  let recorder = null;
  if (platform === 'linux') {
    try {
      recorder = createElectronRecorder({ BrowserWindow, ipcMain, desktopCapturer, session, desktopDir });
    } catch (err) {
      try { console.error('[learn] linux recorder unavailable:', err && err.message); } catch { /* ignore */ }
    }
  }
  const controller = createLearnMode({
    repoRoot: resolveRepoRoot({}),
    getAuth,
    appVersion,
    deviceName,
    onChange: pushState,
    platform,
    ...(recorder ? { recorder } : {}),
  });

  function showPill() {
    if (pill && !pill.isDestroyed()) { if (!pill.isVisible()) pill.showInactive(); return; }
    let x = 0; let y = 30;
    try {
      const wa = screen.getPrimaryDisplay().workArea;
      x = Math.round(wa.x + (wa.width - PILL_W) / 2);
      y = wa.y + 8;
    } catch { /* ignore */ }
    pill = new BrowserWindow({
      x, y, width: PILL_W, height: PILL_H,
      frame: false, transparent: true, resizable: false, movable: true,
      alwaysOnTop: true, skipTaskbar: true, focusable: false, hasShadow: true,
      fullscreenable: false, show: false,
      webPreferences: {
        preload: path.join(desktopDir, 'learn-pill-preload.js'),
        contextIsolation: true, nodeIntegration: false, sandbox: true,
      },
    });
    try { pill.setAlwaysOnTop(true, 'screen-saver'); } catch { /* ignore */ }
    // skipTransformProcessType: without it Electron turns the whole app into a
    // background-only process for this window (no Dock icon, not in Cmd+Tab),
    // and it stays that way after the pill closes.
    try { pill.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true, skipTransformProcessType: true }); } catch { /* ignore */ }
    pill.loadFile(path.join(desktopDir, 'renderer', 'learn-pill.html')).catch(() => {});
    pill.once('ready-to-show', () => {
      pill.showInactive();
      pill.webContents.send('learn:state', controller.status());
    });
    pill.on('closed', () => { pill = null; });
  }

  function hidePill() {
    if (pill && !pill.isDestroyed()) {
      // Linger briefly so "Stopped — uploading" is seen, then go.
      setTimeout(() => {
        const st = controller.status();
        if (!['starting', 'recording', 'stopping'].includes(st.phase) && pill && !pill.isDestroyed()) pill.close();
      }, 1500);
    }
  }

  async function toggle() {
    const st = controller.status();
    if (['starting', 'recording'].includes(st.phase)) return controller.stop();
    return controller.start({ topic: '' });
  }

  ipcMain.handle('learn:start', async (_e, payload) => {
    if (payload && payload.openSettings) return openSettings(payload.openSettings);
    return controller.start({ topic: payload && payload.topic, extend: payload && payload.extend });
  });
  ipcMain.handle('learn:open-settings', async (_e, payload) => openSettings(payload && payload.key));
  ipcMain.handle('learn:stop', async () => controller.stop());
  ipcMain.handle('learn:status', async () => controller.status());
  ipcMain.handle('learn:toggle', async () => toggle());

  // Focus moves window → window as one blur then one focus; settle on the next
  // tick so a hop between two aanya windows does not drop and re-take the key.
  const onFocusChange = () => { setImmediate(syncShortcut); };
  if (appRef && typeof appRef.on === 'function') {
    appRef.on('browser-window-focus', onFocusChange);
    appRef.on('browser-window-blur', onFocusChange);
  }
  syncShortcut();

  function dispose() {
    if (appRef && typeof appRef.removeListener === 'function') {
      appRef.removeListener('browser-window-focus', onFocusChange);
      appRef.removeListener('browser-window-blur', onFocusChange);
    }
    if (shortcutOn) { try { globalShortcut.unregister(SHORTCUT); } catch { /* ignore */ } }
    shortcutOn = false;
    if (tick) clearInterval(tick);
    controller.dispose();
  }

  return { controller, dispose, SHORTCUT, _shortcutActive: () => shortcutOn, _syncShortcut: syncShortcut };
}

module.exports = { installLearnMode, SHORTCUT };
