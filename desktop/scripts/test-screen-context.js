#!/usr/bin/env node
'use strict';

/**
 * Unit tests for desktop/lib/screen-context.js.
 * No screen, no clock of its own — every impure seam is injected.
 * Run: node desktop/scripts/test-screen-context.js
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { EventEmitter } = require('events');
const S = require('../lib/screen-context');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function testGateNone() {
  const g = S.assessRelevance({
    transcript: 'what is 12 times 12',
    pointer: S.analyzePointerPath([
      { x: 10, y: 10, t_ms: 0, display_id: 1 },
      { x: 10, y: 10, t_ms: 500, display_id: 1 },
      { x: 11, y: 10, t_ms: 900, display_id: 1 },
    ]),
  });
  assert.strictEqual(g.screen_related, false);
  assert.strictEqual(g.reason, 'none');
  assert.strictEqual(g.deictic, false);
  assert.strictEqual(g.pointer_moved, false);
  const card = S.buildCard({ gate: g });
  assert.strictEqual(card, S.NO_SCREEN_DATA_CARD);
  assert.strictEqual(card.v, 1);
  assert.strictEqual(card.screen_related, false);
  assert.strictEqual(card.resolution, 'none');
  assert.strictEqual(card.windows.length, 0);
  assert.strictEqual(card.frames.length, 0);
  assert.strictEqual(card.budget.images, 0);
  assert.strictEqual(card.budget.total_b64_chars, 0);
  assert.strictEqual(card.budget.dropped, 0);
  pass('gate: no motion + no deictic → screen_related false, NO_SCREEN_DATA_CARD');
}

function testDeicticWords() {
  for (const word of S.DEICTIC_WORDS) {
    const hit = S.isDeictic(`please ${word} now`);
    assert.strictEqual(hit.deictic, true, word);
    assert.ok(hit.matches.includes(word), `${word} in ${hit.matches}`);
    const upper = S.isDeictic(`  ${word.toUpperCase()}! `);
    assert.strictEqual(upper.deictic, true, `case ${word}`);
    assert.ok(upper.matches.includes(word), `case match ${word}`);
  }
  assert.strictEqual(S.isDeictic('therefore the clicking selection').deictic, false);
  assert.deepStrictEqual(S.isDeictic('').matches, []);
  assert.deepStrictEqual(S.isDeictic(null).matches, []);
  const page = S.isDeictic('look at this page');
  assert.ok(page.matches.includes('this page'));
  assert.ok(page.matches.includes('look'));
  assert.ok(!page.matches.includes('this'), 'phrase consumes the bare word');
  const onScreen = S.isDeictic('what is that on-screen');
  assert.ok(onScreen.matches.includes('on screen'));
  assert.ok(onScreen.matches.includes('that'));
  pass('deictic: every listed word, case, punctuation, phrases, no substring false friends');
}

function testMotionOnly() {
  const pointer = S.analyzePointerPath([
    { x: 0, y: 0, t_ms: 0, display_id: 1 },
    { x: 40, y: 0, t_ms: 30, display_id: 1 },
    { x: 80, y: 0, t_ms: 60, display_id: 1 },
  ]);
  assert.strictEqual(pointer.moved, true);
  assert.strictEqual(pointer.dwells.length, 0);
  const g = S.assessRelevance({ transcript: 'how many files', pointer });
  assert.strictEqual(g.screen_related, true);
  assert.strictEqual(g.reason, 'pointer_motion');
  assert.strictEqual(g.deictic, false);
  assert.strictEqual(g.pointer_dwelled, false);
  pass('gate: pointer motion alone is screen-related, reason pointer_motion');
}

function testDwellWeight() {
  const min = 400;
  const opts = { dwell_radius_px: 24, dwell_min_ms: min, dwell_saturate_mult: 4, move_threshold_pt: 8 };

  const boundary = S.analyzePointerPath([
    { x: 10, y: 10, t_ms: 0, display_id: 1 },
    { x: 10, y: 10, t_ms: min, display_id: 1 },
  ], opts);
  assert.strictEqual(boundary.dwells.length, 1);
  assert.ok(Math.abs(boundary.dwells[0].weight - 0.25) < 1e-9, 'exactly dwell_min → 0.25');

  const saturated = S.analyzePointerPath([
    { x: 10, y: 10, t_ms: 0, display_id: 1 },
    { x: 12, y: 11, t_ms: min * 4, display_id: 1 },
  ], opts);
  assert.strictEqual(saturated.dwells[0].weight, 1, '4× dwell_min saturates at 1');

  const over = S.analyzePointerPath([
    { x: 10, y: 10, t_ms: 0, display_id: 1 },
    { x: 10, y: 10, t_ms: min * 6, display_id: 1 },
  ], opts);
  assert.strictEqual(over.dwells[0].weight, 1, 'above 4× stays 1');

  const passThrough = S.analyzePointerPath([
    { x: 0, y: 0, t_ms: 0, display_id: 1 },
    { x: 100, y: 0, t_ms: 40, display_id: 1 },
    { x: 200, y: 0, t_ms: 80, display_id: 1 },
    { x: 300, y: 0, t_ms: 120, display_id: 1 },
  ], opts);
  assert.strictEqual(passThrough.dwells.length, 0, 'fast pass-through is not a dwell');
  assert.strictEqual(passThrough.moved, true);
  assert.ok(passThrough.path_length > 8);
  assert.ok(passThrough.max_speed_pt_per_s > 1000);

  const still = S.analyzePointerPath([
    { x: 5, y: 5, t_ms: 0, display_id: 1 },
    { x: 5, y: 5, t_ms: 200, display_id: 1 },
    { x: 6, y: 5, t_ms: 800, display_id: 1 },
  ], opts);
  assert.strictEqual(still.moved, false, 'stationary path under the threshold');
  assert.ok(still.path_length <= 8);
  assert.ok(still.dwells.length >= 1, 'a sit-still cluster is still a dwell geometrically');
  const gate = S.assessRelevance({ transcript: 'what time is it', pointer: still });
  assert.strictEqual(gate.screen_related, false);
  assert.strictEqual(gate.pointer_dwelled, false, 'dwell does not open the gate without motion');
  pass('dwell weight: 0.25 at threshold, 1 at 4×, pass-through none, stationary does not open the gate');
}

function testRanking() {
  const now = 10_000;
  const safari = {
    window_id: 1, app: 'Safari', title: 'Start Page', pid: 1,
    bounds: { x: 0, y: 0, w: 800, h: 600 }, layer: 0, display_id: 1,
    focused_at: now, frontmost: true,
  };
  const slack = {
    window_id: 2, app: 'Slack', title: 'general', pid: 2,
    bounds: { x: 900, y: 100, w: 400, h: 400 }, layer: 0, display_id: 1,
    focused_at: now - 5000, frontmost: false,
  };

  const named = S.rankCandidates([safari, slack], {
    transcript: 'what does slack say',
    now,
  });
  assert.strictEqual(named.length, 2);
  assert.strictEqual(named[0].app, 'Slack');
  assert.ok(named[0].why.some((w) => w.startsWith('named:')));
  assert.ok(named[0].score > named[1].score);

  const samples = [
    { x: 950, y: 150, t_ms: 0, display_id: 1 },
    { x: 960, y: 160, t_ms: 100, display_id: 1 },
  ];
  const visited = S.rankCandidates([safari, slack], {
    transcript: 'anything new',
    samples,
    pointer: { dwells: [], moved: true },
    now,
  });
  assert.strictEqual(visited[0].app, 'Slack', 'cursor-visited beats mere frontmost');
  assert.ok(visited[0].pointer_visits >= 1);
  assert.ok(visited[0].why.includes('visited'));
  assert.ok(visited[1].why.includes('frontmost'));

  const both = S.rankCandidates([safari, slack], {
    transcript: 'is it safari or slack',
    now,
  });
  assert.ok(both.length >= 2);
  const apps = both.map((w) => w.app).sort();
  assert.deepStrictEqual(apps, ['Safari', 'Slack']);

  const wide = {
    window_id: 9, app: 'Notes', title: 'a', pid: 3,
    bounds: { x: 0, y: 0, w: 400, h: 400 }, layer: 0, display_id: 1,
    focused_at: null, frontmost: false,
  };
  const narrow = {
    window_id: 4, app: 'Notes', title: 'b', pid: 4,
    bounds: { x: 0, y: 0, w: 50, h: 50 }, layer: 0, display_id: 1,
    focused_at: null, frontmost: false,
  };
  const same = {
    window_id: 8, app: 'Notes', title: 'c', pid: 5,
    bounds: { x: 0, y: 0, w: 50, h: 50 }, layer: 0, display_id: 1,
    focused_at: null, frontmost: false,
  };
  const tied = S.rankCandidates([narrow, wide, same], { transcript: 'hello', now });
  assert.strictEqual(tied[0].window_id, 9, 'larger area wins a score tie');
  assert.strictEqual(tied[1].window_id, 4, 'then smaller window_id');
  assert.strictEqual(tied[2].window_id, 8);
  const again = S.rankCandidates([same, narrow, wide], { transcript: 'hello', now });
  assert.deepStrictEqual(again.map((w) => w.window_id), tied.map((w) => w.window_id));

  // "ios" must not match a window named something that merely contains those letters.
  const cadsynq = {
    window_id: 3, app: 'cadsynq', title: 'editor', pid: 6,
    bounds: { x: 0, y: 0, w: 100, h: 100 }, layer: 0, display_id: 1,
    focused_at: null, frontmost: false,
  };
  const noSub = S.rankCandidates([cadsynq], { transcript: 'open ios settings', now });
  assert.ok(!noSub[0].why.some((w) => w.startsWith('named:')), 'no substring false friend');
  pass('ranking: named > visited > frontmost, both apps kept, stable tie-break');
}

function testCoordinates() {
  const main = { id: '1', bounds: { x: 0, y: 0, w: 1470, h: 956 }, scale: 2 };
  const right = { id: '2', bounds: { x: 1470, y: 0, w: 1920, h: 1080 }, scale: 2 };
  const left = { id: '3', bounds: { x: -1920, y: -40, w: 1920, h: 1080 }, scale: 1 };
  const displays = [main, right, left];

  assert.strictEqual(S.displayForPoint({ x: 1500, y: 10 }, displays).id, '2');
  assert.strictEqual(S.displayForPoint({ x: -100, y: 10 }, displays).id, '3');
  assert.strictEqual(S.displayForPoint({ x: 10, y: 10 }, displays).id, '1');
  assert.strictEqual(S.displayForPoint({ x: 9000, y: 10 }, displays), null);
  // Shared edge belongs to the display on the right (half-open).
  assert.strictEqual(S.displayForPoint({ x: 1470, y: 10 }, displays).id, '2');

  const pt = { x: 1500, y: 40 };
  const local = S.toDisplayLocal(pt, right);
  assert.deepStrictEqual(local, { x: 30, y: 40 });
  assert.deepStrictEqual(S.toGlobal(local, right), pt);

  const neg = { x: -1900, y: 20 };
  const negLocal = S.toDisplayLocal(neg, left);
  assert.deepStrictEqual(negLocal, { x: 20, y: 60 });
  assert.deepStrictEqual(S.toGlobal(negLocal, left), neg);

  const doubled = S.pointsToPixels({ x: 10, y: 20, w: 100, h: 50 }, main);
  assert.deepStrictEqual(
    { x: doubled.x, y: doubled.y, w: doubled.w, h: doubled.h, scale: doubled.scale },
    { x: 20, y: 40, w: 200, h: 100, scale: 2 },
  );
  const oneX = { ...main, scale: 1 };
  const ident = S.pointsToPixels({ x: 10, y: 20, w: 100, h: 50 }, oneX);
  assert.deepStrictEqual(
    { x: ident.x, y: ident.y, w: ident.w, h: ident.h },
    { x: 10, y: 20, w: 100, h: 50 },
  );
  // Secondary origin maps to pixel (0, 0), not global*scale.
  const origin = S.pointsToPixels({ x: 1470, y: 0, w: 10, h: 10 }, right);
  assert.strictEqual(origin.x, 0);
  assert.strictEqual(origin.y, 0);
  assert.strictEqual(origin.w, 20);
  assert.strictEqual(origin.h, 20);
  pass('coordinates: non-zero and negative origins, off-screen null, 2× vs 1× pixels');
}

function testBudget() {
  const windows = [];
  const bytes = {};
  for (let i = 1; i <= 25; i += 1) {
    windows.push({ window_id: i, width_px: 4000, height_px: 3000 });
    bytes[i] = 20_000_000;
  }
  const plan = S.planBudget({
    windows,
    max_b64_chars: S.MAX_B64_CHARS,
    edges: S.CAP_EDGES,
    frame_bytes_by_window: bytes,
  });
  assert.strictEqual(plan.dropped, 0, 'no window is dropped');
  assert.strictEqual(plan.windows.length, 25);
  assert.strictEqual(plan.images, 25);
  assert.strictEqual(plan.fits, false);
  assert.strictEqual(plan.resolution, 'over_budget');
  const edges = plan.degrade_steps.filter((s) => s.edge != null).map((s) => s.edge);
  assert.deepStrictEqual(edges, S.CAP_EDGES.slice());
  assert.ok(plan.total_b64_chars > S.MAX_B64_CHARS);

  const text = S.planBudget({
    windows,
    max_b64_chars: S.MAX_B64_CHARS,
    edges: S.CAP_EDGES,
    frame_bytes_by_window: bytes,
    text_only: true,
  });
  assert.strictEqual(text.resolution, 'text_only');
  assert.strictEqual(text.images, 0);
  assert.strictEqual(text.total_b64_chars, 0);
  assert.strictEqual(text.dropped, 0);
  assert.strictEqual(text.fits, true);

  // A single small frame fits native and does not walk the ladder past the native step.
  const small = S.planBudget({
    windows: [{ window_id: 1, width_px: 800, height_px: 600 }],
    frame_bytes_by_window: { 1: 1000 },
    max_b64_chars: S.MAX_B64_CHARS,
    edges: S.CAP_EDGES,
  });
  assert.strictEqual(small.resolution, 'native');
  assert.strictEqual(small.fits, true);
  assert.strictEqual(small.dropped, 0);
  assert.strictEqual(small.images, 1);
  pass('budget: 25 windows dropped===0, honest fits:false, text_only sends 0 images');
}

function testBuildCardShape() {
  const gate = S.assessRelevance({
    transcript: 'what is this',
    pointer: { moved: false, dwells: [] },
  });
  assert.strictEqual(gate.reason, 'deictic');
  const budget = S.planBudget({ text_only: true, windows: [{ window_id: 1 }] });
  const card = S.buildCard({
    gate,
    windows: [{ window_id: 1, app: 'Preview', pixels_needed: false }],
    displays: [],
    cursor: { x: 1, y: 2, display_id: 1 },
    pointer_path: { moved: false, dwells: [], clicks: 0 },
    capture: { frames: [{ window_id: 1 }], crops: [{ kind: 'crop' }] },
    budget,
    now: 42,
  });
  assert.strictEqual(card.v, 1);
  assert.strictEqual(card.kind, 'screen_context');
  assert.strictEqual(card.resolution, 'text_only');
  assert.strictEqual(card.frames.length, 0, 'text path attaches no frames');
  assert.strictEqual(card.crops.length, 0, 'a crop is not sent without a full frame');
  assert.strictEqual(card.captured_at_ms, 42);

  const tokens = S.estimateVisionTokens(2940, 1912);
  assert.ok(tokens.openai_tokens > 85);
  assert.ok(tokens.width <= 2048 && tokens.height <= 2048);
  assert.strictEqual(tokens.patch_tokens, Math.ceil(tokens.width / 28) * Math.ceil(tokens.height / 28));
  pass('buildCard: v=1, text_only has no frames/crops; vision-token estimate resizes the long edge');
}

function stubPng(w, h) {
  const b = Buffer.alloc(32);
  b[0] = 0x89; b[1] = 0x50; b[2] = 0x4e; b[3] = 0x47;
  b[4] = 0x0d; b[5] = 0x0a; b[6] = 0x1a; b[7] = 0x0a;
  b.writeUInt32BE(w, 16);
  b.writeUInt32BE(h, 20);
  return b;
}

/** Fake child_process.spawn. `handler` decides the exit and may write the output file. */
function fakeSpawn(handler) {
  const calls = [];
  const spawn = (cmd, args) => {
    calls.push({ cmd, args: [...args] });
    const child = new EventEmitter();
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    child.kill = () => {};
    Promise.resolve().then(async () => {
      let r = {};
      try {
        r = (await handler(cmd, [...args])) || {};
      } catch (err) {
        child.emit('error', err);
        return;
      }
      if (r.stdout) child.stdout.emit('data', r.stdout);
      if (r.stderr) child.stderr.emit('data', r.stderr);
      child.emit('close', r.code == null ? 0 : r.code);
    });
    return child;
  };
  spawn.calls = calls;
  return spawn;
}

