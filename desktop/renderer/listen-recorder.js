'use strict';

/**
 * Hidden recorder page for listening (see lib/listen-recorder.js).
 *
 * Two tracks, kept apart so the brain can tell the person from everyone else:
 *   mic     the microphone (getUserMedia)
 *   system  the computer's own sound: on macOS and Windows through
 *           getDisplayMedia, which Electron answers with loopback audio; on
 *           Linux the sound server's "Monitor of ..." input device
 *
 * Each track is recorded as a run of short, complete webm/opus files ("pieces"),
 * about a minute each, cut at a quiet moment where there is one so a word is
 * not split. A new recorder is started before the old one is stopped, so
 * nothing is lost between pieces. Every piece goes to main as it is finished,
 * with whether anything was said in it.
 */
(function () {
  const api = window.aanyaListenRec;
  if (!api) return;

  const TICK_MS = 100;
  const SPEECH_RMS = 0.012;     // above this the block counts as someone speaking
  const QUIET_MS = 450;         // this long below it is a pause worth cutting at
  const MIN_VOICED_MS = 350;    // less speech than this and the piece is called silent

  let cfg = { minPieceMs: 45000, maxPieceMs: 75000 };
  let t0 = 0;
  let ctx = null;
  let timer = null;
  let stopping = false;
  const tracks = [];            // {source, stream, analyser, buf, rec, seq, pieceStart, voicedMs, quietMs, peak}
  const flushing = [];

  function pickMime() {
    for (const c of ['audio/webm;codecs=opus', 'audio/webm']) {
      try { if (MediaRecorder.isTypeSupported(c)) return c; } catch { /* next */ }
    }
    return '';
  }

  function startRecorder(tr) {
    const mimeType = pickMime();
    const rec = new MediaRecorder(tr.out.stream, Object.assign({ audioBitsPerSecond: 24000 }, mimeType ? { mimeType } : {}));
    const chunks = [];
    const meta = { source: tr.source, seq: tr.seq++, start_ms: Date.now() - t0 };
    rec.ondataavailable = (e) => { if (e.data && e.data.size) chunks.push(e.data); };
    rec._done = new Promise((resolve) => {
      rec.onstop = async () => {
        try {
          meta.duration_ms = Math.max(0, Date.now() - t0 - meta.start_ms);
          meta.voiced_ms = rec._voicedMs || 0;
          meta.peak = Number((rec._peak || 0).toFixed(4));
          meta.silent = meta.voiced_ms < MIN_VOICED_MS;
          const buf = await new Blob(chunks, { type: rec.mimeType || 'audio/webm' }).arrayBuffer();
          api.piece(meta, buf);
        } catch (err) { api.error(`piece: ${(err && err.message) || err}`); }
        resolve();
      };
    });
    rec._voicedMs = 0;
    rec._peak = 0;
    rec.start();
    tr.rec = rec;
    tr.pieceStart = Date.now();
    tr.quietMs = 0;
  }

  function rotate(tr) {
    const old = tr.rec;
    startRecorder(tr);            // the new one is running before the old one stops
    if (old && old.state !== 'inactive') { flushing.push(old._done); try { old.stop(); } catch { /* ignore */ } }
  }

  function rms(tr) {
    tr.analyser.getFloatTimeDomainData(tr.buf);
    let sum = 0;
    for (let i = 0; i < tr.buf.length; i++) sum += tr.buf[i] * tr.buf[i];
    return Math.sqrt(sum / tr.buf.length);
  }

  let levelTick = 0;
  function tick() {
    const levels = {};
    for (const tr of tracks) {
      const level = rms(tr);
      levels[tr.source] = level;
      const speaking = level >= SPEECH_RMS;
      if (tr.rec) {
        if (speaking) tr.rec._voicedMs += TICK_MS;
        if (level > tr.rec._peak) tr.rec._peak = level;
      }
      tr.quietMs = speaking ? 0 : tr.quietMs + TICK_MS;
      const age = Date.now() - tr.pieceStart;
      if (!stopping && (age >= cfg.maxPieceMs || (age >= cfg.minPieceMs && tr.quietMs >= QUIET_MS))) rotate(tr);
    }
    if (++levelTick % 5 === 0) api.level(levels);
  }

  function closeStream(stream) {
    if (!stream) return;
    stream.getTracks().forEach((t) => { try { t.stop(); } catch { /* ignore */ } });
    if (stream._keep) stream._keep.getTracks().forEach((t) => { try { t.stop(); } catch { /* ignore */ } });
  }

  function attach(tr, stream) {
    tr.stream = stream;
    tr.node = ctx.createMediaStreamSource(stream);
    tr.node.connect(tr.analyser);
    tr.node.connect(tr.out);
    const at = stream.getAudioTracks()[0];
    // The device went away (headphones unplugged, AirPods back in their case).
    if (at) at.addEventListener('ended', () => { if (!stopping && tr.stream === stream) reopen(tr, 0); });
  }

  function addTrack(source, stream) {
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 2048;
    // What is recorded is this node's output, not the device's own stream: the
    // audio clock keeps it running through silence (a system-sound capture
    // sends nothing at all while nothing plays, which would shift every later
    // word earlier in the piece), and a new device can be connected to it
    // without starting a new piece.
    const out = ctx.createMediaStreamDestination();
    const tr = { source, stream: null, node: null, analyser, out, buf: new Float32Array(analyser.fftSize), rec: null,
      seq: 0, pieceStart: 0, quietMs: 0, reopening: false };
    attach(tr, stream);
    tracks.push(tr);
    return tr;
  }

  // A microphone or speaker was connected or removed: open the track again on
  // whatever the computer uses now, into the same recording. Tried a few
  // times, because a Bluetooth device takes a moment to become usable.
  async function reopen(tr, attempt) {
    if (stopping || tr.reopening) return;
    tr.reopening = true;
    let next = null;
    try {
      next = tr.source === 'mic' ? await openMic() : await openSystem(cfg.systemMode);
    } catch (err) {
      tr.reopening = false;
      if (attempt < 6) setTimeout(() => reopen(tr, attempt + 1), 2000);
      else api.ended({ source: tr.source, error: String((err && (err.name || err.message)) || err) });
      return;
    }
    if (stopping) { closeStream(next); tr.reopening = false; return; }
    const old = tr.stream;
    try { if (tr.node) tr.node.disconnect(); } catch { /* ignore */ }
    attach(tr, next);
    closeStream(old);
    tr.reopening = false;
    api.ended({ source: tr.source, reopened: true });
  }

  let changeTimer = null;
  function onDeviceChange() {
    if (stopping) return;
    if (changeTimer) clearTimeout(changeTimer);
    changeTimer = setTimeout(() => {
      for (const tr of tracks) {
        if (tr.source === 'mic' || cfg.reopenSystemOnChange) reopen(tr, 0);
      }
    }, 1500);
  }

  async function openMic() {
    const s = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
    });
    return s;
  }

  async function openSystem(mode) {
    if (mode === 'loopback') {
      // Loopback sound only comes with a video request, and a full-screen capture at
      // full rate is what makes the Mac lag. Ask for the smallest, slowest picture.
      const ds = await navigator.mediaDevices.getDisplayMedia({
        video: { frameRate: { ideal: 1, max: 1 }, width: { max: 160 }, height: { max: 90 } },
        audio: true,
      });
      const audio = ds.getAudioTracks();
      if (!audio.length) { ds.getTracks().forEach((t) => t.stop()); throw new Error('no system audio track'); }
      // The picture is not wanted. It is switched off rather than stopped:
      // on some systems ending the video ends the shared audio with it.
      ds.getVideoTracks().forEach((t) => {
        try { t.enabled = false; } catch { /* ignore */ }
        try { t.applyConstraints({ frameRate: 1, width: 160, height: 90 }).catch(() => {}); } catch { /* ignore */ }
      });
      const s = new MediaStream(audio);
      s._keep = ds;
      return s;
    }
    if (mode === 'monitor') {
      // Labels are only filled in once a microphone permission exists, which it does by now.
      const devs = await navigator.mediaDevices.enumerateDevices();
      const mon = devs.find((d) => d.kind === 'audioinput' && /monitor/i.test(d.label || ''));
      if (!mon) throw new Error('no monitor device');
      return navigator.mediaDevices.getUserMedia({
        audio: { deviceId: { exact: mon.deviceId }, echoCancellation: false, noiseSuppression: false, autoGainControl: false },
      });
    }
    throw new Error('system audio is off');
  }

  async function begin(c) {
    cfg = Object.assign(cfg, c || {});
    const info = { ok: false, mic: false, system: false, micError: '', systemError: '' };
    let mic = null; let sys = null;
    try { mic = await openMic(); info.mic = true; } catch (err) { info.micError = String((err && (err.name || err.message)) || err); }
    if (cfg.systemMode && cfg.systemMode !== 'off') {
      try { sys = await openSystem(cfg.systemMode); info.system = true; } catch (err) { info.systemError = String((err && (err.name || err.message)) || err); }
    } else info.systemError = cfg.systemReason || 'off';
    if (!mic && !sys) { api.ready(info); return; }
    ctx = new AudioContext();
    try { await ctx.resume(); } catch { /* ignore */ }
    t0 = Date.now();
    if (mic) addTrack('mic', mic);
    if (sys) addTrack('system', sys);
    for (const tr of tracks) startRecorder(tr);
    timer = setInterval(tick, TICK_MS);
    try { navigator.mediaDevices.addEventListener('devicechange', onDeviceChange); } catch { /* ignore */ }
    info.ok = true;
    api.ready(info);
  }

  async function stop() {
    if (stopping) return;
    stopping = true;
    if (timer) { clearInterval(timer); timer = null; }
    for (const tr of tracks) {
      if (tr.rec && tr.rec.state !== 'inactive') { flushing.push(tr.rec._done); try { tr.rec.stop(); } catch { /* ignore */ } }
    }
    try { await Promise.all(flushing); } catch { /* ignore */ }
    for (const tr of tracks) closeStream(tr.stream);
    try { if (ctx) await ctx.close(); } catch { /* ignore */ }
    api.stopped({ duration_ms: t0 ? Date.now() - t0 : 0 });
  }

  api.onStart((c) => { begin(c).catch((err) => api.error(String((err && err.message) || err))); });
  api.onStop(() => { stop().catch((err) => api.error(String((err && err.message) || err))); });
})();
