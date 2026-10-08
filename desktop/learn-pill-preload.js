'use strict';

// Bridge for the learn-mode recording pill: state in, stop out. Nothing else.
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('aanyaLearnPill', {
  stop: () => ipcRenderer.invoke('learn:stop', {}),
  onState: (handler) => {
    const wrapped = (_e, data) => handler(data);
    ipcRenderer.on('learn:state', wrapped);
    return () => ipcRenderer.removeListener('learn:state', wrapped);
  },
});