function testPixelScaleIsNotRetina() {
  // 250 px / 100 pt = 2.5. A hardcoded Retina 2 would map x=25 to 12.5, not 10.
  const scale = S.captureScale(250, 100);
  assert.strictEqual(scale, 2.5);
  const boxes = S.pixelBoxesToGlobal(
    [{ text: 'Slack', x: 25, y: 50, w: 10, h: 5, conf: 0.8 }],
    { x: 100, y: 200, w: 100, h: 50 },
    scale,
  );
  assert.strictEqual(boxes[0].x, 110);
  assert.strictEqual(boxes[0].y, 220);
  assert.strictEqual(boxes[0].w, 4);
  assert.strictEqual(boxes[0].h, 2);
  assert.strictEqual(boxes[0].text, 'Slack');
  assert.strictEqual(S.captureMatchesBounds(160, 80, { w: 80, h: 40 }), true);
  assert.strictEqual(S.captureMatchesBounds(2940, 1682, { w: 209, h: 20 }), false);
  assert.strictEqual(S.captureMatchesBounds(100, 400, { w: 100, h: 40 }), false);
  pass('own-window scale is png_width/bounds.width, not a Retina factor');
}

async function testCollectorDiscardPoint1() {
  let enumerated = 0;
  let ocrCalls = 0;
  let captures = 0;
  const spawn = fakeSpawn(() => { captures += 1; return { code: 1 }; });
  const c = S.createScreenContextCollector({
    now: () => 5000,
    preWakeMs: 3000,
    cursor: async () => ({ x: 3, y: 4, display_id: 1 }),
    listWindows: async () => { enumerated += 1; return []; },
    ocrImage: async () => { ocrCalls += 1; return { boxes: [] }; },
    spawn,
    displays: async () => [],
  });
  c.startPreWake();
  await c.samplePointer();
  c.onWake();
  const { gate, card } = await c.onUtteranceEnd('what is 12 times 12');
  assert.strictEqual(gate.screen_related, false);
  assert.strictEqual(card, S.NO_SCREEN_DATA_CARD);
  assert.strictEqual(enumerated, 0);
  assert.strictEqual(ocrCalls, 0);
  assert.strictEqual(captures, 0);
  assert.ok(c.stats().discards >= 1);
  pass('collector: unrelated utterance never enumerates, OCRs, or captures (discard point 1)');
}

