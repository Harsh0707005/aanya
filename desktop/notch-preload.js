'use strict';

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('aanyaNotch', {
  onVoice(handler) {
    if (typeof handler !== 'function') return () => {};
    const wrapped = (_event, payload) => {
      try {
        handler(payload);
      } catch {
        /* ignore */
      }
    };
    ipcRenderer.on('notch:voice', wrapped);
    return () => {
      try {
        ipcRenderer.removeListener('notch:voice', wrapped);
      } catch {
        /* ignore */
      }
    };
  },
  ready() {
    return ipcRenderer.invoke('notch:ready');
  },
  onStatus(handler) {
    if (typeof handler !== 'function') return () => {};
    const wrapped = (_event, payload) => {
      try {
        handler(payload);
      } catch {
        /* ignore */
      }
    };
    ipcRenderer.on('notch:status', wrapped);
    return () => {
      try {
        ipcRenderer.removeListener('notch:status', wrapped);
      } catch {
        /* ignore */
      }
    };
  },
});
