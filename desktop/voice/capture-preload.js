'use strict';

/**
 * Preload bridge for the hidden voice capture window.
 * Tiny API only — mic PCM in, WAV playback out, errors up.
 */

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('aanyaVoice', {
  onPcm(handler) {
    if (typeof handler !== 'function') return () => {};
    // Renderer posts PCM via ipc; main listens. This side: push from worklet
    // goes through invoke so main gets ArrayBuffer.
    return () => {};
  },
  /**
   * Send one Int16 PCM block (ArrayBuffer / TypedArray) to main.
   * channel ('raw' | 'proc') tags which capture path produced it. Omitted
   * channel keeps the legacy bare-buffer message.
   */
  sendPcm(samples, channel) {
    try {
      let buf;
      if (samples instanceof ArrayBuffer) buf = samples;
      else if (ArrayBuffer.isView(samples)) {
        buf = samples.buffer.slice(samples.byteOffset, samples.byteOffset + samples.byteLength);
      } else return;
      if (channel) {
        ipcRenderer.send('voice-capture:pcm', { channel: String(channel), data: buf });
      } else {
        ipcRenderer.send('voice-capture:pcm', buf);
      }
    } catch {
      /* ignore */
    }
  },
  reportReady() {
    return ipcRenderer.invoke('voice-capture:ready');
  },
  reportError(msg, code) {
    try {
      ipcRenderer.send('voice-capture:error', { message: String(msg || ''), code: code || '' });
    } catch {
      /* ignore */
    }
  },
  reportPlaybackEnded(ok) {
    try {
      ipcRenderer.send('voice-capture:playback-ended', { ok: !!ok });
    } catch {
      /* ignore */
    }
  },
  onPlay(handler) {
    if (typeof handler !== 'function') return () => {};
    const wrapped = (_e, payload) => {
      try { handler(payload); } catch { /* ignore */ }
    };
    ipcRenderer.on('voice-capture:play', wrapped);
    return () => {
      try { ipcRenderer.removeListener('voice-capture:play', wrapped); } catch { /* ignore */ }
    };
  },
  onStopPlayback(handler) {
    if (typeof handler !== 'function') return () => {};
    const wrapped = () => {
      try { handler(); } catch { /* ignore */ }
    };
    ipcRenderer.on('voice-capture:stop-playback', wrapped);
    return () => {
      try { ipcRenderer.removeListener('voice-capture:stop-playback', wrapped); } catch { /* ignore */ }
    };
  },
  onStartMic(handler) {
    if (typeof handler !== 'function') return () => {};
    const wrapped = () => {
      try { handler(); } catch { /* ignore */ }
    };
    ipcRenderer.on('voice-capture:start-mic', wrapped);
    return () => {
      try { ipcRenderer.removeListener('voice-capture:start-mic', wrapped); } catch { /* ignore */ }
    };
  },
  onStopMic(handler) {
    if (typeof handler !== 'function') return () => {};
    const wrapped = () => {
      try { handler(); } catch { /* ignore */ }
    };
    ipcRenderer.on('voice-capture:stop-mic', wrapped);
    return () => {
      try { ipcRenderer.removeListener('voice-capture:stop-mic', wrapped); } catch { /* ignore */ }
    };
  },
});
