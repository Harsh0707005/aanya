'use strict';

/**
 * Electron wiring for learn mode: the controller (lib/learn-mode.js), the
 * always-on-top recording pill, the global shortcut and the IPC channels.
 *
 *   ⌘⇧L                       start / stop teaching
 *   IPC learn:start {topic}   learn:stop   learn:status
 *   push learn:state           to the main window and the pill
 *
 * The pill is the "you are being recorded" indicator: a small red-dot window
 * pinned top-centre on every Space while recording, with elapsed time and a
 * Stop button. It is never hidden while the recorder runs.
 */

const path = require('path');
const { createLearnMode } = require('./learn-mode');
const { resolveRepoRoot } = require('./device-local');

const SHORTCUT = 'CommandOrControl+Shift+L';
const PILL_W = 300;
const PILL_H = 44;

function installLearnMode({
  ipcMain, BrowserWindow, globalShortcut, screen,
  getAuth, sendToRenderer, desktopDir, appVersion, deviceName,
}) {
  let pill = null;
  let tick = null;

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
  }

  const controller = createLearnMode({
    repoRoot: resolveRepoRoot({}),
    getAuth,
    appVersion,
    deviceName,
    onChange: pushState,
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
    try { pill.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true }); } catch { /* ignore */ }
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

  ipcMain.handle('learn:start', async (_e, payload) => controller.start({ topic: payload && payload.topic }));
  ipcMain.handle('learn:stop', async () => controller.stop());
  ipcMain.handle('learn:status', async () => controller.status());
  ipcMain.handle('learn:toggle', async () => toggle());

  try {
    globalShortcut.register(SHORTCUT, () => { toggle().catch(() => {}); });
  } catch (err) {
    try { console.error('[learn] shortcut not registered:', err && err.message); } catch { /* ignore */ }
  }

  function dispose() {
    try { globalShortcut.unregister(SHORTCUT); } catch { /* ignore */ }
    if (tick) clearInterval(tick);
    controller.dispose();
  }

  return { controller, dispose, SHORTCUT };
}

module.exports = { installLearnMode, SHORTCUT };
