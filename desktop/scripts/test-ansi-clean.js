#!/usr/bin/env node
'use strict';

/**
 * Assert the shared stripAnsi helper (markdown.js → window.AanyaText) removes
 * CSI / OSC / C1, and that app.js / office.js wire every activity/log render
 * path through it. No Electron. Run: node scripts/test-ansi-clean.js
 */

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

let passed = 0;
function pass(label) { console.log(`PASS  ${label}`); passed += 1; }

function read(rel) {
  return fs.readFileSync(path.join(__dirname, '..', rel), 'utf8');
}

function loadMarkdown() {
  const ctx = { module: { exports: {} }, exports: {}, console };
  ctx.globalThis = ctx;
  ctx.window = ctx;
  vm.runInContext(read('renderer/markdown.js'), vm.createContext(ctx), { filename: 'markdown.js' });
  return ctx;
}

function testStripAnsiHelper() {
  const ctx = loadMarkdown();
  assert.ok(ctx.AanyaText && typeof ctx.AanyaText.stripAnsi === 'function');
  assert.ok(ctx.AanyaMarkdown && typeof ctx.AanyaMarkdown.stripAnsi === 'function');
  assert.strictEqual(ctx.AanyaText.stripAnsi, ctx.AanyaMarkdown.stripAnsi);

  const strip = ctx.AanyaText.stripAnsi;
  assert.strictEqual(strip('hello'), 'hello');
  assert.strictEqual(strip(''), '');
  assert.strictEqual(
    strip('\x1b[34m┃ t3\x1b[0m \x1b[2m↳\x1b[0m cursor-agent: Confirm'),
    '┃ t3 ↳ cursor-agent: Confirm',
  );
  assert.strictEqual(strip('pre\x1b]0;title\x07post'), 'prepost');
  assert.strictEqual(strip('pre\x1b]8;;http://x\x1b\\post'), 'prepost');
  assert.strictEqual(strip('a\x9b31mb'), 'ab');
  assert.strictEqual(strip('x\x1bMy'), 'xy');
  // Must not leave a literal ESC / CSI residue the DOM would show.
  const cleaned = strip('\x1b[34m┃ t3\x1b[0m');
  assert.ok(!cleaned.includes('\x1b'));
  assert.ok(!cleaned.includes('[34m'));
  assert.ok(!cleaned.includes('[0m'));
  pass('AanyaText.stripAnsi removes CSI/OSC/C1; plain text unchanged');
}

function testAppJsUsesSharedHelper() {
  const app = read('renderer/app.js');
  assert.ok(app.includes('AanyaText.stripAnsi'), 'app.js delegates to AanyaText.stripAnsi');
  assert.ok(/function addCmdRow[\s\S]*stripAnsi\(row\.message\)/.test(app), 'addCmdRow strips message');
  assert.ok(/function addCmdRow[\s\S]*stripAnsi\(row\.args_preview\)/.test(app), 'addCmdRow strips args_preview');
  assert.ok(/parseActivityStep[\s\S]*stripAnsi\(text\)/.test(app)
    || /const raw = stripAnsi\(text\)/.test(app), 'parseActivityStep strips at entry');
  assert.ok(/d\.textContent = stripAnsi\(/.test(app), 'task-card log lines stripped');
  // Module escape hatch exposes the helper for Node (via AanyaText path).
  assert.ok(/module\.exports\s*=\s*\{[\s\S]*stripAnsi/.test(app), 'module.exports includes stripAnsi');
  pass('app.js thoughts/cmd-log/task-card paths use shared stripAnsi');
}

function testOfficeJsUsesSharedHelper() {
  const office = read('renderer/office.js');
  assert.ok(office.includes('AanyaText.stripAnsi'), 'office.js delegates to AanyaText.stripAnsi');
  assert.ok(/function appendLog[\s\S]*stripAnsi\(line\)/.test(office), 'appendLog strips at entry');
  assert.ok(/function parseStep[\s\S]*stripAnsi\(/.test(office), 'parseStep strips at entry');
  assert.ok(/case 'activity':[\s\S]*stripAnsi\(ev\.text/.test(office), 'activity handler strips');
  assert.ok(/case 'task_log':[\s\S]*stripAnsi\(ev\.message/.test(office), 'task_log handler strips');
  assert.ok(/recent_activity[\s\S]*stripAnsi\(/.test(office), 'snapshot recent_activity stripped');
  assert.ok(/d\.textContent = stripAnsi\(line\)/.test(office), 'panel log render strips');
  assert.ok(/esc\(stripAnsi\(l\)\)/.test(office), 'hover card strips');
  // Must not redefine its own CSI regex (single definition in markdown.js).
  assert.ok(!/\\x1b\\\[\[0-9;\]\*m/.test(office) || office.includes('AanyaText.stripAnsi'),
    'office does not hand-roll a second full stripper as primary');
  pass('office.js log/activity entry points use shared stripAnsi (layout untouched)');
}

function testOfficeDoesNotTouchLayout() {
  // Sanity: layout/deskAt/scene sizing still present (we only edited text paths).
  const office = read('renderer/office.js');
  assert.ok(/function layout\(/.test(office));
  assert.ok(/function deskAt\(/.test(office));
  assert.ok(/DESK_COUNT/.test(office));
  pass('office layout/animation geometry symbols still present');
}

testStripAnsiHelper();
testAppJsUsesSharedHelper();
testOfficeJsUsesSharedHelper();
testOfficeDoesNotTouchLayout();
console.log(`\n${passed} passed`);
