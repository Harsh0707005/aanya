'use strict';

/**
 * Hidden capture renderer: mic @16 kHz → Int16 PCM blocks to main,
 * and WAV playback from main.
 *
 * Two concurrent captures of the same mic:
 *   raw       — Chromium DSP off. Wake scorer only (trained on raw audio).
 *   processed — echoCancellation + noiseSuppression + autoGainControl.
 *               Endpointer, transcription, and barge-in. Playback is an
 *               HTMLAudioElement in this same page, so Chromium AEC can
 *               cancel it. The mic is never muted during playback.
 */

const SAMPLE_RATE = 16000;

const RAW_CONSTRAINTS = {
  channelCount: 1,
  echoCancellation: false,
  noiseSuppression: false,
  autoGainControl: false,
};

const PROCESSED_CONSTRAINTS = {
  channelCount: 1,
  echoCancellation: true,
  noiseSuppression: true,
  autoGainControl: true,
};

let audioCtx = null;
let mediaStream = null;
let streams = [];
let graphNodes = [];
let playingAudio = null;
let playUrl = null;
let micStarting = false;

function reportError(err) {
  const name = (err && err.name) || '';
  const msg = (err && err.message) || String(err || 'unknown error');
  let human = msg;
  let code = name || 'error';
  if (name === 'NotAllowedError' || name === 'PermissionDeniedError') {
    human = 'Microphone access denied. Enable it in System Settings → Privacy & Security → Microphone.';
    code = 'NotAllowedError';
  } else if (name === 'NotFoundError' || name === 'DevicesNotFoundError') {
    human = 'No microphone found.';
    code = 'NotFoundError';
  }
  if (window.aanyaVoice && typeof window.aanyaVoice.reportError === 'function') {
    window.aanyaVoice.reportError(human, code);
  }
}

function reportFallback(human) {
  if (window.aanyaVoice && typeof window.aanyaVoice.reportError === 'function') {
    window.aanyaVoice.reportError(human, 'AecFallback');
  }
}

function errText(err) {
  if (!err) return 'unknown error';
  return (err.message || err.name || String(err));
}

function wireStream(stream, channel) {
  const sourceNode = audioCtx.createMediaStreamSource(stream);
  const workletNode = new AudioWorkletNode(audioCtx, 'pcm-capture', {
    processorOptions: { channel },
  });
  workletNode.port.onmessage = (ev) => {
    try {
      if (!window.aanyaVoice || typeof window.aanyaVoice.sendPcm !== 'function') return;
      const msg = ev.data;
      if (msg && typeof msg === 'object' && msg.data) {
        window.aanyaVoice.sendPcm(msg.data, msg.channel || channel);
      } else {
        window.aanyaVoice.sendPcm(msg, channel);
      }
    } catch {
      /* ignore */
    }
  };
  // Keep the graph alive without audible output.
  const mute = audioCtx.createGain();
  mute.gain.value = 0;
  sourceNode.connect(workletNode);
  workletNode.connect(mute);
  mute.connect(audioCtx.destination);
  graphNodes.push({ sourceNode, workletNode });
}

async function startMic() {
  if (micStarting || mediaStream) return;
  micStarting = true;
  try {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      throw Object.assign(new Error('getUserMedia unavailable'), { name: 'NotFoundError' });
    }
    let rawStream = null;
    let procStream = null;
    let rawErr = null;
    let procErr = null;
    try {
      rawStream = await navigator.mediaDevices.getUserMedia({ audio: RAW_CONSTRAINTS });
    } catch (err) {
      rawErr = err;
    }
    try {
      procStream = await navigator.mediaDevices.getUserMedia({ audio: PROCESSED_CONSTRAINTS });
    } catch (err) {
      procErr = err;
    }
    if (!rawStream && !procStream) {
      throw rawErr || procErr || Object.assign(new Error('getUserMedia failed'), { name: 'NotFoundError' });
    }

    audioCtx = new AudioContext({ sampleRate: SAMPLE_RATE });
    if (audioCtx.state === 'suspended') {
      try { await audioCtx.resume(); } catch { /* ignore */ }
    }
    await audioCtx.audioWorklet.addModule('./pcm-worklet.js');

    if (rawStream && procStream) {
      wireStream(rawStream, 'raw');
      wireStream(procStream, 'proc');
      streams = [rawStream, procStream];
    } else if (rawStream) {
      // Processed open failed: raw feeds both paths. Never silent about it.
      wireStream(rawStream, 'raw');
      wireStream(rawStream, 'proc');
      streams = [rawStream];
      reportFallback(
        'Echo-cancelled microphone unavailable (' + errText(procErr)
        + '). Using the raw mic for both wake and barge-in.'
      );
    } else {
      wireStream(procStream, 'raw');
      wireStream(procStream, 'proc');
      streams = [procStream];
      reportFallback(
        'Raw microphone unavailable (' + errText(rawErr)
        + '). Using the processed mic for both wake and barge-in.'
      );
    }
    mediaStream = streams[0];
    if (window.aanyaVoice && typeof window.aanyaVoice.reportReady === 'function') {
      try { await window.aanyaVoice.reportReady(); } catch { /* ignore */ }
    }
  } catch (err) {
    await stopMic();
    reportError(err);
  } finally {
    micStarting = false;
  }
}

