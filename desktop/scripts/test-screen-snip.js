#!/usr/bin/env node
'use strict';

/**
 * Unit tests for desktop/lib/screen-snip.js and its screen-turn wiring.
 * Every impure seam is injected: no screen, no probe process.
 * Run: node desktop/scripts/test-screen-snip.js
 */

const assert = require('assert');
const {
  SNIP_DEFAULTS, resolveSettings, snipEnabled, createScreenSnip,
} = require('../lib/screen-snip');
const { createScreenTurn, buildAskBody } = require('../lib/screen-turn');

let passed = 0;
function pass(label) { console.log(`PASS  ${label}`); passed += 1; }

const SAMPLES = [
  { x: 100, y: 120, t_ms: -400, display_id: 1 },
  { x: 140, y: 130, t_ms: 200, display_id: 1 },
];
const POINTER = { trail_bbox: { x: 90, y: 110, w: 60, h: 30 } };

function fakeProbe({ cropped = false, error = null, calls = [] } = {}) {
  return async (req) => {
    calls.push(req);
    const snip = error
      ? { error }
      : {
        image_b64: 'QUJD', mime: 'image/jpeg', cropped, crop_b64: cropped ? 'REVG' : undefined,
        display: { id: 1, bounds: { x: 0, y: 0, w: 1470, h: 956 }, scale: 2 },
        ms: { capture: 90, annotate: 20, encode: 40 },
      };
    return { results: [{ armed: false }, { app: 'Safari', pid: 9 }, snip] };
  };
}

const positive = () => ({ gate: { screen_related: true }, pointer: POINTER, samples: SAMPLES });
const negative = () => ({ gate: { screen_related: false }, pointer: {}, samples: [] });

function testSettings() {
  assert.deepStrictEqual(resolveSettings({}), {
    screenMode: 'snip', mode: SNIP_DEFAULTS.mode, annotation: SNIP_DEFAULTS.annotation,
    longEdge: 1568, format: 'jpeg', quality: 85, cropPadPt: 120,
  });
  const s = resolveSettings({
    AANYA_SCREEN_MODE: 'card', AANYA_SNIP_MODE: 'full+crop', AANYA_SNIP_ANNOTATION: 'trail+box',
    AANYA_SNIP_LONG_EDGE: '99999', AANYA_SNIP_FORMAT: 'PNG', AANYA_SNIP_QUALITY: 'x',
  });
  assert.strictEqual(s.screenMode, 'card');
  assert.strictEqual(s.mode, 'full+crop');
  assert.strictEqual(s.annotation, 'trail+box');
  assert.strictEqual(s.longEdge, 4096, 'clamped');
  assert.strictEqual(s.format, 'png');
  assert.strictEqual(s.quality, SNIP_DEFAULTS.quality, 'garbage falls back');
  assert.strictEqual(snipEnabled({ AANYA_SCREEN_MODE: 'card' }), false);
  assert.strictEqual(resolveSettings({ AANYA_SNIP_MODE: 'bogus' }).mode, SNIP_DEFAULTS.mode);
  pass('settings: defaults, env overrides, clamping, garbage falls back');
}

async function testBodyPerStyle() {
  for (const annotation of ['trail', 'box', 'trail+box']) {
    for (const mode of ['crop', 'full', 'full+crop']) {
      const calls = [];
      const sn = createScreenSnip({
        probe: fakeProbe({ cropped: mode !== 'full', calls }),
        inputs: positive,
        env: { AANYA_SNIP_MODE: mode, AANYA_SNIP_ANNOTATION: annotation },
      });
      const body = await sn.build('what is this');
      assert.strictEqual(body.v, 1);
      assert.strictEqual(body.kind, 'screen_snip');
      assert.strictEqual(body.mode, mode);
      assert.strictEqual(body.annotation, annotation);
      assert.strictEqual(body.app, 'Safari');
      assert.strictEqual(body.pointer.x, 140);
      assert.deepStrictEqual(body.pointer.trail_bbox, POINTER.trail_bbox);
      assert.strictEqual(Boolean(body.crop_b64), mode === 'full+crop');
      const ops = calls[0].ops.map((o) => o.op);
      assert.deepStrictEqual(ops, ['trail_end', 'frontmost', 'snip'], 'one batch, overlay down first');
      assert.strictEqual(calls[0].ops[2].annotation, annotation);
      assert.ok(!ops.includes('windows') && !ops.includes('ocr') && !ops.includes('ax'));
    }
  }
  pass('body carries mode/annotation/app/pointer; one batch with no windows/OCR/AX ops');
}

async function testCropFallbackReportsFull() {
  const sn = createScreenSnip({
    probe: fakeProbe({ cropped: false }), inputs: positive, env: { AANYA_SNIP_MODE: 'crop' },
  });
  const body = await sn.build('what is this');
  assert.strictEqual(body.mode, 'full', 'a crop that fell back must be described as the whole screen');
  pass('a crop that could not be made is reported as full');
}

