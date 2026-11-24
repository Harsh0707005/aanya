'use strict';

// Bridge for the hidden listening recorder window: start/stop in; ready,
// audio pieces, levels, stopped and errors out. Nothing else.
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('aanyaListenRec', {
  onStart: (handler) => { ipcRenderer.on('listenrec:start', (_e, cfg) => handler(cfg)); },
  onStop: (handler) => { ipcRenderer.on('listenrec:stop', () => handler()); },
  ready: (info) => ipcRenderer.send('listenrec:ready', info),
  piece: (meta, buf) => ipcRenderer.send('listenrec:piece', meta, buf),
  level: (info) => ipcRenderer.send('listenrec:level', info),
  ended: (info) => ipcRenderer.send('listenrec:ended', info),
  stopped: (info) => ipcRenderer.send('listenrec:stopped', info),
  error: (msg) => ipcRenderer.send('listenrec:error', String(msg)),
});