async function testCollectorTextAndPixels() {
  const win = {
    window_id: 7, app: 'Preview', title: 'notes', pid: 4,
    bounds: { x: 100, y: 200, w: 100, h: 50 }, layer: 0, display_id: 1,
    focused_at: 9000, frontmost: true,
  };
  const longText = 'hello from the bottom left of the page, readable without pixels';
  assert.ok(longText.length >= S.TEXT_ENOUGH_CHARS);
  const cropRects = [];
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-sc-test-'));
  const spawn = fakeSpawn((cmd, args) => {
    assert.strictEqual(cmd, 'screencapture');
    const file = args[args.length - 1];
    if (args.includes('-l')) {
      fs.writeFileSync(file, stubPng(250, 125));
      return { code: 0 };
    }
    return { code: 1, stderr: 'region should not run when -l works' };
  });
  const c = S.createScreenContextCollector({
    now: () => 10_000,
    tmpdir: tmp,
    spawn,
    displays: async () => [{ id: 1, name: 'Main', main: true, bounds: { x: 0, y: 0, w: 200, h: 200 }, scale: 2 }],
    cursor: async () => ({ x: 1, y: 1, display_id: 1 }),
    listWindows: async () => [win],
    ocrImage: async (info) => {
      assert.strictEqual(info.source, 'window');
      assert.strictEqual(info.width_px, 250);
      return {
        width_px: 250,
        height_px: 125,
        boxes: [{ text: longText, x: 25, y: 50, w: 10, h: 5, conf: 0.9 }],
      };
    },
    capture: async (rect) => { cropRects.push({ ...rect }); return { buffer: stubPng(320, 240) }; },
    ax: async () => [],
  });
  c.onWake();
  const { card } = await c.onUtteranceEnd('what does this say');
  // ARCHITECTURE (deliberate): a deictic word IS a pointing turn, so even a
  // text-dense window now ships its frame — the text is context, not a
  // substitute for the pixels the user pointed at. What used to be
  // `text_only` here is now `native` + a frame + the trailed-region crop.
  assert.notStrictEqual(card.resolution, 'text_only');
  assert.ok(card.budget.images >= 1);
  assert.ok(card.frames.length >= 1);
  assert.ok(c.stats().bytes_captured > 0);
  assert.strictEqual(card.windows[0].ocr_source, 'window');
  assert.strictEqual(card.windows[0].pixels_needed, true);
  // 250/100 = 2.5, not the display scale of 2. Origin is the window, not the display.
  assert.strictEqual(card.windows[0].ocr[0].x, 110);
  assert.strictEqual(card.windows[0].ocr[0].y, 220);
  assert.ok(card.windows[0].ocr[0].text.includes('bottom left'));
  const own = spawn.calls.filter((c) => c.args.includes('-l'));
  assert.strictEqual(own.length, 1);
  assert.ok(own[0].args.includes('-o'));
  assert.ok(own[0].args.includes('7'));
  assert.strictEqual(spawn.calls.filter((c) => c.args.includes('-R')).length, 0);
  assert.strictEqual(fs.readdirSync(tmp).length, 0, 'capture temp file is unlinked');
  fs.rmSync(tmp, { recursive: true, force: true });

  // Move, then dwell, so a crop is additive — and is never the only frame.
  // The window frame itself comes from -l, not from this crop capture.
  const crops = [];
  let tick = 19_000;
  const cursors = [
    { x: 0, y: 0, display_id: 1 },
    { x: 300, y: 20, display_id: 1 },
    { x: 301, y: 20, display_id: 1 },
  ];
  let n = 0;
  const spawnPx = fakeSpawn((cmd, args) => {
    assert.strictEqual(cmd, 'screencapture');
    fs.writeFileSync(args[args.length - 1], stubPng(250, 125));
    return { code: 0 };
  });
  const c3 = S.createScreenContextCollector({
    now: () => tick,
    spawn: spawnPx,
    displays: async () => [{ id: 1, name: 'Main', main: true, bounds: { x: 0, y: 0, w: 400, h: 300 }, scale: 2 }],
    cursor: async () => cursors[Math.min(n, cursors.length - 1)],
    listWindows: async () => [win],
    ocrImage: async () => ({ width_px: 250, height_px: 125, boxes: [] }),
    ax: async () => [],
    capture: async (rect) => {
      crops.push({ ...rect });
      return { buffer: stubPng(40, 30) };
    },
  });
  c3.startPreWake();
  await c3.samplePointer();
  n = 1;
  tick = 19_200;
  await c3.samplePointer();
  n = 2;
  tick = 19_700;
  await c3.samplePointer();
  tick = 20_000;
  c3.onWake();
  const out = await c3.onUtteranceEnd('what does this say');
  assert.strictEqual(out.gate.screen_related, true);
  assert.notStrictEqual(out.card.resolution, 'text_only');
  assert.strictEqual(out.card.windows[0].ocr_source, 'window');
  assert.ok(out.card.frames.length >= 1);
  assert.ok(out.card.frames.every((f) => f.kind === 'window'));
  assert.strictEqual(out.card.frames[0].pixels_source, 'window');
  assert.ok(!out.card.frames.some((f) => f.kind === 'crop'));
  assert.ok(spawnPx.calls.some((call) => call.args.includes('-l') && call.args.includes('-o')));
  if (out.card.crops.length) {
    assert.ok(out.card.frames.length >= 1, 'crop is never the only image');
    assert.ok(out.card.crops.every((c) => c.additive === true && c.pixels_source === 'composite'));
    assert.ok(crops.length >= 1);
    assert.notDeepStrictEqual(crops[0], win.bounds, 'the crop capture is not a second copy of the window');
  }
  const released = await c3.release();
  assert.strictEqual(released.frames[0].pixels_source, 'window');
  assert.ok(released.frames[0].data, 'release is what produces base64');
  assert.strictEqual(Buffer.from(released.frames[0].data, 'base64').length, released.frames[0].bytes);
  c3.discard();
  c3.discard();
  assert.strictEqual(c3.peek(), null);
  pass('collector: own-window OCR; text-only holds no frame; pixels_source window; release base64; discard idempotent');
}

