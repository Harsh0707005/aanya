#!/usr/bin/env node
'use strict';

/**
 * Unit tests for desktop/lib/screen-turn.js.
 * Every impure seam is injected — no screen, no real clock, no probe.
 * Run: node desktop/scripts/test-screen-turn.js
 */

const assert = require('assert');
const { createScreenTurn, buildAskBody } = require('../lib/screen-turn');
const S = require('../lib/screen-context');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

const BASELINE_BODY = '{"text":"what is two plus two","voice":true,"conversation_id":"conv-baseline"}';

function testBodyByteIdenticalWithoutCard() {
  const body = buildAskBody('what is two plus two', { conversationId: 'conv-baseline' });
  assert.strictEqual(JSON.stringify(body), BASELINE_BODY);
  assert.strictEqual(Object.prototype.hasOwnProperty.call(body, 'screen_context'), false);
  const bare = buildAskBody('what is two plus two', {});
  assert.strictEqual(JSON.stringify(bare), '{"text":"what is two plus two","voice":true}');
  const negative = buildAskBody('hi', { conversationId: 'c', card: S.NO_SCREEN_DATA_CARD });
  assert.strictEqual(Object.prototype.hasOwnProperty.call(negative, 'screen_context'), false);
  const positive = { v: 1, kind: 'screen_context', screen_related: true, windows: [] };
  const withCard = buildAskBody('what does this say', { conversationId: 'c', card: positive });
  assert.strictEqual(withCard.screen_context, positive);
  assert.strictEqual(withCard.voice, true);
  assert.strictEqual(withCard.text, 'what does this say');
  pass('bodyFor matches the pre-change voice body and omits screen_context unless the card is positive');
}

function testArmSamplesAndUnrefs() {
  let ticks = 0;
  let unrefd = false;
  let cleared = null;
  const handle = { unref() { unrefd = true; } };
  let cb = null;
  const collector = {
    startPreWake() { ticks += 1; },
    samplePointer() { return Promise.resolve({ x: 1 }); },
    onWake() { return { t0: 1 }; },
    discard() {},
  };
  const turn = createScreenTurn({
    collector,
    sampleMs: 100,
    setInterval(fn) { cb = fn; return handle; },
    clearInterval(t) { cleared = t; },
  });
  turn.arm();
  turn.arm();
  assert.strictEqual(ticks, 2, 're-arm resets pre-wake without a second timer');
  assert.strictEqual(unrefd, true);
  assert.strictEqual(typeof cb, 'function');
  cb();
  turn.onWake();
  turn.stop();
  assert.strictEqual(cleared, handle);
  pass('arm samples on an unrefd interval and stop clears it');
}

async function testNegativeGateDoesNotCapture() {
  let listed = 0;
  let captured = 0;
  const collector = S.createScreenContextCollector({
    now: () => 1_000,
    cursor: async () => ({ x: 3, y: 3, display_id: 1 }),
    listWindows: async () => { listed += 1; return []; },
    displays: async () => { listed += 1; return []; },
    capture: async () => { captured += 1; return null; },
    ax: async () => [],
  });
  const turn = createScreenTurn({
    collector,
    setInterval: () => ({ unref() {} }),
    clearInterval() {},
  });
  const before = collector.stats();
  const card = await turn.onUtteranceEnd('what is two plus two');
  assert.strictEqual(card, null);
  assert.strictEqual(listed, 0);
  assert.strictEqual(captured, 0);
  assert.strictEqual(collector.stats().windows_seen, before.windows_seen);
  assert.strictEqual(collector.stats().ocr_passes, before.ocr_passes);
  const body = turn.bodyFor('what is two plus two', {
    conversationId: 'conv-baseline',
    card,
  });
  assert.strictEqual(JSON.stringify(body), BASELINE_BODY);
  pass('negative gate returns null, never enumerates, and the ask body has no screen_context key');
}

async function testPositivePeekHasNoBytes() {
  const card = {
    v: 1, kind: 'screen_context', screen_related: true,
    windows: [{ window_id: 9, app: 'Notes', title: 'Hi' }],
    frames: [{ window_id: 9, bytes: 12, kind: 'window' }],
  };
  let released = null;
  const stub = {
    startPreWake() {},
    samplePointer() { return Promise.resolve(null); },
    onWake() { return {}; },
    async onUtteranceEnd() { return { card }; },
    peek() { return card; },
    async release(ids) { released = ids; return { ...card, frames: [{ window_id: ids[0], data: 'qq==' }] }; },
    discard() {},
  };
  const turn = createScreenTurn({
    collector: stub,
    setInterval: () => ({ unref() {} }),
    clearInterval() {},
  });
  const peeked = await turn.onUtteranceEnd('what does this say');
  assert.strictEqual(peeked, card);
  assert.strictEqual(peeked.frames[0].data, undefined);
  const encoded = await turn.releaseFor([9]);
  assert.deepStrictEqual(released, [9]);
  assert.strictEqual(encoded.frames[0].data, 'qq==');
  const body = turn.bodyFor('what does this say', { card: encoded });
  assert.strictEqual(body.screen_context.frames[0].data, 'qq==');
  pass('utterance end returns the metadata card; releaseFor encodes only the requested windows');
}