async function testFailuresAndGate() {
  const calls = [];
  const gated = createScreenSnip({ probe: fakeProbe({ calls }), inputs: negative, env: {} });
  assert.strictEqual(await gated.build('what is two plus two'), null);
  assert.strictEqual(calls.length, 0, 'not about the screen: nothing is captured');

  const bad = createScreenSnip({ probe: fakeProbe({ error: 'no permission' }), inputs: positive, env: {} });
  assert.strictEqual(await bad.build('what is this'), null);

  const throwing = createScreenSnip({ probe: async () => { throw new Error('boom'); }, inputs: positive, env: {} });
  assert.strictEqual(await throwing.build('what is this'), null);

  const short = createScreenSnip({ probe: async () => ({ results: [] }), inputs: positive, env: {} });
  assert.strictEqual(await short.build('what is this'), null);

  const off = createScreenSnip({ probe: fakeProbe({ calls }), inputs: positive, env: { AANYA_SCREEN_MODE: 'card' } });
  assert.strictEqual(await off.build('what is this'), null);
  assert.strictEqual(calls.length, 0, 'card mode: snip never runs');
  pass('gate negative / probe error / throw / short batch / card mode all return null without capturing');
}

async function testDiscardZeroFills() {
  const sn = createScreenSnip({ probe: fakeProbe(), inputs: positive, env: {} });
  const body = await sn.build('what is this');
  assert.ok(body.image_b64);
  sn.discard();
  assert.strictEqual(body.image_b64, null, 'image reference dropped');
  assert.strictEqual(sn.held, null);
  pass('discard drops the held image');
}

function testBodyNeverBoth() {
  const snip = { v: 1, kind: 'screen_snip', image_b64: 'QUJD' };
  const card = { v: 1, kind: 'screen_context', screen_related: true, windows: [] };
  const both = buildAskBody('what is this', { conversationId: 'c', card, snip });
  assert.strictEqual(both.screen_snip, snip);
  assert.strictEqual(Object.prototype.hasOwnProperty.call(both, 'screen_context'), false);
  const none = buildAskBody('hi', { conversationId: 'c' });
  assert.strictEqual(JSON.stringify(none), '{"text":"hi","voice":true,"conversation_id":"c"}');
  pass('ask body: snip instead of card, never both; no snip leaves the historical body');
}

async function testScreenTurnWiring() {
  const trail = { n: 0 };
  const probeCalls = [];
  const turn = createScreenTurn({
    collector: {
      startPreWake() {}, samplePointer() { return Promise.resolve(null); }, onWake() {},
      trailEnd() { trail.n += 1; }, snipInputs: positive,
      async onUtteranceEnd() { throw new Error('card path must not run'); },
      peek() { return null; }, discard() {},
    },
    snipProbe: fakeProbe({ calls: probeCalls }),
    probe: null,
    env: {},
    setInterval: () => ({ unref() {} }), clearInterval() {},
  });
  const body = await turn.onUtteranceEndSnip('what is this');
  assert.strictEqual(body.kind, 'screen_snip');
  assert.ok(trail.n >= 1, 'overlay is ended');
  turn.discard();

  const off = createScreenTurn({
    collector: { startPreWake() {}, samplePointer() { return Promise.resolve(null); }, onWake() {},
      trailEnd() {}, snipInputs: positive, peek() { return null; }, discard() {} },
    snipProbe: fakeProbe(), probe: null, env: { AANYA_SCREEN_MODE: 'card' },
    setInterval: () => ({ unref() {} }), clearInterval() {},
  });
  assert.strictEqual(await off.onUtteranceEndSnip('what is this'), null);
  assert.strictEqual(off.snipEnabled(), false);

  const legacy = createScreenTurn({
    collector: { startPreWake() {}, samplePointer() { return Promise.resolve(null); }, onWake() {},
      trailEnd() {}, peek() { return null; }, discard() {} },
    probe: null, env: {}, setInterval: () => ({ unref() {} }), clearInterval() {},
  });
  assert.strictEqual(await legacy.onUtteranceEndSnip('what is this'), null, 'collector without snipInputs: null');
  pass('screen-turn: snip built via one probe batch, card path untouched, card mode and legacy collectors return null');
}

(async () => {
  try {
    testSettings();
    await testBodyPerStyle();
    await testCropFallbackReportsFull();
    await testFailuresAndGate();
    await testDiscardZeroFills();
    testBodyNeverBoth();
    await testScreenTurnWiring();
    console.log(`\n${passed} passed`);
  } catch (err) {
    console.error('FAIL', err && err.stack ? err.stack : err);
    process.exit(1);
  }
})();