async function testWindowCaptureFallback() {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-sc-fb-'));
  const windows = [
    {
      window_id: 11, app: 'Safari', title: 'a', pid: 1,
      bounds: { x: 0, y: 0, w: 80, h: 40 }, layer: 0, display_id: 1,
      focused_at: 9_000, frontmost: true,
    },
    {
      window_id: 22, app: 'Slack', title: 'b', pid: 2,
      bounds: { x: 0, y: 0, w: 80, h: 40 }, layer: 0, display_id: 1,
      focused_at: 8_000, frontmost: false,
    },
    {
      window_id: 33, app: 'Notes', title: 'c', pid: 3,
      bounds: { x: 0, y: 0, w: 80, h: 40 }, layer: 0, display_id: 1,
      focused_at: 7_000, frontmost: false,
    },
  ];
  const spawn = fakeSpawn((cmd, args) => {
    const file = args[args.length - 1];
    const id = args[args.indexOf('-l') + 1];
    if (args.includes('-l') && id === '11') {
      fs.writeFileSync(file, stubPng(160, 80));
      return { code: 0 };
    }
    if (args.includes('-l')) {
      fs.writeFileSync(file, Buffer.alloc(0));
      return { code: 0 };
    }
    if (args.includes('-R') && args.some((a) => String(a).startsWith('0,0,80'))) {
      // Slack falls back. Notes' region capture fails too.
      const calls = spawn.calls.filter((c) => c.args.includes('-R'));
      if (calls.length <= 1) {
        fs.writeFileSync(file, stubPng(160, 80));
        return { code: 0 };
      }
      return { code: 1, stderr: 'region capture failed' };
    }
    return { code: 1, stderr: 'unexpected screencapture' };
  });
  const seen = [];
  const c = S.createScreenContextCollector({
    now: () => 10_000,
    tmpdir: tmp,
    spawn,
    displays: async () => [{ id: 1, scale: 2, bounds: { x: 0, y: 0, w: 200, h: 200 } }],
    cursor: async () => ({ x: 1, y: 1, display_id: 1 }),
    listWindows: async () => windows,
    ocrImage: async (info) => {
      seen.push(info.source);
      const text = info.source === 'window'
        ? 'safari own pixels enough text to skip a frame entirely here'
        : 'slack composite pixels enough text to skip a frame entirely here';
      return {
        width_px: 160,
        height_px: 80,
        boxes: [{ text, x: 0, y: 0, w: 40, h: 10, conf: 1 }],
      };
    },
    ax: async () => [],
  });
  c.onWake();
  const { card } = await c.onUtteranceEnd('what does this say');
  assert.strictEqual(card.windows.length, 3, 'one failed window does not drop the card');
  const byApp = Object.fromEntries(card.windows.map((w) => [w.app, w]));
  assert.strictEqual(byApp.Safari.ocr_source, 'window');
  assert.strictEqual(byApp.Slack.ocr_source, 'composite');
  assert.strictEqual(byApp.Notes.ocr_source, null);
  assert.ok(String(byApp.Notes.ocr_error || '').length > 0);
  assert.ok(byApp.Safari.ocr[0].text.includes('safari'));
  assert.ok(byApp.Slack.ocr[0].text.includes('slack'));
  assert.notStrictEqual(byApp.Safari.ocr[0].text, byApp.Slack.ocr[0].text);
  assert.deepStrictEqual(seen, ['window', 'composite']);
  const lFor = (id) => spawn.calls.filter((call) => call.args.includes('-l') && call.args.includes(String(id)));
  assert.strictEqual(lFor(11).length, 1);
  assert.ok(lFor(11)[0].args.includes('-o'));
  assert.strictEqual(lFor(22).length, 1, 'Slack tried -l before -R');
  assert.strictEqual(lFor(33).length, 1, 'Notes tried -l before giving up');
  assert.strictEqual(fs.readdirSync(tmp).length, 0);
  fs.rmSync(tmp, { recursive: true, force: true });
  pass('collector: -l own pixels, empty -l falls back to -R, a double failure degrades that window only');
}

