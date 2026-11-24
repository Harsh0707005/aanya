'use strict';

/**
 * Electron wiring for listening: the controller (lib/listen-mode.js), the
 * recorder (lib/listen-recorder.js), the always-on-top indicator pill, the
 * shortcut and the IPC channels.
 *
 *   ⌘⇧Y                       start / stop listening
 *   IPC listen:start {title}   listen:stop   listen:status   listen:toggle
 *   push listen:state          to the main window and the pill
 *
 * The pill is the "aanya is listening" indicator: a small red-dot window
 * pinned top-centre on every Space for as long as the recorder runs, with the
 * elapsed time, a level meter and a Stop button. It cannot be hidden while
 * listening; that is the point of it.
 *
 * ⌘⇧Y is a global shortcut only while it can mean something: while one of
 * aanya's own windows is focused, or while listening (so it can be stopped
 * from inside the meeting). Otherwise it is released to other apps.
 */

const path = require('path');
const { createListenMode } = require('./listen-mode');
const { createListenRecorder } = require('./listen-recorder');

const SHORTCUT = 'CommandOrControl+Shift+Y';
const PILL_W = 330;
const PILL_H = 44;
const LIVE = ['starting', 'listening', 'stopping'];

function installListenMode({
  ipcMain, BrowserWindow, globalShortcut, screen, desktopCapturer, session, systemPreferences,
  getAuth, sendToRenderer, desktopDir, userDataDir, deviceName, electronApp, platform = process.platform,
  isSignedIn = () => true,
}) {
  let pill = null;
  let tick = null;
  let shortcutOn = false;
  const appRef = electronApp || null;

  const recorder = createListenRecorder({ BrowserWindow, ipcMain, desktopCapturer, session, systemPreferences, desktopDir, platform });

  function pushState(st) {
    try { sendToRenderer('listen:state', st); } catch { /* ignore */ }
    if (pill && !pill.isDestroyed()) {
      try { pill.webContents.send('listen:state', st); } catch { /* ignore */ }
    }
    if (LIVE.includes(st.phase)) showPill(); else hidePill();
    if (st.phase === 'listening' && !tick) {
      tick = setInterval(() => pushState(controller.status()), 500);
    } else if (st.phase !== 'listening' && tick) {
      clearInterval(tick); tick = null;
    }
    syncShortcut();
  }

  const controller = createListenMode({
    recorder, getAuth, deviceName, platform, onChange: pushState,
    spoolDir: path.join(userDataDir, 'listen-spool'),
  });

  function wantShortcut() {
    let st = null;
    try { st = controller.status(); } catch { /* ignore */ }
    if (st && LIVE.includes(st.phase)) return true;
    try {
      const w = BrowserWindow.getFocusedWindow();
      return !!(w && !w.isDestroyed() && w !== pill);
    } catch { return false; }
  }

  function syncShortcut() {
    const want = wantShortcut();
    if (want && !shortcutOn) {
      try { shortcutOn = !!globalShortcut.register(SHORTCUT, () => { toggle().catch(() => {}); }); } catch { /* ignore */ }
    } else if (!want && shortcutOn) {
      try { globalShortcut.unregister(SHORTCUT); } catch { /* ignore */ }
      shortcutOn = false;
    }
  }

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
        preload: path.join(desktopDir, 'listen-pill-preload.js'),
        contextIsolation: true, nodeIntegration: false, sandbox: true,
      },
    });
    try { pill.setAlwaysOnTop(true, 'screen-saver'); } catch { /* ignore */ }
    // skipTransformProcessType: without it Electron turns the whole app into a
    // background-only process for this window (no Dock icon, not in Cmd+Tab),
    // and it stays that way after the pill closes.
    try { pill.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true, skipTransformProcessType: true }); } catch { /* ignore */ }
    // Kept out of screen shares and recordings: the pill is for the person
    // at this computer, not for everyone they share their screen with.
    // (NSWindowSharingNone on macOS, WDA_EXCLUDEFROMCAPTURE on Windows 10
    // 2004+; older Windows shows a black box instead; Linux has no such
    // switch.) Measured on macOS 26.5: gone from both the system screenshot
    // tool and Chromium's ScreenCaptureKit capture. Some macOS 15 builds are
    // reported to ignore it.
    try { pill.setContentProtection(true); } catch { /* ignore */ }
    pill.loadFile(path.join(desktopDir, 'renderer', 'listen-pill.html')).catch(() => {});
    pill.once('ready-to-show', () => {
      pill.showInactive();
      pill.webContents.send('listen:state', controller.status());
    });
    pill.on('closed', () => { pill = null; });
  }

  function hidePill() {
    if (pill && !pill.isDestroyed()) {
      setTimeout(() => {
        if (!LIVE.includes(controller.status().phase) && pill && !pill.isDestroyed()) pill.close();
      }, 1200);
    }
  }

  async function start(payload) {
    if (!isSignedIn()) return { ok: false, error: 'Sign in to aanya first.' };
    return controller.start({ title: payload && payload.title });
  }

  async function toggle() {
    const st = controller.status();
    if (st.phase === 'listening') return controller.stop({ reason: 'asked' });
    if (LIVE.includes(st.phase)) return { ok: false, error: 'busy' };
    return start({});
  }

  ipcMain.handle('listen:start', async (_e, payload) => start(payload));
  ipcMain.handle('listen:stop', async () => controller.stop({ reason: 'asked' }));
  ipcMain.handle('listen:status', async () => controller.status());
  ipcMain.handle('listen:toggle', async () => toggle());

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

  return { controller, toggle, dispose, SHORTCUT, isLive: () => LIVE.includes(controller.status().phase) };
}

module.exports = { installListenMode, SHORTCUT };
