'use strict';

/**
 * Hidden recorder page for Linux teach mode (see lib/linux/learn-recorder.js).
 * Screen via getDisplayMedia (Electron answers it with desktopCapturer),
 * microphone via getUserMedia, both into one MediaRecorder (webm, vp8+opus).
 * Chunks go to main as they are produced; "stopped" is sent only after every
 * chunk has, so the file on disk is complete when main hears it.
 */
(function () {
  const api = window.aanyaRec;
  let rec = null;
  let tracks = [];
  let startedAt = 0;
  let pending = [];
  let stopping = false;

  function pickMime() {
    const cands = ['video/webm;codecs=vp8,opus', 'video/webm;codecs=vp9,opus', 'video/webm;codecs=vp8', 'video/webm'];
    for (const c of cands) { try { if (MediaRecorder.isTypeSupported(c)) return c; } catch { /* next */ } }
    return '';
  }

  async function begin(cfg) {
    const fps = Math.max(1, Math.min(10, Number(cfg && cfg.fps) || 2));
    const edge = Math.max(480, Number(cfg && cfg.maxEdge) || 1440);
    let screen;
    try {
      screen = await navigator.mediaDevices.getDisplayMedia({
        video: { frameRate: { ideal: fps, max: fps }, width: { max: edge }, height: { max: edge } },
        audio: false,
      });
    } catch (err) {
      api.error(`screen: ${(err && (err.message || err.name)) || err}`);
      return;
    }
    let mic = 'denied';
    let micStream = null;
    try {
      micStream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
      mic = 'granted';
    } catch { mic = 'denied'; }
    const video = screen.getVideoTracks()[0];
    try { await video.applyConstraints({ frameRate: { max: fps } }); } catch { /* best-effort */ }
    tracks = [video, ...(micStream ? micStream.getAudioTracks() : [])];
    const stream = new MediaStream(tracks);
    const mimeType = pickMime();
    try {
      rec = new MediaRecorder(stream, Object.assign({ videoBitsPerSecond: 1200000, audioBitsPerSecond: 48000 }, mimeType ? { mimeType } : {}));
    } catch (err) {
      api.error(`recorder: ${(err && err.message) || err}`);
      return;
    }
    rec.ondataavailable = (e) => {
      if (!e.data || !e.data.size) return;
      const p = e.data.arrayBuffer().then((buf) => api.chunk(buf)).catch(() => {});
      pending.push(p);
    };
    rec.onerror = (e) => api.error(String((e && e.error && e.error.message) || e.error || 'MediaRecorder error'));
    rec.onstop = async () => {
      const ps = pending; pending = [];
      try { await Promise.all(ps); } catch { /* ignore */ }
      api.stopped({ duration_ms: Date.now() - startedAt, mime: rec.mimeType || mimeType });
    };
    // The user may end the share from the system's own "stop sharing" control.
    video.onended = () => stop();
    rec.start(1000);
    startedAt = Date.now();
    const s = video.getSettings ? video.getSettings() : {};
    api.ready({ ok: true, mic, width: s.width || 0, height: s.height || 0, mime: rec.mimeType || mimeType });
  }

  function stop() {
    if (stopping) return;
    stopping = true;
    try {
      if (rec && rec.state !== 'inactive') { try { rec.requestData(); } catch { /* ignore */ } rec.stop(); }
      else api.stopped({ duration_ms: startedAt ? Date.now() - startedAt : 0 });
    } catch (err) { api.error(`stop: ${(err && err.message) || err}`); }
    for (const t of tracks) { try { t.stop(); } catch { /* ignore */ } }
  }

  api.onStart((cfg) => { begin(cfg).catch((err) => api.error(String((err && err.message) || err))); });
  api.onStop(() => stop());
})();