async function testPreWakeTail() {
  let t = 0;
  const c = S.createScreenContextCollector({
    now: () => t,
    preWakeMs: 3000,
    cursor: async () => ({ x: t, y: 1, display_id: 1 }),
    listWindows: async () => { throw new Error('should not enumerate'); },
  });
  c.startPreWake();
  t = 0;
  await c.samplePointer();
  t = 1000;
  await c.samplePointer();
  t = 4000;
  await c.samplePointer();
  t = 5000;
  const wake = c.onWake();
  assert.strictEqual(wake.samples, 1, 'only the sample inside the 3s pre-wake tail is kept');
  const { card } = await c.onUtteranceEnd('capital of france');
  assert.strictEqual(card, S.NO_SCREEN_DATA_CARD);
  pass('pre-wake ring keeps the tail and drops older samples');
}

async function testReleaseFilterAndHeldBound() {
  const windows = [
    {
      window_id: 11, app: 'Safari', title: 'Inbox', pid: 1,
      bounds: { x: 0, y: 0, w: 80, h: 40 }, layer: 0, display_id: 1,
      focused_at: 9_000, frontmost: true,
    },
    {
      window_id: 22, app: 'Notes', title: 'Scratch', pid: 2,
      bounds: { x: 90, y: 0, w: 80, h: 40 }, layer: 0, display_id: 1,
      focused_at: 8_000, frontmost: false,
    },
  ];
  let tick = 10_000;
  const png = stubPng(4000, 2000);
  const spawn = fakeSpawn((cmd, args) => {
    const file = args[args.length - 1];
    if (cmd === 'screencapture') {
      fs.writeFileSync(file, png);
      return { code: 0 };
    }
    if (cmd === 'sips') {
      // Non-zero so the discard proof can tell a live buffer from a zero-fill.
      fs.writeFileSync(file, Buffer.from([1, 2, 3, 4, 5, 6, 7, 8]));
      return { code: 0 };
    }
    return { code: 1, stderr: 'unexpected' };
  });
  const c = S.createScreenContextCollector({
    now: () => tick,
    spawn,
    maxHeldBytes: 20,
    displays: async () => [{ id: 1, scale: 2, bounds: { x: 0, y: 0, w: 400, h: 300 } }],
    cursor: async () => ({ x: 1, y: 1, display_id: 1 }),
    listWindows: async () => windows,
    ocrImage: async () => ({ width_px: 4000, height_px: 2000, boxes: [] }),
    ax: async () => [],
  });
  c.startPreWake();
  tick = 10_000;
  await c.samplePointer();
  tick = 12_000;
  await c.samplePointer();
  c.onWake();
  const out = await c.onUtteranceEnd('what does this say');
  assert.strictEqual(out.card.windows.length, 2, 'downscale must not drop a window');
  assert.ok(out.card.windows.every((w) => w.window_id === 11 || w.window_id === 22));
  assert.ok(spawn.calls.some((call) => call.cmd === 'sips'), 'over-cap frames are downscaled');
  assert.ok(c.stats().bytes_held <= 20, `held ${c.stats().bytes_held}`);
  assert.strictEqual(c.stats().buffers_held, 2);

  const all = await c.release();
  assert.strictEqual(all.frames.length, 2);
  assert.ok(all.frames.every((f) => f.data));
  const one = await c.release([22]);
  assert.strictEqual(one.frames.length, 1);
  assert.strictEqual(one.frames[0].window_id, 22);
  assert.ok(one.frames[0].data);
  assert.strictEqual(one.windows.length, 2, 'filter does not remove windows from the card');
  const none = await c.release([]);
  assert.strictEqual(none.frames.length, 0);

  const refs = c.heldBuffers();
  assert.ok(refs.length >= 1);
  assert.ok(refs[0].some((b) => b !== 0), 'buffer is live before discard');
  c.discard();
  assert.ok(refs.every((buf) => buf.every((b) => b === 0)), 'discard zero-fills');
  assert.strictEqual(c.stats().buffers_held, 0);
  assert.strictEqual(c.stats().bytes_held, 0);
  assert.strictEqual(c.peek(), null);
  pass('release(windowIds) filters frames; RAM pressure downscales and never drops a window; discard zero-fills');
}

