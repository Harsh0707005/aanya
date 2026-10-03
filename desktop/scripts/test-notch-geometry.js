#!/usr/bin/env node
'use strict';

/**
 * Unit tests for desktop/lib/notch-geometry.js.
 * Run: node desktop/scripts/test-notch-geometry.js
 */

const assert = require('assert');
const G = require('../lib/notch-geometry');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function testConstants() {
  assert.strictEqual(G.NOTCH_X0, 646);
  assert.strictEqual(G.NOTCH_W, 179);
  assert.strictEqual(G.NOTCH_WIDE_W, 321);
  assert.strictEqual(G.BAND_H, 32);
  assert.strictEqual(G.SCREEN_H, 956);
  assert.strictEqual(G.NOTCH_X1, 825);
  assert.strictEqual(G.NOTCH_CENTER_X, 735.5);
  assert.strictEqual(G.CONTENT_H_COMPACT, 14);
  assert.strictEqual(G.CONTENT_H_EXPANDED, 62);
  assert.strictEqual(G.H_COLLAPSED, 32);
  assert.strictEqual(G.H_COMPACT, 46);
  assert.strictEqual(G.H_EXPANDED, 94);
  assert.strictEqual(G.BOTTOM_RADIUS, 14);
  assert.deepStrictEqual(G.heights(), { collapsed: 32, compact: 46, expanded: 94 });
  pass('constants + heights()');
}

function testWindowBounds() {
  for (const h of [32, 46, 94]) {
    const b = G.windowBounds(null, h);
    assert.strictEqual(b.y, 0, `y always 0 for h=${h}`);
    assert.strictEqual(b.x, 646);
    assert.strictEqual(b.width, 179);
    assert.strictEqual(b.height, h);
    // Centre of the band.
    assert.strictEqual(b.x + b.width / 2, 735.5);
  }
  const wide = G.windowBounds(null, 94, 321);
  assert.strictEqual(wide.x, 575);
  assert.strictEqual(wide.y, 0);
  assert.strictEqual(wide.width, 321);
  assert.strictEqual(wide.height, 94);
  assert.strictEqual(wide.x + wide.width / 2, 735.5);
  pass('windowBounds: y=0, x=646, w=179 for 32/46/94; wide 321 centres at x=575');
}

function testRmsToLevel() {
  assert.strictEqual(G.rmsToLevel(0), 0);
  assert.strictEqual(G.rmsToLevel(-5), 0);
  const tiny = G.rmsToLevel(1);
  assert.ok(tiny >= 0 && tiny < 0.05, `tiny rms ~0, got ${tiny}`);
  // Full scale 32768 → 0 dBFS → well above -12 → clamped to 1.
  assert.strictEqual(G.rmsToLevel(32768), 1);
  assert.strictEqual(G.rmsToLevel(65536), 1, 'above full scale clamps to 1');
  // Monotonic across a rising series.
  let prev = -1;
  for (const v of [1, 10, 100, 1000, 5000, 10000, 20000, 32768]) {
    const n = G.rmsToLevel(v);
    assert.ok(n >= prev, `monotonic at ${v}: ${n} >= ${prev}`);
    prev = n;
  }
  // Exact floor/ceil points: -60 dBFS → 0, -12 dBFS → 1.
  const floorRms = 32768 * Math.pow(10, -60 / 20);
  const ceilRms = 32768 * Math.pow(10, -12 / 20);
  assert.ok(Math.abs(G.rmsToLevel(floorRms)) < 1e-9, 'floor ≈ 0');
  assert.ok(Math.abs(G.rmsToLevel(ceilRms) - 1) < 1e-9, 'ceil ≈ 1');
  pass('rmsToLevel: 0/tiny/full-scale/monotonic/clamped');
}

function testNotchRect() {
  const m2 = {
    bounds: { x: 0, y: 0, width: 1470, height: 956 },
    workArea: { x: 0, y: 32, width: 1470, height: 924 },
    internal: true,
  };
  const r = G.notchRect(m2);
  assert.strictEqual(r.notched, true);
  assert.strictEqual(r.x, 646);
  assert.strictEqual(r.width, 179);
  assert.strictEqual(r.bandH, 32);

  // Width within ±1 of 1470 still counts.
  const near = G.notchRect({
    bounds: { width: 1471, height: 955 },
    workArea: { y: 0 },
    internal: false,
  });
  assert.strictEqual(near.notched, true);

  const external = G.notchRect({
    bounds: { x: 0, y: 0, width: 2560, height: 1440 },
    workArea: { x: 0, y: 0, width: 2560, height: 1440 },
    internal: false,
  });
  assert.strictEqual(external.notched, false);
  assert.ok(external.reason);

  // Internal with a real menu-bar inset falls back to proportional geometry.
  const other = G.notchRect({
    bounds: { x: 0, y: 0, width: 1512, height: 982 },
    workArea: { x: 0, y: 38, width: 1512, height: 944 },
    internal: true,
  });
  assert.strictEqual(other.notched, true);
  assert.strictEqual(other.bandH, 38);
  assert.strictEqual(other.width, Math.round(1512 * (179 / 1470)));
  assert.strictEqual(other.x, Math.round((1512 - other.width) / 2));

  assert.strictEqual(G.notchRect(null).notched, false);
  assert.strictEqual(G.notchRect(undefined).notched, false);
  pass('notchRect: 1470x956 notched, 2560x1440 rejected, null-safe');
}

testConstants();
testWindowBounds();
testRmsToLevel();
testNotchRect();
console.log(`\n${passed} passed`);
