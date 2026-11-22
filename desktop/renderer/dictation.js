/**
 * Microphone capture for dictation (speak instead of typing).
 *
 * Captures 16 kHz mono Int16 PCM with the same AudioWorklet voice mode uses and
 * streams it to the main process, which does the transcribing (on this
 * computer first, the server as fallback; see lib/dictation.js).
 *
 *   const d = AanyaDictation.create({ bridge: window.aanya, onPartial, onLimit });
 *   const res = await d.start();      // { ok, engine } | { ok:false, reason }
 *   const out = await d.stop();       // { ok, text, source, fellBack, error? }
 */
(function (root) {
  'use strict';

  const SAMPLE_RATE = 16000;
  const FLUSH_SAMPLES = 2400; // send ~150 ms at a time

  function create({ bridge, onPartial = () => {}, onLimit = () => {}, worklet = '../voice/pcm-worklet.js' }) {
    let stream = null;
    let ctx = null;
    let node = null;
    let source = null;
    let pending = [];
    let pendingLen = 0;
    let active = false;
    let offPartial = null;
    let offLimit = null;

    function flush() {
      if (!pendingLen) return;
      const out = new Int16Array(pendingLen);
      let o = 0;
      for (const p of pending) { out.set(p, o); o += p.length; }
      pending = [];
      pendingLen = 0;
      try { bridge.dictationChunk(out.buffer); } catch { /* ignore */ }
    }

    async function releaseMic() {
      try { if (node) { node.port.onmessage = null; node.disconnect(); } } catch { /* ignore */ }
      try { if (source) source.disconnect(); } catch { /* ignore */ }
      try { if (stream) for (const t of stream.getTracks()) t.stop(); } catch { /* ignore */ }
      try { if (ctx) await ctx.close(); } catch { /* ignore */ }
      node = null; source = null; stream = null; ctx = null;
    }

    function unlisten() {
      if (offPartial) { try { offPartial(); } catch { /* ignore */ } offPartial = null; }
      if (offLimit) { try { offLimit(); } catch { /* ignore */ } offLimit = null; }
    }

    async function start() {
      if (active) return { ok: true, engine: 'active' };
      const started = await bridge.dictationStart();
      if (!started || !started.ok) return started || { ok: false, reason: 'failed' };
      try {
        stream = await navigator.mediaDevices.getUserMedia({
          audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
        });
        ctx = new AudioContext({ sampleRate: SAMPLE_RATE });
        if (ctx.state === 'suspended') { try { await ctx.resume(); } catch { /* ignore */ } }
        await ctx.audioWorklet.addModule(worklet);
        source = ctx.createMediaStreamSource(stream);
        node = new AudioWorkletNode(ctx, 'pcm-capture');
        node.port.onmessage = (ev) => {
          const block = new Int16Array(ev.data);
          pending.push(block);
          pendingLen += block.length;
          if (pendingLen >= FLUSH_SAMPLES) flush();
        };
        const mute = ctx.createGain();
        mute.gain.value = 0;
        source.connect(node);
        node.connect(mute);
        mute.connect(ctx.destination);
      } catch (err) {
        await releaseMic();
        try { await bridge.dictationCancel(); } catch { /* ignore */ }
        const name = (err && err.name) || '';
        const reason = name === 'NotAllowedError' || name === 'PermissionDeniedError' ? 'mic_denied'
          : name === 'NotFoundError' || name === 'DevicesNotFoundError' ? 'no_mic' : 'failed';
        return { ok: false, reason };
      }
      offPartial = bridge.onDictationPartial((d) => { if (active) onPartial(String((d && d.text) || '')); });
      offLimit = bridge.onDictationLimit(() => { if (active) onLimit(); });
      active = true;
      return started;
    }

    async function stop() {
      if (!active) return { ok: true, text: '', source: 'none' };
      active = false;
      await releaseMic();
      flush();
      unlisten();
      try {
        return await bridge.dictationStop();
      } catch (err) {
        return { ok: false, text: '', error: String((err && err.message) || err) };
      }
    }

    async function cancel() {
      active = false;
      await releaseMic();
      pending = []; pendingLen = 0;
      unlisten();
      try { await bridge.dictationCancel(); } catch { /* ignore */ }
    }

    return { start, stop, cancel, isActive: () => active };
  }

  /** Text already in the box, then what was said. */
  function joinDictated(base, said) {
    const a = String(base || '').replace(/\s+$/, '');
    const b = String(said || '').trim();
    if (!a) return b;
    if (!b) return a;
    return `${a} ${b}`;
  }

  root.AanyaDictation = { create, joinDictated };
})(typeof window !== 'undefined' ? window : globalThis);