async function testHeldTtlOnSamplerTick() {
  let tick = 0;
  const png = stubPng(40, 20);
  const spawn = fakeSpawn((cmd, args) => {
    if (cmd === 'screencapture') {
      fs.writeFileSync(args[args.length - 1], png);
      return { code: 0 };
    }
    return { code: 0 };
  });
  const c = S.createScreenContextCollector({
    now: () => tick,
    spawn,
    heldTtlMs: 120_000,
    displays: async () => [{ id: 1, scale: 1, bounds: { x: 0, y: 0, w: 200, h: 200 } }],
    cursor: async () => ({ x: 4, y: 4, display_id: 1 }),
    listWindows: async () => [{
      window_id: 5, app: 'Safari', title: 'x', pid: 1,
      bounds: { x: 0, y: 0, w: 40, h: 20 }, layer: 0, display_id: 1,
      focused_at: 0, frontmost: true,
    }],
    ocrImage: async () => ({ width_px: 40, height_px: 20, boxes: [] }),
    ax: async () => [],
  });
  c.startPreWake();
  c.onWake();
  tick = 1_000;
  await c.samplePointer();
  assert.strictEqual(c.stats().buffers_held, 0, 'wake with no command holds nothing');
  tick = 1_000 + S.HELD_TTL_MS + 1;
  await c.samplePointer();
  assert.strictEqual(c.stats().bytes_held, 0);

  tick = 5_000;
  c.startPreWake();
  await c.samplePointer();
  c.onWake();
  await c.onUtteranceEnd('look at this');
  const ref = c.heldBuffers()[0];
  assert.ok(ref && ref.length > 0);
  tick = 5_000 + S.HELD_TTL_MS + 5;
  await c.samplePointer();
  assert.ok(ref.every((b) => b === 0), 'TTL tick zero-fills a buffer nobody discarded');
  assert.strictEqual(c.stats().buffers_held, 0);
  assert.strictEqual(c.peek(), null);
  pass('sampler tick frees held frames after the TTL, including wake-then-no-command');
}

function testTaskNeedsPixels() {
  assert.strictEqual(S.taskNeedsPixels('what colour is this'), true);
  assert.strictEqual(S.taskNeedsPixels('describe the chart'), true);
  assert.strictEqual(S.taskNeedsPixels('is that row highlighted'), true);
  assert.strictEqual(S.taskNeedsPixels('what does this say'), false);
  assert.strictEqual(S.taskNeedsPixels('sum the hours'), false);
  assert.strictEqual(S.taskNeedsPixels('what is the total'), false);
  pass('taskNeedsPixels: visual questions true, text and totals false');
}

function testCoveragePointerRegion() {
  const bounds = { x: 0, y: 0, w: 1000, h: 1000 };
  const row = 'Sep 15 TASKBOARD onboarding 6h 05m';
  const dense = [];
  for (let i = 0; i < 8; i += 1) {
    dense.push({
      text: row, x: 40, y: 40 + i * 30, w: 400, h: 16, cx: 240, cy: 48 + i * 30,
    });
  }
  const plain = S.coverageFor(dense, [], bounds);
  assert.strictEqual(plain.pixels_needed, false);
  assert.ok(plain.ocr_chars >= S.TEXT_ENOUGH_CHARS);
  assert.strictEqual(plain.ax_labeled, 0);
  assert.strictEqual(plain.local_ocr_chars, 0);
  assert.strictEqual(plain.local_area_ratio, 0);
  assert.strictEqual(plain.task_pixels, false);

  const chart = S.coverageFor(dense, [], bounds, {
    pointerPoints: [{ x: 860, y: 860 }, { x: 940, y: 940 }],
    taskPixels: false,
  });
  assert.strictEqual(chart.pixels_needed, true);
  assert.ok(chart.local_area_ratio >= 0.02 && chart.local_area_ratio <= 0.60);
  assert.ok(chart.local_ocr_chars < S.TEXT_ENOUGH_LOCAL);

  const overText = S.coverageFor(dense, [], bounds, {
    pointerPoints: [{ x: 200, y: 50 }, { x: 280, y: 120 }],
    taskPixels: false,
  });
  assert.strictEqual(overText.pixels_needed, false);
  assert.ok(overText.local_ocr_chars >= S.TEXT_ENOUGH_LOCAL);
  pass('coverageFor: no opts unchanged; textless pointer region needs pixels; pointer over text does not');
}

// Regression for the Excalidraw-canvas case: a browser window with
// text-dense chrome (enough OCR chars AND enough labelled AX nodes to look
// "readable" as a whole) but a canvas-rendered label under the pointer that
// neither OCR nor AX ever sees. The user hovers (does not click) — that is
// exactly ONE dwell point, not a drag or a multi-sample motion — and the
// pointer region is a tiny sliver of the window, nowhere near the old 0.02
// area-ratio floor. Both of those must still trigger pixels.
function testCoverageCanvasPointer() {
  const bounds = { x: 0, y: 0, w: 1000, h: 1000 };
  const row = 'Sep 15 TASKBOARD onboarding 6h 05m';
  const dense = [];
  for (let i = 0; i < 8; i += 1) {
    dense.push({
      text: row, x: 40, y: 40 + i * 30, w: 400, h: 16, cx: 240, cy: 48 + i * 30,
    });
  }
  const totalChars = dense.reduce((n, b) => n + b.text.trim().length, 0);
  assert.ok(totalChars >= S.TEXT_ENOUGH_CHARS, 'fixture must look text-dense window-wide');

  const chromeAx = [];
  for (let i = 0; i < 3; i += 1) {
    chromeAx.push({
      title: `Toolbar button ${i}`,
      bounds: { x: 10 + i * 20, y: 5, w: 15, h: 15 },
    });
  }
  assert.ok(chromeAx.length >= S.TEXT_ENOUGH_AX, 'fixture must have enough labelled AX chrome');

  // Exactly one dwell point (a stationary hover), landing on blank canvas —
  // no OCR box, no AX node anywhere near it. Region area ratio is ~0.0064,
  // well under the old 0.02 floor.
  const hover = S.coverageFor(dense, chromeAx, bounds, {
    pointerPoints: [{ x: 900, y: 800 }],
  });
  assert.strictEqual(hover.local_ocr_chars, 0);
  assert.ok(hover.local_area_ratio > 0 && hover.local_area_ratio < 0.02,
    'the region is deliberately far below the old floor');
  assert.strictEqual(hover.pixels_needed, true,
    'a single stationary dwell over a textless canvas region must still request pixels');

  // Negative control, same fixture: the identical single-point shape, but
  // the dwell lands on real text this time. Must stay false — the fix must
  // not turn every hover into a pixels request.
  const overText = S.coverageFor(dense, chromeAx, bounds, {
    pointerPoints: [{ x: 240, y: 48 }],
  });
  assert.ok(overText.local_ocr_chars >= S.TEXT_ENOUGH_LOCAL);
  assert.strictEqual(overText.pixels_needed, false,
    'a single dwell over readable text must not request pixels');

  pass('coverageFor: canvas case — one stationary dwell below the old area floor still needs pixels; the same shape over real text does not');
}

