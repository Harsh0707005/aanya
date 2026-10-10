'use strict';

/**
 * Hidden capture renderer: one mic @16 kHz → Int16 PCM blocks to main,
 * and WAV playback from main.
 *
 * A single getUserMedia stream, with echo cancellation and noise
 * suppression on and auto gain OFF. AGC is deliberately off because it
 * re-amplifies the AEC residual (measured: early residual stayed tiny,
 * then the late window climbed back to raw level). The wake scorer reads
 * this same echo-cancelled stream — Chromium's echo canceller only removes
 * aanya's OWN playback, leaving Harsh's near-end speech and the level
 * intact (AGC off), so wake is not degraded. Opening a second raw stream
 * was measured to break echo cancellation entirely: macOS/Chromium shares
 * one input pipeline, and two concurrent captures left no reliable
 * cancellation on the processed stream.
 */

const SAMPLE_RATE = 16000;

const MIC_CONSTRAINTS = {
  channelCount: 1,
  echoCancellation: true,
  noiseSuppression: true,
  autoGainControl: false,
};

let audioCtx = null;
let mediaStream = null;
let workletNode = null;
let sourceNode = null;
let playingAudio = null;
let playUrl = null;
let micStarting = false;

/**
 * Report a failure to main. `source` separates the microphone from playback:
 * audio.play() rejects with NotAllowedError under an autoplay policy, and that
 * must never be read as "microphone access denied".
 */
function reportError(err, source) {
  const name = (err && err.name) || '';
  const msg = (err && err.message) || String(err || 'unknown error');
  let human = msg;
  let code = name || 'error';
  if (source === 'playback') {
    code = 'PLAYBACK';
  } else if (name === 'NotAllowedError' || name === 'PermissionDeniedError') {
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

async function startMic() {
  if (micStarting || mediaStream) return;
  micStarting = true;
  try {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      throw Object.assign(new Error('getUserMedia unavailable'), { name: 'NotFoundError' });
    }
    mediaStream = await navigator.mediaDevices.getUserMedia({ audio: MIC_CONSTRAINTS });
    audioCtx = new AudioContext({ sampleRate: SAMPLE_RATE });
    if (audioCtx.state === 'suspended') {
      try { await audioCtx.resume(); } catch { /* ignore */ }
    }
    await audioCtx.audioWorklet.addModule('./pcm-worklet.js');
    sourceNode = audioCtx.createMediaStreamSource(mediaStream);
    workletNode = new AudioWorkletNode(audioCtx, 'pcm-capture');
    workletNode.port.onmessage = (ev) => {
      try {
        if (window.aanyaVoice && typeof window.aanyaVoice.sendPcm === 'function') {
          window.aanyaVoice.sendPcm(ev.data);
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
    if (workletNode) {
      try { workletNode.port.onmessage = null; } catch { /* ignore */ }
      try { workletNode.disconnect(); } catch { /* ignore */ }
      workletNode = null;
    }
    if (sourceNode) {
      try { sourceNode.disconnect(); } catch { /* ignore */ }
      sourceNode = null;
    }
    if (mediaStream) {
      for (const t of mediaStream.getTracks()) {
        try { t.stop(); } catch { /* ignore */ }
      }
      mediaStream = null;
    }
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
        reportError(err, 'playback');
        stopPlayback();
        if (window.aanyaVoice) window.aanyaVoice.reportPlaybackEnded(false);
      });
    }
  } catch (err) {
    reportError(err, 'playback');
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
