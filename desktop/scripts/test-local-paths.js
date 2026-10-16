#!/usr/bin/env node
'use strict';

/**
 * File paths in replies: which ones are detected (renderer/markdown.js) and
 * how they are found on disk (lib/local-paths.js). No Electron.
 * Run: node scripts/test-local-paths.js
 */

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const md = require('../renderer/markdown.js');
const lp = require('../lib/local-paths.js');

let passed = 0;
function pass(label) { console.log(`PASS  ${label}`); passed += 1; }

// Detection: paths yes, commands / routes-without-extension / prose no.
for (const t of ['out/v3_preview_stills/', 'demo/out/v3.mp4', '~/Desktop/x', '/Users/a/b.txt', './a.js', 'C:\\Users\\a.txt']) {
  assert.strictEqual(md.looksLikePath(t), true, t);
}
for (const t of ['harsh@macbook sentri %', 'sendMessage', 'text/html', 'api/v1', 'ls -la ~/x', 'https://x.com/a.js', 'a = b/c.js', '/']) {
  assert.strictEqual(md.looksLikePath(t), false, t);
}
pass('looksLikePath separates paths from commands and prose');

const html = md.renderInline('Saved to `out/x.mp4`, opened ~/Desktop/demo in Finder; see `npm run build`.');
assert.ok(html.includes('<code class="md-path-cand" data-path="out/x.mp4">'));
assert.ok(html.includes('<span class="md-path-cand" data-path="~/Desktop/demo">'));
assert.ok(html.includes('<code>npm run build</code>'));
pass('renderInline marks code-span and prose paths only');

const linked = md.renderInline('[docs](https://x.com/Users/a) and https://y.com/Users/b');
assert.ok(!linked.includes('md-path-cand'), linked);
pass('paths inside links are left alone');

// Resolution against a fake home.
const home = fs.mkdtempSync(path.join(os.tmpdir(), 'aanya-paths-'));
const proj = path.join(home, 'Desktop', 'Projects', 'demo');
fs.mkdirSync(path.join(proj, 'out', 'stills'), { recursive: true });
fs.writeFileSync(path.join(proj, 'out', 'v3.mp4'), 'x');
const roots = lp.searchRoots(home);
const res = lp.resolveMany(['demo/out/v3.mp4', 'out/stills/', `~/Desktop/Projects/demo/out`, '/ask/stream', 'missing/thing.mp4'], { home, roots });
assert.strictEqual(res['demo/out/v3.mp4'], path.join(proj, 'out', 'v3.mp4'));
assert.strictEqual(res['out/stills/'], path.join(proj, 'out', 'stills') + path.sep);
assert.strictEqual(res['~/Desktop/Projects/demo/out'], path.join(proj, 'out'));
assert.strictEqual(res['/ask/stream'], null);
assert.strictEqual(res['missing/thing.mp4'], null);
pass('relative paths are found next to the other paths in the message');

assert.strictEqual(lp.resolveOne('out/v3.mp4,', { hints: [proj], home, roots: [] }), path.join(proj, 'out', 'v3.mp4'));
assert.strictEqual(lp.resolveOne('../etc/passwd', { hints: [proj], home, roots: [] }), null);
pass('trailing punctuation dropped; parent-relative paths refused');

assert.strictEqual(lp.revealAction(path.join(proj, 'out')), 'open');
assert.strictEqual(lp.revealAction(path.join(proj, 'out', 'v3.mp4')), 'show');
fs.mkdirSync(path.join(home, 'Thing.app'));
assert.strictEqual(lp.revealAction(path.join(home, 'Thing.app')), 'show');
assert.strictEqual(lp.revealAction(path.join(home, 'nope')), null);
pass('folders open, files and app bundles are shown in their folder');

fs.rmSync(home, { recursive: true, force: true });
console.log(`\n${passed} passed`);
