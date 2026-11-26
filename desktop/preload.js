'use strict';

const { contextBridge, ipcRenderer, webUtils } = require('electron');

function invoke(channel, payload) {
  return ipcRenderer.invoke(channel, payload);
}

function on(channel, handler) {
  const wrapped = (_event, data) => handler(data);
  ipcRenderer.on(channel, wrapped);
  return () => ipcRenderer.removeListener(channel, wrapped);
}

contextBridge.exposeInMainWorld('aanya', {
  apiRequest: (payload) => invoke('api:request', payload),
  streamStart: (payload) => invoke('stream:start', payload),
  streamAbort: (payload) => invoke('stream:abort', payload),
  onStreamEvent: (handler) => on('stream:event', handler),
  // Command log (GET /logs/stream): scope 'device' for everyone, 'server' admin-only.
  logsStart: (payload) => invoke('logs:start', payload),
  logsStop: (payload) => invoke('logs:stop', payload),
  onLogsEvent: (handler) => on('logs:event', handler),
  wsReconnect: () => invoke('ws:reconnect', {}),
  onWsState: (handler) => on('ws:state', handler),
  onWsEvent: (handler) => on('ws:event', handler),
  // Dictation: speak instead of typing (lib/dictation.js).
  dictationStart: () => invoke('dictation:start', {}),
  dictationChunk: (buf) => ipcRenderer.send('dictation:chunk', buf),
  dictationStop: () => invoke('dictation:stop', {}),
  dictationCancel: () => invoke('dictation:cancel', {}),
  onDictationPartial: (handler) => on('dictation:partial', handler),
  onDictationLimit: (handler) => on('dictation:limit', handler),
  settingsGet: () => invoke('settings:get', {}),
  settingsSet: (patch) => invoke('settings:set', patch),
  onSettingsChanged: (handler) => on('settings:changed', handler),
  notchStatus: () => invoke('notch:status', {}),
  notchProbe: () => invoke('notch:probe', {}),
  serverHealth: () => invoke('server:health', {}),
  onServerHealth: (handler) => on('server:health', handler),
  filesFetch: (payload) => invoke('files:fetch', payload),
  filesSave: (payload) => invoke('files:save', payload),
  filesOpen: (payload) => invoke('files:open', payload),
  filesUpload: (payload) => invoke('files:upload', payload),
  // A pasted screenshot or file with no path on disk: keep its bytes in a temp file.
  filesStagePasted: (payload) => invoke('files:stagePasted', payload),
  pickAttachments: () => invoke('dialog:pickFiles', {}),
  memoryImportPick: () => invoke('memimport:pick', {}),
  memoryImportUpload: (payload) => invoke('memimport:upload', payload),
  // Electron 32+ removed File.path; webUtils.getPathForFile is the
  // preload-only replacement (must be called here, not in the renderer).
  // Called synchronously by the renderer with a real DOM File from a drop.
  getPathForFile: (file) => {
    try {
      return webUtils.getPathForFile(file);
    } catch {
      return null;
    }
  },
  openExternal: (url) => invoke('shell:openExternal', { url }),
  resolvePaths: (paths) => invoke('paths:resolve', { paths }),
  revealPath: (path) => invoke('paths:reveal', { path }),
  openAanyaBrowser: (url) => invoke('browser:openForUser', { url }),
  onThemeEffective: (handler) => on('theme:effective', handler),
  onMenuAction: (handler) => on('menu:action', handler),
  authStatus: () => invoke('auth:status', {}),
  authLogin: (payload) => invoke('auth:login', payload),
  authSignup: (payload) => invoke('auth:signup', payload),
  authLogout: () => invoke('auth:logout', {}),
  authOpenSignup: () => invoke('auth:openSignup', {}),
  authRetry: () => invoke('auth:retry', {}),
  onAuthChanged: (handler) => on('auth:changed', handler),
  onAuthDeepLinkError: (handler) => on('auth:deep-link-error', handler),
  // First-run-after-update walkthrough. get() asks main whether THIS profile
  // just updated onto a version that has one; get({force:true}) is the
  // "show me anyway" path (the aanya menu's what's new item).
  walkthroughGet: (payload) => invoke('walkthrough:get', payload || {}),
  walkthroughMark: (payload) => invoke('walkthrough:mark', payload || {}),
  // First-run setup (onboarding), keyed by the signed-in person. get() asks
  // main whether THIS person should see it now; get({force:true}) is the
  // aanya menu's "Set Up aanya…". mark() records completed/skipped + choices.
  onboardingGet: (payload) => invoke('onboarding:get', payload || {}),
  onboardingMark: (payload) => invoke('onboarding:mark', payload || {}),
  // macOS privacy: read microphone/screen status, ask for the mic (the only
  // prompt the OS lets us trigger), or open the right System Settings pane.
  permissionsGet: () => invoke('permissions:get', {}),
  permissionsAskMic: () => invoke('permissions:askMic', {}),
  permissionsOpenSettings: (payload) => invoke('permissions:openSettings', payload || {}),
  updateGet: () => invoke('update:get', {}),
  updateCheck: () => invoke('update:check', {}),
  updateInstall: () => invoke('update:install', {}),
  onUpdateStatus: (handler) => on('update:status', handler),
  deviceStatus: () => invoke('device:status', {}),
  // Learn mode (teach by demonstration): start/stop the recording, live state.
  learnStart: (payload) => invoke('learn:start', payload || {}),
  learnStop: () => invoke('learn:stop', {}),
  learnStatus: () => invoke('learn:status', {}),
  onLearnState: (handler) => on('learn:state', handler),
  // Listening to a meeting or conversation: start/stop, live state.
  listenStart: (payload) => invoke('listen:start', payload || {}),
  listenStop: () => invoke('listen:stop', {}),
  listenStatus: () => invoke('listen:status', {}),
  onListenState: (handler) => on('listen:state', handler),
});