function testTrailGeometryAndCropRect() {
  const open = [];
  for (let i = 0; i < 12; i += 1) {
    open.push({ x: 100 + i * 20, y: 200, t_ms: i * 50, display_id: 1, click: false });
  }
  const analyzed = S.analyzePointerPath(open);
  assert.strictEqual(analyzed.enclosure, null);
  assert.deepStrictEqual(analyzed.trail_bbox, { x: 100, y: 200, w: 220, h: 0 });
  const fromTrail = S.cropRectForPointer({
    trail_bbox: analyzed.trail_bbox,
    dwells: [{ x: 1, y: 1 }],
  });
  // Centre of the box (210, 200), padded, height raised to the 120 minimum.
  assert.strictEqual(fromTrail.w, 268);
  assert.strictEqual(fromTrail.h, 120);
  assert.ok(Math.abs(fromTrail.x + fromTrail.w / 2 - 210) < 0.01);
  assert.ok(Math.abs(fromTrail.y + fromTrail.h / 2 - 200) < 0.01);
  const dwellOnly = S.cropRectForPointer({ dwells: [{ x: 50, y: 60 }] });
  assert.deepStrictEqual(dwellOnly, { x: -30, y: 0, w: 160, h: 120 });

  const loop = [
    { x: 0, y: 0, t_ms: 0 }, { x: 80, y: 0, t_ms: 20 }, { x: 160, y: 0, t_ms: 40 },
    { x: 240, y: 0, t_ms: 60 }, { x: 240, y: 80, t_ms: 80 }, { x: 240, y: 160, t_ms: 100 },
    { x: 240, y: 240, t_ms: 120 }, { x: 160, y: 240, t_ms: 140 }, { x: 80, y: 240, t_ms: 160 },
    { x: 0, y: 240, t_ms: 180 }, { x: 0, y: 160, t_ms: 200 }, { x: 0, y: 80, t_ms: 220 },
    { x: 3, y: 3, t_ms: 240 },
  ];
  const closed = S.analyzePointerPath(loop);
  assert.ok(closed.enclosure && closed.enclosure.length >= 4);
  pass('trail bbox drives the crop; an open path has no enclosure; a loop does');
}

async function testTrailOnTheCardAndNoProbe() {
  const bare = S.createScreenContextCollector({
    now: () => 1000,
    displays: async () => [],
    cursor: async () => null,
    listWindows: async () => [],
  });
  bare.trailBegin();
  bare.trailWake();
  bare.trailEnd();
  pass('no probe: trail begin/wake/end do not throw');

  const win = {
    window_id: 7, app: 'Safari', title: 'loop', pid: 4,
    bounds: { x: 0, y: 0, w: 400, h: 400 }, layer: 0, display_id: 1,
    focused_at: 9000, frontmost: true,
  };
  const pts = [
    { x: 40, y: 40 }, { x: 200, y: 40 }, { x: 360, y: 40 },
    { x: 360, y: 200 }, { x: 360, y: 360 }, { x: 200, y: 360 },
    { x: 40, y: 360 }, { x: 40, y: 200 }, { x: 42, y: 42 },
  ];
  let i = 0;
  let t = 0;
  const crops = [];
  const burns = [];
  const probe = async (req) => {
    if (req.op === 'burn') {
      burns.push(req);
      return { unchanged: true };
    }
    return {};
  };
  const spawn = fakeSpawn((cmd, args) => {
    fs.writeFileSync(args[args.length - 1], stubPng(80, 80));
    return { code: 0 };
  });
  const c = S.createScreenContextCollector({
    now: () => t,
    probe,
    spawn,
    displays: async () => [{ id: 1, name: 'Main', main: true, bounds: { x: 0, y: 0, w: 800, h: 600 }, scale: 2 }],
    cursor: async () => ({
      x: pts[Math.min(i, pts.length - 1)].x,
      y: pts[Math.min(i, pts.length - 1)].y,
      display_id: 1,
      click: i === pts.length - 1,
    }),
    listWindows: async () => [win],
    ocrImage: async () => ({ width_px: 80, height_px: 80, boxes: [] }),
    ax: async () => [],
    capture: async (rect) => {
      crops.push({ ...rect });
      return { buffer: stubPng(40, 30) };
    },
  });
  c.startPreWake();
  t = -1;
  c.onWake();
  for (; i < pts.length; i += 1) {
    t = i * 80;
    await c.samplePointer();
  }
  t = pts.length * 80;
  const out = await c.onUtteranceEnd('what is this');
  assert.ok(out.card && out.card.pointer);
  assert.ok(out.card.pointer.trail_bbox);
  assert.ok(out.card.pointer.enclosure && out.card.pointer.enclosure.length >= 4);
  assert.strictEqual(out.card.v, 1);
  assert.ok(crops.length >= 1);
  const expected = S.cropRectForPointer(out.card.pointer);
  assert.deepStrictEqual(crops[0], expected);
  assert.ok(burns.length >= 1);
  assert.ok(burns[0].samples && burns[0].samples.length >= 4);
  c.trailEnd();
  pass('card carries enclosure and trail_bbox; the crop rect is that bbox');
}

function testPointingTurnAlwaysAttachesTheFrame() {
  // The window is text-dense (long OCR line, three labelled AX nodes) AND the
  // pointer rests on a labelled AX node. Both of those used to be reasons to
  // send no pixels at all. On a pointing turn neither may suppress the frame.
  const longText = 'hello from the bottom left of the page, readable without pixels at all';
  const ocr = [{ text: longText, x: 20, y: 20, w: 100, h: 12, conf: 0.9 }];
  const ax = [
    { role: 'AXImage', description: 'a photo of something', bounds: { x: 295, y: 295, w: 10, h: 10 } },
    { role: 'AXButton', title: 'Reload', bounds: { x: 20, y: 20, w: 10, h: 10 } },
    { role: 'AXStaticText', title: 'header', bounds: { x: 40, y: 20, w: 10, h: 10 } },
  ];
  const bounds = { x: 0, y: 0, w: 1000, h: 800 };
  const onNode = [{ x: 300, y: 300 }];

  const before = S.coverageFor(ocr, ax, bounds, { pointerPoints: onNode });
  assert.ok(before.local_ax_labeled >= 1, 'the pointer really is on a labelled AX node');
  // ...and with the collector's `pointed` flag it is pixels regardless.
  const pointed = S.coverageFor(ocr, ax, bounds, { pointerPoints: onNode, pointed: true });
  assert.strictEqual(pointed.pixels_needed, true);
  assert.strictEqual(pointed.pointed, true);
  // A non-pointing turn on the same window still resolves from text alone.
  assert.strictEqual(S.coverageFor(ocr, ax, bounds, {}).pixels_needed, false);
  pass('a labelled AX node at the pointer no longer suppresses pixels; text-only stays text-only');
}

