'use strict';

/**
 * Real-Electron check of dictation: a hidden window, Chromium's fake
 * microphone playing a WAV, and the real capture → IPC → engine → text path.
 *
 *   npx electron scripts/verify-dictation-electron.js <apple|onnx|fallback|server> <clip.wav> [listenMs]
 *
 * `fallback` gives the session a local engine that dies, `server` gives it
 * none; both must come back with the server's text for the same recording.
 * The "server" here is a local stand-in that reports how much audio it got.
 */

const { app, BrowserWindow, ipcMain } = require('electron');
const path = require('path');
const cp = require('child_process');

const mode = process.argv[2] || 'onnx';
const wav = path.resolve(process.argv[3] || '');
const listenMs = Number(process.argv[4] || 11000);

app.commandLine.appendSwitch('no-sandbox'); // the fake microphone reads the WAV from the audio service
app.commandLine.appendSwitch('use-fake-ui-for-media-stream');
app.commandLine.appendSwitch('use-fake-device-for-media-stream');
app.commandLine.appendSwitch('use-file-for-fake-audio-capture', `${wav}%noloop`);

const { createDictation, createModelLoader } = require('../lib/dictation');
const { registerDictationIpc } = require('../lib/dictation-ipc');
const { createMoonshine, modelPresent } = require('../lib/stt-moonshine');

app.whenReady().then(() => {
  if (app.dock) app.dock.hide();
  let serverBytes = 0;
  const dictation = createDictation({
    platform: mode === 'apple' || mode === 'fallback' ? 'darwin' : 'win32',
    spawn: cp.spawn,
    locale: 'en-US',
    locateAppleHelper: mode === 'apple' ? () => path.join(__dirname, '..', 'resources', 'dictate', 'aanya_dictate')
      : mode === 'fallback' ? () => '/usr/bin/false' : null,
    loadModel: mode === 'onnx'
      ? createModelLoader({ modelDir: path.join(__dirname, '..', 'resources', 'stt'), create: createMoonshine, present: modelPresent })
      : async () => null,
    transcribeServer: async (buf) => { serverBytes = buf.length; return `[server got ${(buf.length / 32000).toFixed(1)}s of audio]`; },
    log: (m) => console.error(m),
  });
  registerDictationIpc({ ipcMain, dictation, askMic: async () => ({ granted: true }) });
  ipcMain.handle('api:request', async (_e, payload) => {
    if (payload && payload.harness === 'config') return { listenMs };
    if (payload && payload.harness === 'result') {
      console.log(JSON.stringify({ mode, serverBytes, ...payload, harness: undefined }, null, 1));
      setTimeout(() => app.exit(0), 50);
    }
    return {};
  });
  const win = new BrowserWindow({
    show: false,
    webPreferences: { preload: path.join(__dirname, '..', 'preload.js'), contextIsolation: true, nodeIntegration: false, sandbox: false },
  });
  win.webContents.on('console-message', (_e, _l, msg) => console.error('[page]', msg));
  win.loadFile(path.join(__dirname, 'fixtures', 'dictation-harness.html'));
  setTimeout(() => { console.log(JSON.stringify({ mode, error: 'timed out' })); app.exit(1); }, listenMs + 60000);
});
