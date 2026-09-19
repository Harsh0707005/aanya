'use strict';

const {
  app,
  BrowserWindow,
  ipcMain,
  Menu,
  shell,
  dialog,
  nativeTheme,
  screen,
} = require('electron');
const path = require('path');
const fs = require('fs');

const settingsLib = require('./lib/settings');
const { bootstrapFromRepoEnv } = require('./lib/dotenv-read');
const { createApiClient, createAuthState, ApiError } = require('./lib/api');
const { streamAsk } = require('./lib/sse');
const { createWsClient } = require('./lib/wsclient');

// macOS overlay scrollbars ignore CSS styling and follow the system (light)
// appearance regardless of nativeTheme.themeSource — disable them so the
// app's styled ::-webkit-scrollbar / scrollbar-color rules always apply.
if (process.platform === 'darwin') {
  app.commandLine.appendSwitch('disable-features', 'OverlayScrollbar');
}

const DESKTOP_DIR = __dirname;
const ICON_PATH = path.join(DESKTOP_DIR, 'assets', 'icon-1024.png');

let mainWindow = null;
let settings = null;
let saveWindowTimer = null;
let healthTimer = null;
const streams = new Map(); // requestId -> AbortController
const authState = createAuthState();

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (mainWindow) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.focus();
    }
  });
}

function userDataPath() {
  return app.getPath('userData');
}

function ensureSettings() {
  if (settings) return settings;
  const existing = settingsLib.load(userDataPath());
  const file = settingsLib.settingsPath(userDataPath());
  const firstRun = !fs.existsSync(file);
  if (firstRun || !existing.token) {
    const boot = bootstrapFromRepoEnv(DESKTOP_DIR);
    if (!existing.token && boot.token) existing.token = boot.token;
    if (firstRun) {
      existing.serverUrl = `http://127.0.0.1:${boot.port}`;
    }
    settingsLib.save(userDataPath(), existing);
  }
  settings = existing;
  return settings;
}

function persistSettings() {
  settingsLib.save(userDataPath(), settings);
}

function getSettings() {
  return ensureSettings();
}

const api = createApiClient({
  getSettings,
  authState,
});

let wsClient = null;

function sendToRenderer(channel, payload) {
  if (mainWindow && !mainWindow.isDestroyed() && mainWindow.webContents) {
    mainWindow.webContents.send(channel, payload);
  }
}

function bgForTheme(theme) {
  const effective = resolveTheme(theme);
  return effective === 'light' ? '#f5f5f3' : '#0b0d10';
}

function resolveTheme(theme) {
  const t = theme || (settings && settings.theme) || 'dark';
  if (t === 'system') return nativeTheme.shouldUseDarkColors ? 'dark' : 'light';
  return t === 'light' ? 'light' : 'dark';
}

function emitEffectiveTheme() {
  sendToRenderer('theme:effective', { effective: resolveTheme(settings && settings.theme) });
}

function validateBounds(bounds) {
  if (!bounds || typeof bounds !== 'object') return null;
  const { x, y, width, height } = bounds;
  if (![width, height].every((n) => typeof n === 'number' && n > 0)) return null;
  const displays = screen.getAllDisplays();
  const w = Math.max(720, Math.round(width));
  const h = Math.max(480, Math.round(height));
  if (typeof x !== 'number' || typeof y !== 'number') {
    return { width: w, height: h };
  }
  const rect = { x: Math.round(x), y: Math.round(y), width: w, height: h };
  const intersects = displays.some((d) => {
    const b = d.bounds;
    return (
      rect.x < b.x + b.width &&
      rect.x + rect.width > b.x &&
      rect.y < b.y + b.height &&
      rect.y + rect.height > b.y
    );
  });
  return intersects ? rect : { width: w, height: h };
}