async function stopMic() {
  try {
    for (const node of graphNodes) {
      try { if (node.workletNode) node.workletNode.port.onmessage = null; } catch { /* ignore */ }
      try { if (node.workletNode) node.workletNode.disconnect(); } catch { /* ignore */ }
      try { if (node.sourceNode) node.sourceNode.disconnect(); } catch { /* ignore */ }
    }
    graphNodes = [];
    for (const stream of streams) {
      for (const t of stream.getTracks()) {
        try { t.stop(); } catch { /* ignore */ }
      }
    }
    streams = [];
    mediaStream = null;
    if (audioCtx) {
      try { await audioCtx.close(); } catch { /* ignore */ }
      audioCtx = null;
    }
  } catch {
    /* ignore */
  }
}

function stopPlayback() {
  try {
    if (playingAudio) {
      try { playingAudio.pause(); } catch { /* ignore */ }
      try { playingAudio.src = ''; } catch { /* ignore */ }
      playingAudio = null;
    }
    if (playUrl) {
      try { URL.revokeObjectURL(playUrl); } catch { /* ignore */ }
      playUrl = null;
    }
  } catch {
    /* ignore */
  }
}

function playWav(payload) {
  stopPlayback();
  try {
    let bytes;
    if (payload && payload.wav instanceof ArrayBuffer) {
      bytes = payload.wav;
    } else if (payload && ArrayBuffer.isView(payload.wav)) {
      bytes = payload.wav.buffer.slice(
        payload.wav.byteOffset,
        payload.wav.byteOffset + payload.wav.byteLength
      );
    } else if (payload instanceof ArrayBuffer) {
      bytes = payload;
    } else {
      throw new Error('no wav bytes');
    }
    const blob = new Blob([bytes], { type: 'audio/wav' });
    playUrl = URL.createObjectURL(blob);
    const audio = new Audio(playUrl);
    playingAudio = audio;
    audio.onended = () => {
      stopPlayback();
      if (window.aanyaVoice) window.aanyaVoice.reportPlaybackEnded(true);
    };
    audio.onerror = () => {
      stopPlayback();
      if (window.aanyaVoice) window.aanyaVoice.reportPlaybackEnded(false);
    };
    const p = audio.play();
    if (p && typeof p.catch === 'function') {
      p.catch((err) => {
        reportError(err);
        stopPlayback();
        if (window.aanyaVoice) window.aanyaVoice.reportPlaybackEnded(false);
      });
    }
  } catch (err) {
    reportError(err);
    if (window.aanyaVoice) window.aanyaVoice.reportPlaybackEnded(false);
  }
}

if (window.aanyaVoice) {
  window.aanyaVoice.onStartMic(() => { startMic(); });
  window.aanyaVoice.onStopMic(() => { stopMic(); });
  window.aanyaVoice.onPlay((payload) => { playWav(payload); });
  window.aanyaVoice.onStopPlayback(() => {
    stopPlayback();
    if (window.aanyaVoice) window.aanyaVoice.reportPlaybackEnded(true);
  });
}

// Auto-start mic when the page loads (engine shows the window then sends start,
// but also start here so a reload recovers).
startMic();