function testLargePointerBboxDoesNotSuppressPixels() {
  const ocr = [{ text: 'a fairly long line of readable window text here', x: 0, y: 0, w: 400, h: 20, cx: 200, cy: 10 }];
  const ax = [
    { role: 'AXStaticText', title: 'a', bounds: { x: 0, y: 0, w: 10, h: 10 } },
    { role: 'AXStaticText', title: 'b', bounds: { x: 20, y: 0, w: 10, h: 10 } },
    { role: 'AXStaticText', title: 'c', bounds: { x: 40, y: 0, w: 10, h: 10 } },
  ];
  const bounds = { x: 0, y: 0, w: 1000, h: 800 };
  // A sweep across most of the window: its bbox is over 60% of the window.
  const swept = [{ x: 80, y: 60 }, { x: 920, y: 740 }, { x: 920, y: 60 }, { x: 80, y: 740 }];
  const cov = S.coverageFor(ocr, ax, bounds, { pointerPoints: swept });
  assert.ok(cov.local_area_ratio > 0.6, 'the swept bbox really is over 60% of the window');
  assert.strictEqual(cov.pixels_needed, true, 'a wide sweep must not disable pixels');
  pass('a pointer bbox larger than 60% of the window no longer suppresses pixels');
}

async function testAnnotationStartsAtWakeAndIsFreshPerTurn() {
  let t = 1000;
  let n = 0;
  const pts = [
    { x: 10, y: 10, display_id: 1 }, { x: 50, y: 60, display_id: 1 },
    { x: 200, y: 220, display_id: 1 }, { x: 260, y: 280, display_id: 1 },
  ];
  const c = S.createScreenContextCollector({
    now: () => t,
    cursor: async () => { const p = pts[Math.min(n, pts.length - 1)]; n += 1; t += 100; return p; },
  });
  c.startPreWake();
  await c.samplePointer(); await c.samplePointer();
  c.onWake();
  let rel = c.snipInputs('what is this').samples;
  assert.strictEqual(rel.length, 1, 'only the last pre-wake position survives, as a fallback');
  assert.strictEqual(rel[0].t_ms, 0, 'and it is re-timed to the wake');
  assert.ok(rel.every((s) => s.t_ms >= 0), 'nothing before the wake is annotated');
  await c.samplePointer(); await c.samplePointer();
  rel = c.snipInputs('what is this').samples;
  assert.strictEqual(rel.length, 3);
  assert.ok(rel.every((s) => s.t_ms >= 0));
  c.startPreWake();
  assert.strictEqual(c.snipInputs('x').samples.length, 0, 'a new turn starts with no trail');
  console.log('PASS  annotation starts at the wake; each turn starts fresh');
}

async function testCollectorPointingTurnCarriesFrameAndCrop() {
  const longText = 'hello from the bottom left of the page, readable without pixels at all';
  const win = {
    window_id: 7, app: 'Safari', title: 'page', pid: 4,
    bounds: { x: 100, y: 200, w: 400, h: 300 }, layer: 0, display_id: 1,
    focused_at: 9000, frontmost: true,
  };
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-sc-point-'));
  let t = 1000;
  const pts = [
    { x: 0, y: 0, display_id: 1 },
    { x: 300, y: 300, display_id: 1 },
    { x: 300, y: 300, display_id: 1 },
    { x: 300, y: 300, display_id: 1 },
    { x: 300, y: 300, display_id: 1 },
  ];
  let n = 0;
  const spawn = fakeSpawn((cmd, args) => {
    fs.writeFileSync(args[args.length - 1], stubPng(800, 600));
    return { code: 0 };
  });
  const cropRects = [];
  const c = S.createScreenContextCollector({
    now: () => t,
    tmpdir: tmp,
    spawn,
    displays: async () => [{ id: 1, name: 'Main', main: true, bounds: { x: 0, y: 0, w: 1000, h: 800 }, scale: 2 }],
    cursor: async () => { const p = pts[Math.min(n, pts.length - 1)]; n += 1; t += 150; return p; },
    listWindows: async () => [win],
    ocrImage: async () => ({
      width_px: 800, height_px: 600,
      boxes: [{ text: longText, x: 20, y: 20, w: 100, h: 12, conf: 0.9 }],
    }),
    ax: async () => [
      { role: 'AXImage', description: 'a photo of something', bounds: { x: 295, y: 295, w: 10, h: 10 } },
      { role: 'AXButton', title: 'Reload', bounds: { x: 20, y: 20, w: 10, h: 10 } },
      { role: 'AXStaticText', title: 'header', bounds: { x: 40, y: 20, w: 10, h: 10 } },
    ],
    capture: async (rect) => { cropRects.push({ ...rect }); return { buffer: stubPng(320, 240) }; },
  });
  c.startPreWake();
  c.onWake();
  // The trail is the pointing done while speaking; pre-wake path is dropped.
  for (let i = 0; i < pts.length; i += 1) await c.samplePointer();
  const { gate, card } = await c.onUtteranceEnd('what is this');
  assert.strictEqual(gate.screen_related, true);
  assert.strictEqual(card.windows[0].pixels_needed, true, 'the pointed-at window must need pixels');
  assert.notStrictEqual(card.resolution, 'text_only');
  assert.ok(card.frames.length >= 1, 'the pointed-at window frame is attached');
  assert.ok(card.crops.length >= 1, 'a close-up of the trailed region rides along');
  assert.ok(cropRects.length >= 1);
  const held = await c.release();
  assert.ok((held.frames || []).length >= 1);
  assert.ok((held.crops || []).length >= 1);
  c.discard();
  fs.rmSync(tmp, { recursive: true, force: true });
  pass('collector: a pointing turn attaches the frame and the native crop');
}

(async () => {
  testGateNone();
  testTaskNeedsPixels();
  testCoveragePointerRegion();
  testCoverageCanvasPointer();
  testDeicticWords();
  testMotionOnly();
  testDwellWeight();
  testRanking();
  testCoordinates();
  testBudget();
  testBuildCardShape();
  testPixelScaleIsNotRetina();
  await testCollectorDiscardPoint1();
  await testCollectorTextAndPixels();
  await testWindowCaptureFallback();
  await testPreWakeTail();
  await testReleaseFilterAndHeldBound();
  await testHeldTtlOnSamplerTick();
  testPointingTurnAlwaysAttachesTheFrame();
  testLargePointerBboxDoesNotSuppressPixels();
  await testAnnotationStartsAtWakeAndIsFreshPerTurn();
  await testCollectorPointingTurnCarriesFrameAndCrop();
  testTrailGeometryAndCropRect();
  await testTrailOnTheCardAndNoProbe();
  console.log(`\n${passed} passed`);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