function scheduleSaveWindow() {
  if (saveWindowTimer) clearTimeout(saveWindowTimer);
  saveWindowTimer = setTimeout(() => {
    saveWindowTimer = null;
    if (!mainWindow || mainWindow.isDestroyed()) return;
    const b = mainWindow.getBounds();
    settings.window = { x: b.x, y: b.y, width: b.width, height: b.height };
    persistSettings();
  }, 300);
}

function createWindow() {
  ensureSettings();
  const bounds = validateBounds(settings.window) || { width: 1180, height: 760 };
  const winOpts = {
    width: bounds.width,
    height: bounds.height,
    minWidth: 720,
    minHeight: 480,
    titleBarStyle: 'hiddenInset',
    trafficLightPosition: { x: 14, y: 14 },
    backgroundColor: bgForTheme(settings.theme),
    show: false,
    webPreferences: {
      preload: path.join(DESKTOP_DIR, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      spellcheck: true,
    },
  };
  if (typeof bounds.x === 'number' && typeof bounds.y === 'number') {
    winOpts.x = bounds.x;
    winOpts.y = bounds.y;
  }

  mainWindow = new BrowserWindow(winOpts);
  mainWindow.loadFile(path.join(DESKTOP_DIR, 'renderer', 'index.html'));

  mainWindow.once('ready-to-show', () => {
    mainWindow.show();
    emitEffectiveTheme();
    pushHealth();
  });

  mainWindow.on('resize', scheduleSaveWindow);
  mainWindow.on('move', scheduleSaveWindow);
  mainWindow.on('closed', () => {
    mainWindow = null;
  });

  mainWindow.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  mainWindow.webContents.on('will-navigate', (e) => {
    e.preventDefault();
  });
}

function buildMenu() {
  const isMac = process.platform === 'darwin';
  const theme = (settings && settings.theme) || 'dark';

  const template = [
    ...(isMac
      ? [{
          label: app.name,
          submenu: [
            { role: 'about' },
            { type: 'separator' },
            {
              label: 'Settings…',
              accelerator: 'CmdOrCtrl+,',
              click: () => sendToRenderer('menu:action', 'settings'),
            },
            { type: 'separator' },
            { role: 'services' },
            { type: 'separator' },
            { role: 'hide' },
            { role: 'hideOthers' },
            { role: 'unhide' },
            { type: 'separator' },
            { role: 'quit' },
          ],
        }]
      : []),
    {
      label: 'File',
      submenu: [
        ...(!isMac
          ? [{
              label: 'Settings…',
              accelerator: 'CmdOrCtrl+,',
              click: () => sendToRenderer('menu:action', 'settings'),
            }, { type: 'separator' }]
          : []),
        isMac ? { role: 'close' } : { role: 'quit' },
      ],
    },
    { role: 'editMenu' },
    {
      label: 'View',
      submenu: [
        {
          label: 'Toggle Sidebar',
          accelerator: 'CmdOrCtrl+\\',
          click: () => sendToRenderer('menu:action', 'toggle-sidebar'),
        },
        {
          label: 'Toggle Activity',
          accelerator: 'Shift+CmdOrCtrl+A',
          click: () => sendToRenderer('menu:action', 'toggle-activity'),
        },
        {
          label: 'Toggle Office',
          accelerator: 'Shift+CmdOrCtrl+O',
          click: () => sendToRenderer('menu:action', 'toggle-office'),
        },
        { type: 'separator' },
        {
          label: 'Theme',
          submenu: [
            {
              label: 'Dark',
              type: 'radio',
              checked: theme === 'dark',
              click: () => applyThemeSetting('dark'),
            },
            {
              label: 'Light',
              type: 'radio',
              checked: theme === 'light',
              click: () => applyThemeSetting('light'),
            },
            {
              label: 'System',
              type: 'radio',
              checked: theme === 'system',
              click: () => applyThemeSetting('system'),
            },
          ],
        },
        { type: 'separator' },
        { role: 'zoomIn' },
        { role: 'zoomOut' },
        { role: 'resetZoom' },
        { type: 'separator' },
        { role: 'togglefullscreen' },
        ...(!app.isPackaged
          ? [{ type: 'separator' }, { role: 'toggleDevTools' }]
          : []),
      ],
    },
    {
      label: 'Chat',
      submenu: [
        {
          label: 'New Chat',
          accelerator: 'CmdOrCtrl+N',
          click: () => sendToRenderer('menu:action', 'new-chat'),
        },
        {
          label: 'Rename…',
          accelerator: 'Shift+CmdOrCtrl+R',
          click: () => sendToRenderer('menu:action', 'rename-current'),
        },
        {
          label: 'Delete…',
          accelerator: 'CmdOrCtrl+Backspace',
          click: () => sendToRenderer('menu:action', 'delete-current'),
        },
        { type: 'separator' },
        {
          label: 'Focus Search',
          accelerator: 'CmdOrCtrl+K',
          click: () => sendToRenderer('menu:action', 'focus-search'),
        },
        {
          label: 'Focus Composer',
          accelerator: 'Shift+CmdOrCtrl+L',
          click: () => sendToRenderer('menu:action', 'focus-composer'),
        },
      ],
    },
    { role: 'windowMenu' },
    {
      role: 'help',
      submenu: [
        {
          label: 'aanya on GitHub',
          click: async () => {
            await shell.openExternal('https://github.com');
          },
        },
      ],
    },
  ];

  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function applyThemeSetting(theme) {
  nativeTheme.themeSource = theme;
  settings.theme = theme;
  persistSettings();
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.setBackgroundColor(bgForTheme(theme));
  }
  emitEffectiveTheme();
  buildMenu();
  sendToRenderer('settings:changed', settingsLib.maskForRenderer(settings));
}

async function pushHealth() {
  const h = await api.health();
  sendToRenderer('server:health', h);
  if (!h.ok) {
    if (!healthTimer) {
      healthTimer = setInterval(() => {
        pushHealth();
      }, 30000);
    }
  } else if (healthTimer) {
    clearInterval(healthTimer);
    healthTimer = null;
  }
  return h;
}

function registerIpc() {
  ipcMain.handle('api:request', async (_e, payload) => {
    if (!payload || typeof payload !== 'object') throw serializeErr(new ApiError({ kind: 'http', message: 'bad payload', raw: '' }));
    const { method, path: p, query, body } = payload;
    const allowed = new Set(['method', 'path', 'query', 'body']);
    for (const k of Object.keys(payload)) {
      if (!allowed.has(k)) throw serializeErr(new ApiError({ kind: 'http', message: `unknown field: ${k}`, raw: '' }));
    }
    try {
      return await api.request({ method, path: p, query, body });
    } catch (err) {
      throw serializeErr(err);
    }
  });

  ipcMain.handle('stream:start', async (_e, payload) => {
    if (!payload || typeof payload !== 'object') throw new Error('bad payload');
    const { requestId, conversationId, text, attachments } = payload;
    if (typeof requestId !== 'string' || !requestId) throw new Error('requestId required');
    if (typeof conversationId !== 'string') throw new Error('conversationId required');
    if (typeof text !== 'string') throw new Error('text required');

    if (streams.has(requestId)) {
      streams.get(requestId).abort();
      streams.delete(requestId);
    }
    const ac = new AbortController();
    streams.set(requestId, ac);

    const url = api.baseUrl() + '/ask/stream';
    const body = { text, conversation_id: conversationId };
    if (attachments) body.attachments = attachments;

    // Fire and forget — events pushed via stream:event
    (async () => {
      await streamAsk({
        url,
        token: api.token(),
        body,
        signal: ac.signal,
        onEvent: (event) => {
          sendToRenderer('stream:event', { requestId, conversationId, event });
          if (event && (event.type === 'done' || event.type === 'closed')) {
            streams.delete(requestId);
          }
          if (event && event.type === 'error' && event.status === 401) {
            authState.status = 'auth-failed';
            if (wsClient) wsClient.disconnect();
            sendToRenderer('ws:state', { state: 'auth-failed' });
          }
        },
      });
      streams.delete(requestId);
    })();

    return { started: true };
  });

  ipcMain.handle('stream:abort', async (_e, payload) => {
    const requestId = payload && payload.requestId;
    if (typeof requestId !== 'string') return { aborted: false };
    const ac = streams.get(requestId);
    if (!ac) return { aborted: false };
    ac.abort();
    streams.delete(requestId);
    return { aborted: true };
  });

  ipcMain.handle('ws:reconnect', async () => {
    if (wsClient) wsClient.reconnectNow();
    return { ok: true };
  });

  ipcMain.handle('settings:get', async () => {
    ensureSettings();
    return settingsLib.maskForRenderer(settings);
  });

  ipcMain.handle('settings:set', async (_e, patch) => {
    if (!patch || typeof patch !== 'object') throw new Error('bad payload');
    const allowed = [
      'serverUrl', 'token', 'theme', 'fontSize', 'sidebarOpen',
      'activityOpen', 'sidebarWidth', 'lastConversationId', 'mode',
    ];
    let reconnect = false;
    for (const k of Object.keys(patch)) {
      if (!allowed.includes(k)) throw new Error(`unknown field: ${k}`);
    }
    if (patch.serverUrl !== undefined) {
      if (typeof patch.serverUrl !== 'string') throw new Error('serverUrl must be string');
      settings.serverUrl = patch.serverUrl.replace(/\/+$/, '');
      reconnect = true;
    }
    if (patch.token !== undefined) {
      if (typeof patch.token !== 'string') throw new Error('token must be string');
      // blank = keep existing
      if (patch.token.trim()) {
        settings.token = patch.token.trim();
        reconnect = true;
      }
    }
    if (patch.theme !== undefined) {
      if (!['dark', 'light', 'system'].includes(patch.theme)) throw new Error('bad theme');
      settings.theme = patch.theme;
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.setBackgroundColor(bgForTheme(settings.theme));
      }
      emitEffectiveTheme();
      buildMenu();
    }
    if (patch.fontSize !== undefined) {
      const n = Number(patch.fontSize);
      if (!Number.isFinite(n) || n < 13 || n > 18) throw new Error('fontSize 13–18');
      settings.fontSize = Math.round(n);
    }
    if (patch.sidebarOpen !== undefined) settings.sidebarOpen = !!patch.sidebarOpen;
    if (patch.activityOpen !== undefined) settings.activityOpen = !!patch.activityOpen;
    if (patch.sidebarWidth !== undefined) settings.sidebarWidth = Number(patch.sidebarWidth) || 260;
    if (patch.lastConversationId !== undefined) {
      settings.lastConversationId = patch.lastConversationId;
    }
    if (patch.mode !== undefined) {
      if (!['chat', 'office'].includes(patch.mode)) throw new Error('bad mode');
      settings.mode = patch.mode;
    }
    persistSettings();

    if (reconnect) {
      api.resetAuth();
      if (wsClient) wsClient.reconnectNow();
      pushHealth();
    }
    return settingsLib.maskForRenderer(settings);
  });

  ipcMain.handle('server:health', async () => pushHealth());

  ipcMain.handle('files:fetch', async (_e, payload) => {
    if (!payload || typeof payload.fileId !== 'string') throw new Error('fileId required');
    const fileId = payload.fileId;
    const MAX = 25 * 1024 * 1024;
    let res;
    try {
      res = await fetch(api.baseUrl() + `/files/${encodeURIComponent(fileId)}`, {
        headers: { Authorization: `Bearer ${api.token()}` },
      });
    } catch (err) {
      throw serializeErr(new ApiError({
        kind: 'unreachable',
        message: api.humanizeError(err.message),
        raw: err.message,
      }));
    }
    if (!res.ok) {
      const text = await res.text().catch(() => '');
      throw serializeErr(new ApiError({
        kind: res.status === 401 ? 'auth' : 'http',
        status: res.status,
        message: api.humanizeError(text || res.statusText),
        raw: text,
      }));
    }
    const contentType = res.headers.get('content-type') || 'application/octet-stream';
    const disposition = res.headers.get('content-disposition') || '';
    let filename = 'file';
    const m = disposition.match(/filename\*?=(?:UTF-8''|")?([^\";]+)/i);
    if (m) filename = decodeURIComponent(m[1].replace(/"/g, ''));
    const buf = Buffer.from(await res.arrayBuffer());
    if (buf.length > MAX) {
      const { canceled, filePath } = await dialog.showSaveDialog(mainWindow, {
        defaultPath: filename,
      });
      if (!canceled && filePath) {
        fs.writeFileSync(filePath, buf);
      }
      return { tooLarge: true, filename, size: buf.length };
    }
    const dataUrl = `data:${contentType};base64,${buf.toString('base64')}`;
    return { dataUrl, filename, contentType, size: buf.length };
  });

  ipcMain.handle('shell:openExternal', async (_e, payload) => {
    const url = payload && payload.url;
    if (typeof url !== 'string') throw new Error('url required');
    let parsed;
    try {
      parsed = new URL(url);
    } catch {
      throw new Error('invalid url');
    }
    if (!['http:', 'https:', 'mailto:'].includes(parsed.protocol)) {
      throw new Error('scheme not allowed');
    }
    await shell.openExternal(url);
    return { ok: true };
  });
}

function serializeErr(err) {
  // Electron's invoke rejection often keeps only `message`. Encode the full
  // ApiError as a JSON prefix so the renderer can always recover kind/status/raw.
  if (err instanceof ApiError) {
    const payload = err.toJSON();
    const e = new Error('AANYA_API_ERROR:' + JSON.stringify(payload));
    e.name = 'ApiError';
    Object.assign(e, payload);
    return e;
  }
  return err;
}

function startWs() {
  wsClient = createWsClient({
    getSettings,
    authState,
    onState: (s) => sendToRenderer('ws:state', s),
    onEvent: (ev) => sendToRenderer('ws:event', ev),
  });
  wsClient.connect();
}

function abortAllStreams() {
  for (const [, ac] of streams) {
    try { ac.abort(); } catch { /* ignore */ }
  }
  streams.clear();
}

app.whenReady().then(() => {
  app.setName('aanya');
  ensureSettings();
  nativeTheme.themeSource = (settings && settings.theme) || 'dark';
  if (process.platform === 'darwin' && fs.existsSync(ICON_PATH)) {
    try {
      app.dock.setIcon(ICON_PATH);
    } catch {
      /* ignore */
    }
  }
  registerIpc();
  buildMenu();
  createWindow();
  startWs();

  nativeTheme.on('updated', () => {
    if (settings && settings.theme === 'system') {
      emitEffectiveTheme();
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.setBackgroundColor(bgForTheme('system'));
      }
    }
  });
});

app.on('window-all-closed', () => {
  // macOS convention is to keep the app alive with no windows. When we were
  // started by `aanya-desktop` (which also owns the backend and tears both
  // down together), closing the window is the user closing the app.
  if (process.platform !== 'darwin' || process.env.AANYA_DESKTOP_QUIT_ON_CLOSE === '1') {
    app.quit();
  }
});

app.on('activate', () => {
  if (BrowserWindow.getAllWindows().length === 0) {
    createWindow();
  } else if (mainWindow) {
    mainWindow.focus();
  }
});

app.on('before-quit', () => {
  abortAllStreams();
  if (wsClient) wsClient.disconnect();
  if (settings) persistSettings();
  if (healthTimer) clearInterval(healthTimer);
});
