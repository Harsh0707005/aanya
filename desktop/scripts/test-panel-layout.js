#!/usr/bin/env node
'use strict';

/**
 * Unit tests for desktop/lib/panel-layout.js (the sidebar min/max/clamp math)
 * and the settings.js pieces the widths depend on. Plain node + assert.
 *
 * Run: node desktop/scripts/test-panel-layout.js
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');

const PL = require('../lib/panel-layout');
const settings = require('../lib/settings');

let passed = 0;
function pass(label) {
  console.log(`PASS  ${label}`);
  passed += 1;
}

function testTable() {
  assert.deepStrictEqual({ ...PL.SIDEBAR }, { min: 220, def: 268, max: 420 });
  assert.deepStrictEqual({ ...PL.ACTIVITY }, { min: 280, def: 330, max: 640 });
  assert.strictEqual(PL.CHAT_MIN, 420);
  // The defaults ARE the widths the stylesheet already used (#sidebar 268, #activity 330).
  const css = fs.readFileSync(path.join(__dirname, '..', 'renderer', 'styles.css'), 'utf8');
  assert.ok(/#sidebar\s*\{\s*width:\s*var\(--sidebar-w,\s*268px\)/.test(css), 'css fallback for #sidebar is 268px');
  assert.ok(/#activity\s*\{\s*width:\s*var\(--activity-w,\s*330px\)/.test(css), 'css fallback for #activity is 330px');
  assert.strictEqual(settings.DEFAULTS.sidebarWidth, PL.SIDEBAR.def, 'settings default = layout default');
  assert.strictEqual(settings.DEFAULTS.activityWidth, PL.ACTIVITY.def);
  pass('table: min/def/max, and defaults match the stylesheet + settings');
}

function testSanitize() {
  assert.strictEqual(PL.sanitizeWidth('sidebar', 300), 300);
  assert.strictEqual(PL.sanitizeWidth('sidebar', 10), 220, 'below min -> min');
  assert.strictEqual(PL.sanitizeWidth('sidebar', 9999), 420, 'above max -> max');
  assert.strictEqual(PL.sanitizeWidth('activity', 300.6), 301, 'rounded to whole px');
  for (const bad of [undefined, null, 'abc', NaN, Infinity, {}]) {
    assert.strictEqual(PL.sanitizeWidth('sidebar', bad), 268, `bad value ${String(bad)} -> default`);
    assert.strictEqual(PL.sanitizeWidth('activity', bad), 330);
  }
  assert.strictEqual(PL.sanitizeWidth('activity', '450'), 450, 'numeric string');
  assert.throws(() => PL.sanitizeWidth('nope', 1), /unknown side/);
  pass('sanitizeWidth: clamps to [min,max], rounds, bad input -> default');
}

function testResolveRoomy() {
  const r = PL.resolveLayout({ windowWidth: 1600, sidebarOpen: true, activityOpen: true, sidebarWidth: 300, activityWidth: 400 });
  assert.deepStrictEqual(r, { sidebar: 300, activity: 400, chat: 900, limited: false });
  const c = PL.resolveLayout({ windowWidth: 1600, sidebarOpen: false, activityOpen: false, sidebarWidth: 300, activityWidth: 400 });
  assert.deepStrictEqual(c, { sidebar: 0, activity: 0, chat: 1600, limited: false }, 'collapsed sidebars take 0');
  pass('resolveLayout: roomy window keeps preferences; collapsed = 0');
}

function testResolveKeepsChatUsable() {
  // 1000px window, both open at 400 + 500 => 100px chat: must shrink to leave 420.
  const r = PL.resolveLayout({ windowWidth: 1000, sidebarOpen: true, activityOpen: true, sidebarWidth: 400, activityWidth: 500 });
  assert.strictEqual(r.chat, 420, 'chat is held at CHAT_MIN');
  assert.strictEqual(r.sidebar + r.activity + r.chat, 1000, 'widths always sum to the window');
  assert.ok(r.sidebar >= PL.SIDEBAR.min && r.activity >= PL.ACTIVITY.min);
  assert.strictEqual(r.limited, false);
  // Only one sidebar open: it gives up exactly what it must.
  const one = PL.resolveLayout({ windowWidth: 800, sidebarOpen: false, activityOpen: true, sidebarWidth: 268, activityWidth: 640 });
  assert.strictEqual(one.activity, 380, '800 - 420');
  assert.strictEqual(one.chat, 420);
  pass('resolveLayout: chat column held at 420 by shrinking the open sidebars');
}

function testResolveMinimumsWin() {
  // 720 is the real BrowserWindow minWidth: 220 + 280 + 420 = 920 doesn't fit.
  const r = PL.resolveLayout({ windowWidth: 720, sidebarOpen: true, activityOpen: true, sidebarWidth: 268, activityWidth: 330 });
  assert.strictEqual(r.sidebar, PL.SIDEBAR.min);
  assert.strictEqual(r.activity, PL.ACTIVITY.min);
  assert.strictEqual(r.chat, 720 - 220 - 280);
  assert.strictEqual(r.limited, true, 'reports that the chat had to go below its minimum');
  // Never negative / never NaN even for a degenerate window.
  const z = PL.resolveLayout({ windowWidth: 0, sidebarOpen: true, activityOpen: true, sidebarWidth: 268, activityWidth: 330 });
  assert.ok(Number.isFinite(z.sidebar) && Number.isFinite(z.activity) && Number.isFinite(z.chat));
  pass('resolveLayout: sidebar minimums win over CHAT_MIN in a tiny window, flagged as limited');
}

function testResolveProportional() {
  const r = PL.resolveLayout({ windowWidth: 1100, sidebarOpen: true, activityOpen: true, sidebarWidth: 420, activityWidth: 640 });
  assert.strictEqual(r.chat, 420);
  // Both had slack, so both gave something up (neither was flattened alone).
  assert.ok(r.sidebar < 420 && r.activity < 640, JSON.stringify(r));
  pass('resolveLayout: excess is shared between the two open sidebars');
}

function testPreferenceNotOverwritten() {
  // Pure function: shrinking then growing the window restores the preference.
  const base = { sidebarOpen: true, activityOpen: true, sidebarWidth: 380, activityWidth: 500 };
  const small = PL.resolveLayout({ ...base, windowWidth: 1000 });
  const big = PL.resolveLayout({ ...base, windowWidth: 1800 });
  assert.ok(small.sidebar < 380 || small.activity < 500);
  assert.strictEqual(big.sidebar, 380);
  assert.strictEqual(big.activity, 500);
  pass('resolveLayout: preference survives a shrink -> grow round trip');
}

function testMaxWidthFor() {
  assert.strictEqual(PL.maxWidthFor('sidebar', { windowWidth: 1600, otherOpen: false, otherWidth: 0 }), 420, 'own max');
  assert.strictEqual(PL.maxWidthFor('sidebar', { windowWidth: 1000, otherOpen: true, otherWidth: 400 }), 220, 'room = 1000-420-400 = 180 < min -> min');
  assert.strictEqual(PL.maxWidthFor('activity', { windowWidth: 1200, otherOpen: true, otherWidth: 300 }), 480, '1200-420-300');
  assert.strictEqual(PL.maxWidthFor('activity', { windowWidth: 1200, otherOpen: false, otherWidth: 300 }), 640, 'a collapsed neighbour takes no room');
  assert.strictEqual(PL.maxWidthFor('sidebar', { windowWidth: 300, otherOpen: false, otherWidth: 0 }), 220, 'never below min');
  pass('maxWidthFor: own max vs window room, neighbour respected, never below min');
}

function testDrag() {
  const ctx = { windowWidth: 1600, otherOpen: false, otherWidth: 0 };
  // sidebar handle: dragging right grows it
  assert.strictEqual(PL.widthFromDrag('sidebar', 268, 300, 340, ctx), 308);
  assert.strictEqual(PL.widthFromDrag('sidebar', 268, 300, 100, ctx), 220, 'dragged far left -> min');
  assert.strictEqual(PL.widthFromDrag('sidebar', 268, 300, 1500, ctx), 420, 'dragged far right -> max');
  // activity handle sits on its LEFT edge: dragging left grows it
  assert.strictEqual(PL.widthFromDrag('activity', 330, 1000, 940, ctx), 390);
  assert.strictEqual(PL.widthFromDrag('activity', 330, 1000, 1100, ctx), 280);
  assert.strictEqual(PL.widthFromDrag('activity', 330, 1000, 0, ctx), 640);
  // drag is bounded by what leaves the chat 420px
  const tight = { windowWidth: 1000, otherOpen: true, otherWidth: 330 };
  assert.strictEqual(PL.widthFromDrag('sidebar', 268, 300, 900, tight), 250, '1000-420-330');
  pass('widthFromDrag: direction per side, min/max, and chat-column bound');
}

function testKeys() {
  const ctx = { windowWidth: 1600, otherOpen: false, otherWidth: 0 };
  assert.strictEqual(PL.widthFromKey('sidebar', 268, 'ArrowRight', false, ctx), 284);
  assert.strictEqual(PL.widthFromKey('sidebar', 268, 'ArrowLeft', false, ctx), 252);
  assert.strictEqual(PL.widthFromKey('sidebar', 268, 'ArrowRight', true, ctx), 316, 'shift = larger step');
  // activity: the separator moving LEFT grows the panel
  assert.strictEqual(PL.widthFromKey('activity', 330, 'ArrowLeft', false, ctx), 346);
  assert.strictEqual(PL.widthFromKey('activity', 330, 'ArrowRight', false, ctx), 314);
  assert.strictEqual(PL.widthFromKey('sidebar', 222, 'ArrowLeft', true, ctx), 220, 'clamped at min');
  assert.strictEqual(PL.widthFromKey('sidebar', 268, 'Home', false, ctx), 220);
  assert.strictEqual(PL.widthFromKey('sidebar', 268, 'End', false, ctx), 420);
  for (const k of ['ArrowUp', 'Enter', 'a', 'Tab']) {
    assert.strictEqual(PL.widthFromKey('sidebar', 268, k, false, ctx), null, `${k} is not handled`);
  }
  pass('widthFromKey: arrows move the separator, shift = big step, Home/End, others ignored');
}

function testSettingsMigration() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-settings-'));
  try {
    // A profile written before layoutVersion: sidebarWidth 260 was a dead default.
    fs.writeFileSync(settings.settingsPath(dir), JSON.stringify({ theme: 'dark', sidebarWidth: 260 }));
    let s = settings.load(dir);
    assert.strictEqual(s.sidebarWidth, 268, 'legacy dead 260 is dropped, not treated as a user choice');
    assert.strictEqual(s.activityWidth, 330);
    assert.strictEqual(s.theme, 'dark', 'other fields survive');
    assert.strictEqual(s.layoutVersion, 1);
    // After a save the version is stamped, so a real choice of 260 is kept.
    s.sidebarWidth = 260;
    settings.save(dir, s);
    s = settings.load(dir);
    assert.strictEqual(s.sidebarWidth, 260, 'a width chosen after the migration is preserved');
    // Missing / corrupt file -> defaults.
    fs.writeFileSync(settings.settingsPath(dir), '{not json');
    assert.strictEqual(settings.load(dir).sidebarWidth, 268);
    pass('settings.load: legacy 260 discarded once; later choices (even 260) persist; corrupt file -> defaults');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

function testMainWhitelist() {
  const src = fs.readFileSync(path.join(__dirname, '..', 'main.js'), 'utf8');
  const m = src.match(/const allowed = \[([\s\S]*?)\];/);
  assert.ok(m, 'settings:set whitelist not found');
  assert.ok(m[1].includes("'sidebarWidth'") && m[1].includes("'activityWidth'"), 'both widths are accepted');
  assert.ok(/panelLayout\.sanitizeWidth\('sidebar'/.test(src) && /panelLayout\.sanitizeWidth\('activity'/.test(src), 'main validates with the pure module');
  pass('main.js settings:set accepts both widths and validates them via panel-layout');
}

try {
  testTable();
  testSanitize();
  testResolveRoomy();
  testResolveKeepsChatUsable();
  testResolveMinimumsWin();
  testResolveProportional();
  testPreferenceNotOverwritten();
  testMaxWidthFor();
  testDrag();
  testKeys();
  testSettingsMigration();
  testMainWhitelist();
  console.log(`\n${passed} passed`);
  process.exit(0);
} catch (err) {
  console.error('FAIL', err && err.stack ? err.stack : err);
  process.exit(1);
}
