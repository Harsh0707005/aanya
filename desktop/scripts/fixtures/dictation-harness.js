// Drives renderer/dictation.js exactly as the composer does, then reports.
(async () => {
  const partials = [];
  const t0 = performance.now();
  const d = window.AanyaDictation.create({
    bridge: window.aanya,
    worklet: '../../voice/pcm-worklet.js',
    onPartial: (text) => partials.push([Math.round(performance.now() - t0), text]),
  });
  const cfg = await window.aanya.apiRequest({ harness: 'config' });
  const started = await d.start();
  if (!started.ok) { await window.aanya.apiRequest({ harness: 'result', started }); return; }
  await new Promise((r) => setTimeout(r, cfg.listenMs));
  const s0 = performance.now();
  const result = await d.stop();
  await window.aanya.apiRequest({
    harness: 'result', started, result, stopMs: Math.round(performance.now() - s0),
    partialCount: partials.length,
    firstPartialMs: partials.length ? partials[0][0] : null,
    samplePartials: partials.filter((_, i) => i % Math.max(1, Math.ceil(partials.length / 5)) === 0).map((p) => [p[0], p[1].slice(-50)]),
  });
})();
