'use strict';

// Bridge for the listening indicator pill: state in, stop out. Nothing else.
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('aanyaListenPill', {
  stop: () => ipcRenderer.invoke('listen:stop', {}),
  onState: (handler) => {
    const wrapped = (_e, data) => handler(data);
    ipcRenderer.on('listen:state', wrapped);
    return () => ipcRenderer.removeListener('listen:state', wrapped);
  },
});