async function testThrowsStayInside() {
  const errors = [];
  const turn = createScreenTurn({
    collector: {
      startPreWake() { throw new Error('secret transcript'); },
      samplePointer() { return Promise.reject(new Error('card text')); },
      onWake() { throw new Error('on screen'); },
      async onUtteranceEnd() { throw new Error('what does this say'); },
      peek() { throw new Error('no'); },
      async release() { throw new Error('bytes'); },
      discard() { throw new Error('discard'); },
    },
    setInterval() { throw new Error('timer'); },
    clearInterval() { throw new Error('clear'); },
    onError(code) { errors.push(code); },
  });
  turn.arm();
  assert.strictEqual(turn.onWake(), null);
  assert.strictEqual(await turn.onUtteranceEnd('what does this say'), null);
  assert.strictEqual(await turn.releaseFor([1]), null);
  turn.discard();
  turn.stop();
  assert.ok(errors.every((c) => c === 'screen-turn'));
  assert.ok(!errors.join(' ').includes('what does this say'));
  pass('a throwing collector cannot escape, and the log carries no transcript');
}

function testStopAndDisarmReapTheProbe() {
  let closed = 0;
  let discarded = 0;
  const collector = {
    startPreWake() {},
    samplePointer() { return Promise.resolve(null); },
    onWake() { return {}; },
    discard() { discarded += 1; },
    closeProbe() { closed += 1; },
  };
  const turn = createScreenTurn({
    collector,
    setInterval: () => ({ unref() {} }),
    clearInterval() {},
  });
  turn.stop();
  assert.ok(discarded >= 1);
  assert.ok(closed >= 1);
  const before = closed;
  turn.disarm();
  assert.ok(closed > before);
  pass('stop and disarm reap the probe child');
}

function testTrailLifecycleOrder() {
  const order = [];
  const collector = {
    startPreWake() { order.push('pre'); },
    trailBegin() { order.push('begin'); },
    samplePointer() { return Promise.resolve(null); },
    onWake() { order.push('wake-collector'); return { t0: 5 }; },
    trailWake() { order.push('wake'); },
    async onUtteranceEnd() { order.push('utterance'); return { card: null }; },
    trailEnd() { order.push('end'); },
    peek() { return null; },
    discard() { order.push('discard'); },
    closeProbe() {},
  };
  const turn = createScreenTurn({
    collector,
    setInterval: () => { order.push('timer'); return { unref() {} }; },
    clearInterval() {},
  });
  turn.arm();
  assert.deepStrictEqual(order, ['pre', 'begin', 'timer']);
  assert.deepStrictEqual(turn.onWake(), { t0: 5 });
  assert.deepStrictEqual(order.slice(3), ['wake-collector', 'wake']);
  return turn.onUtteranceEnd('hi').then(() => {
    const u = order.indexOf('utterance');
    const e = order.indexOf('end');
    assert.ok(u >= 0 && e > u);
    pass('arm begins the trail, wake marks it, utterance end tears it down after the card');
  });
}

async function testTrailThrowsAreSwallowed() {
  let timers = 0;
  const turn = createScreenTurn({
    collector: {
      startPreWake() {},
      trailBegin() { throw new Error('begin boom'); },
      samplePointer() { return Promise.resolve(null); },
      onWake() { return { ok: 1 }; },
      trailWake() { throw new Error('wake boom'); },
      async onUtteranceEnd() { return { card: null }; },
      trailEnd() { throw new Error('end boom'); },
      discard() {},
      peek() { return null; },
      closeProbe() {},
    },
    setInterval: () => { timers += 1; return { unref() {} }; },
    clearInterval() {},
    onError() {},
  });
  turn.arm();
  assert.strictEqual(timers, 1);
  assert.deepStrictEqual(turn.onWake(), { ok: 1 });
  assert.strictEqual(await turn.onUtteranceEnd('x'), null);
  turn.discard();
  turn.stop();
  pass('a throwing trail hook is swallowed and does not skip the sample timer or the wake result');
}

(async () => {
  testBodyByteIdenticalWithoutCard();
  testArmSamplesAndUnrefs();
  await testNegativeGateDoesNotCapture();
  await testPositivePeekHasNoBytes();
  await testThrowsStayInside();
  testStopAndDisarmReapTheProbe();
  await testTrailLifecycleOrder();
  await testTrailThrowsAreSwallowed();
  console.log(`\n${passed} passed`);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
