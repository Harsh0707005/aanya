'use strict';

// Bridge for the hidden Linux teach-mode recorder window: start/stop in,
// ready / video chunks / stopped / error out. Nothing else.
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('aanyaRec', {
  onStart: (handler) => { ipcRenderer.on('learnrec:start', (_e, cfg) => handler(cfg)); },
  onStop: (handler) => { ipcRenderer.on('learnrec:stop', () => handler()); },
  ready: (info) => ipcRenderer.send('learnrec:ready', info),
  chunk: (buf) => ipcRenderer.send('learnrec:chunk', buf),
  stopped: (info) => ipcRenderer.send('learnrec:stopped', info),
  error: (msg) => ipcRenderer.send('learnrec:error', String(msg)),
});
