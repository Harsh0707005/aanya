'use strict';

/**
 * Voice-only glue between the device screen collector and the voice engine.
 *
 * One collector, one ask-body builder. A throw in here must never escape
 * into the voice loop, and nothing content-bearing (transcript, card text,
 * image bytes) is logged.
 *
 * The ambiguous follow-up arm is intentionally not built. The engine frees
 * frames on every path, including a clarifying answer, so there is no
 * buffered card left to reuse. A follow-up that needed the screen takes a
 * fresh wake and a fresh capture.
 */

const {
  createScreenContextCollector,
  createProbeClient,
} = require('./screen-context');

const { createScreenSnip, snipEnabled } = require('./screen-snip');

const DEFAULT_SAMPLE_MS = 100;

/**
 * The only ask-body builder. No card → the historical voice body, key for
 * key. `screen_context` is added only for a positive card, and is omitted
 * (not null) otherwise.
 */
function buildAskBody(text, extra) {
  const opts = extra || {};
  const body = { text, voice: true };
  if (opts.conversationId) body.conversation_id = opts.conversationId;
  const snip = opts.snip;
  if (snip && typeof snip === 'object' && snip.kind === 'screen_snip') {
    // Snip INSTEAD of a card, never both.
    body.screen_snip = snip;
    return body;
  }
  const card = opts.card;
  if (card && typeof card === 'object' && card.screen_related === true) {
    body.screen_context = card;
  }
  return body;
}

function createScreenTurn(opts = {}) {
  const probeClient = opts.probe !== undefined ? opts.probe : createProbeClient({ env: opts.env });
  const collector = opts.collector || createScreenContextCollector({
    probe: probeClient,
    env: opts.env,
    now: opts.now,
    spawn: opts.spawn,
  });
  const snipper = createScreenSnip({
    probe: opts.snipProbe || probeClient,
    env: opts.env || process.env,
    now: opts.now,
    inputs: (t) => collector.snipInputs(t),
  });
  const sampleMs = opts.sampleMs != null ? opts.sampleMs : DEFAULT_SAMPLE_MS;
  const setIntervalFn = opts.setInterval || setInterval;
  const clearIntervalFn = opts.clearInterval || clearInterval;

  let timer = null;
  let sampling = false;

  function note() {
    // Static marker only. Never the transcript, the card, or a frame.
    try {
      if (typeof opts.onError === 'function') opts.onError('screen-turn');
    } catch { /* ignore */ }
  }

  function callTrail(name) {
    const fn = collector[name];
    if (typeof fn !== 'function') return;
    try {
      fn.call(collector);
    } catch {
      note();
    }
  }

  function arm() {
    try {
      collector.startPreWake();
      // A throwing trailBegin must not skip the sample timer.
      callTrail('trailBegin');
      if (timer) return;
      timer = setIntervalFn(() => {
        if (sampling) return;
        sampling = true;
        Promise.resolve()
          .then(() => collector.samplePointer())
          .catch(() => {})
          .then(() => { sampling = false; });
      }, sampleMs);
      if (timer && typeof timer.unref === 'function') timer.unref();
    } catch {
      note();
    }
  }

  function onWake() {
    let result = null;
    try {
      result = collector.onWake();
    } catch {
      note();
      return null;
    }
    // A throwing trailWake must not discard a wake that already succeeded.
    callTrail('trailWake');
    return result;
  }

  async function onUtteranceEnd(transcript) {
    try {
      const out = await collector.onUtteranceEnd(transcript);
      const card = out && out.card;
      if (!card || card.screen_related !== true) return null;
      const peeked = collector.peek();
      if (!peeked || peeked.screen_related !== true) return null;
      return peeked;
    } catch {
      note();
      return null;
    } finally {
      // After the utterance's burn, so the overlay is still up while frames
      // are captured, then gone.
      callTrail('trailEnd');
    }
  }

  /**
   * Snip fast path. Returns the `screen_snip` body, or null when snip mode is
   * off, the utterance is not about the screen, or anything fails (the caller
   * then falls back to the card path, then to no screen at all).
   */
  async function onUtteranceEndSnip(transcript) {
    try {
      if (!snipEnabled(opts.env || process.env)) return null;
      if (typeof collector.snipInputs !== 'function') return null;
      return await snipper.build(transcript);
    } catch {
      note();
      return null;
    } finally {
      callTrail('trailEnd');
    }
  }

  function bodyFor(text, extra) {
    return buildAskBody(text, extra);
  }

  async function releaseFor(windowIds) {
    try {
      const ids = Array.isArray(windowIds) ? windowIds : [];
      return await collector.release(ids);
    } catch {
      note();
      return null;
    }
  }

  function reapProbe() {
    // Explicit teardown. discard() also closes the probe; calling both is
    // safe (close is idempotent) and covers a collector that splits them.
    try {
      if (typeof collector.closeProbe === 'function') collector.closeProbe();
    } catch {
      note();
    }
  }

  function discard() {
    try { snipper.discard(); } catch { /* ignore */ }
    callTrail('trailEnd');
    try {
      collector.discard();
    } catch {
      note();
    }
    reapProbe();
  }

  function stop() {
    if (timer) {
      try { clearIntervalFn(timer); } catch { /* ignore */ }
      timer = null;
    }
    sampling = false;
    discard();
    reapProbe();
  }

  function disarm() {
    stop();
    reapProbe();
  }

  return {
    arm,
    onWake,
    onUtteranceEnd,
    onUtteranceEndSnip,
    snipEnabled: () => snipEnabled(opts.env || process.env),
    bodyFor,
    releaseFor,
    discard,
    disarm,
    stop,
    get collector() { return collector; },
  };
}

module.exports = {
  DEFAULT_SAMPLE_MS,
  buildAskBody,
  createScreenTurn,
};
