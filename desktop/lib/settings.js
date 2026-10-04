'use strict';

const fs = require('fs');
const path = require('path');

const DEFAULTS = {
  serverUrl: 'http://127.0.0.1:8010',
  token: '',
  theme: 'light',
  fontSize: 15,
  sidebarOpen: true,
  activityOpen: false,
  // Sidebar widths in CSS px; defaults match the stylesheet's own widths.
  // Ranges and clamping live in lib/panel-layout.js (main validates with it).
  sidebarWidth: 268,
  activityWidth: 330,
  // Bumped when the meaning of a stored field changes. Profiles written before
  // 1 carry sidebarWidth: 260 — a dead default nothing ever applied — which
  // must not be mistaken for a width the user chose (see load()).
  layoutVersion: 1,
  lastConversationId: null,
  mode: 'chat', // 'chat' | 'office'
  // Electron-native notch surface over the hardware notch (DMG-shippable;
  // no Python). Off by default — needs the local voice engine socket.
  voiceNotch: false,
  // User setting: whether the Live activity tab exists at all. Distinct from
  // the env-driven devLogs flag (AANYA_DEV_LOGS), which only changes what
  // that tab shows.
  devMode: false,
  window: { x: undefined, y: undefined, width: 1180, height: 760 },
};

function settingsPath(userDataPath) {
  return path.join(userDataPath, 'settings.json');
}

function load(userDataPath) {
  const file = settingsPath(userDataPath);
  try {
    const raw = fs.readFileSync(file, 'utf8');
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === 'object' && parsed.layoutVersion === undefined) {
      delete parsed.sidebarWidth;
      delete parsed.activityWidth;
    }
    return { ...DEFAULTS, ...parsed, window: { ...DEFAULTS.window, ...(parsed.window || {}) } };
  } catch {
    return { ...DEFAULTS, window: { ...DEFAULTS.window } };
  }
}

function save(userDataPath, settings) {
  const file = settingsPath(userDataPath);
  const dir = path.dirname(file);
  fs.mkdirSync(dir, { recursive: true });
  const tmp = file + '.tmp';
  const body = JSON.stringify(settings, null, 2);
  fs.writeFileSync(tmp, body, { mode: 0o600 });
  fs.renameSync(tmp, file);
  try {
    fs.chmodSync(file, 0o600);
  } catch {
    /* best-effort on platforms that don't support chmod */
  }
}

/** Settings safe to send to the renderer — never includes the raw token. */
function maskForRenderer(settings) {
  const token = (settings.token || '').trim();
  const { token: _drop, ...rest } = settings;
  return {
    ...rest,
    tokenSet: token.length > 0,
    tokenHint: token.length >= 4 ? token.slice(-4) : (token || ''),
  };
}

module.exports = { DEFAULTS, load, save, maskForRenderer, settingsPath };
